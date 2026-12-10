"""Read-only health checks for Predict Polymarket's market collector.

No trading, network calls, process restart, or external notifications.
Use --once for a cron/systemd timer or --watch for foreground monitoring.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parent
DEFAULT_JOURNAL = ROOT / "data" / "auto_check_log.jsonl"
EXPECTED_HORIZONS = ("5m", "15m", "1h")
ERROR_WORD = re.compile(r"\b(?:error|exception|traceback|failed|timeout)\b", re.I)
EPOCH_PREFIX = re.compile(r"^\s*(\d{10})(?:\.\d+)?\s")


def assess(snapshot: dict, *, max_age_seconds: float = 90,
           recent_log_errors: int = 0) -> dict:
    """Classify the collector's existing /api/process status without modifying it."""
    if max_age_seconds <= 0:
        raise ValueError("max_age_seconds must be positive")
    issues = []
    if not snapshot.get("running"):
        issues.append("collector_not_running")
    streams = snapshot.get("streams")
    if not isinstance(streams, list):
        streams = []
    by_horizon = {row.get("horizon"): row for row in streams if isinstance(row, dict)}
    checked_streams = []
    for horizon in EXPECTED_HORIZONS:
        row = by_horizon.get(horizon)
        if row is None:
            issues.append("missing_stream:" + horizon)
            checked_streams.append({"horizon": horizon, "age_seconds": None, "samples": 0})
            continue
        age = row.get("age_seconds")
        count = row.get("samples", 0)
        checked_streams.append({"horizon": horizon, "age_seconds": age, "samples": count})
        if not isinstance(count, int) or count < 1 or not isinstance(age, (int, float)):
            issues.append("no_recent_sample:" + horizon)
        elif age < -5:
            issues.append("future_sample_timestamp:" + horizon)
        elif age >= max_age_seconds:
            issues.append("stale_stream:" + horizon)
    if recent_log_errors:
        issues.append("recent_collector_log_errors")
    return {
        "status": "unhealthy" if issues else "healthy",
        "ok": not bool(issues),
        "issues": issues,
        "collector_pid": snapshot.get("pid"),
        "streams": checked_streams,
        "recent_log_errors": recent_log_errors,
    }


def count_recent_log_errors(path: Path, now_seconds: float, *, window_seconds: int = 300) -> int:
    """Count recent timestamp-prefixed error lines only; never copy log text.

    Collector's enrichment errors use a Unix epoch prefix. Untimestamped
    historical tracebacks are ignored rather than treated as current alarms.
    """
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            end = stream.tell()
            start = max(0, end - 65536)
            stream.seek(start)
            raw = stream.read()
    except (FileNotFoundError, PermissionError, OSError):
        return 0
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if start:
        lines = lines[1:]  # Ignore potentially truncated first line.
    count = 0
    for line in lines:
        match = EPOCH_PREFIX.match(line)
        if not match or not ERROR_WORD.search(line):
            continue
        timestamp = int(match.group(1))
        if 0 <= now_seconds - timestamp <= window_seconds:
            count += 1
    return count


def collector_snapshot():
    """Load existing status lazily; importing this module does not start a worker."""
    from collector_service import status
    return status()


def run_once(*, provider=collector_snapshot, max_age_seconds: float = 90,
             journal: Path = DEFAULT_JOURNAL, log_path: Path | None = None) -> dict:
    checked_at = datetime.now(timezone.utc).isoformat()
    try:
        snapshot = provider()
        if not isinstance(snapshot, dict):
            raise TypeError("Collector status must be an object")
        now_seconds = float(snapshot.get("now_ms") or time.time() * 1000) / 1000
        source_log = log_path or Path(snapshot.get("log_path") or ROOT / "data" / "collector.log")
        log_errors = count_recent_log_errors(source_log, now_seconds)
        result = assess(snapshot, max_age_seconds=max_age_seconds,
                        recent_log_errors=log_errors)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        # Deliberately omit exception text: local paths and credentials can leak.
        result = {"status": "unhealthy", "ok": False,
                  "issues": ["collector_status_unavailable:" + type(exc).__name__],
                  "collector_pid": None, "streams": [], "recent_log_errors": 0}
    result["checked_at"] = checked_at
    result["mode"] = "read_only"
    # Journal stores only counts, identifiers, timestamps and error codes.
    journal.parent.mkdir(parents=True, exist_ok=True)
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Polymarket collector health checker")
    parser.add_argument("--watch", action="store_true",
                        help="run repeatedly in foreground; no service is installed")
    parser.add_argument("--interval", type=int, default=60,
                        help="seconds between checks with --watch (15-3600)")
    parser.add_argument("--max-age", type=float, default=90,
                        help="maximum snapshot age in seconds (1-3600)")
    parser.add_argument("--journal", type=Path, default=DEFAULT_JOURNAL,
                        help="local JSONL output path")
    args = parser.parse_args(argv)
    if not 15 <= args.interval <= 3600:
        parser.error("--interval must be between 15 and 3600")
    if not 1 <= args.max_age <= 3600:
        parser.error("--max-age must be between 1 and 3600")
    try:
        while True:
            report = run_once(max_age_seconds=args.max_age, journal=args.journal)
            print(json.dumps(report, ensure_ascii=False), flush=True)
            if not args.watch:
                return 0 if report["ok"] else 2
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
