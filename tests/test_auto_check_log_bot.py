"""Offline tests for the read-only collector health monitor."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from auto_check_log_bot import assess, count_recent_log_errors, run_once


def snapshot(*, running=True, age=4, samples=10):
    return {
        "running": running,
        "pid": 123 if running else None,
        "now_ms": 1_000_000_000_000,
        "log_path": "/nonexistent/collector.log",
        "streams": [
            {"horizon": h, "samples": samples, "age_seconds": age}
            for h in ("5m", "15m", "1h")
        ],
    }


class HealthTests(unittest.TestCase):
    def test_all_streams_fresh(self):
        result = assess(snapshot())
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "healthy")
        self.assertEqual(result["issues"], [])

    def test_stopped_collector_is_unhealthy(self):
        result = assess(snapshot(running=False))
        self.assertIn("collector_not_running", result["issues"])
        self.assertFalse(result["ok"])

    def test_stale_stream_is_unhealthy(self):
        result = assess(snapshot(age=91), max_age_seconds=90)
        self.assertEqual(len([x for x in result["issues"] if x.startswith("stale_stream:")]), 3)

    def test_future_time_is_flagged(self):
        self.assertIn("future_sample_timestamp:5m",
                      assess(snapshot(age=-20))["issues"])

    def test_missing_stream_and_no_samples(self):
        value = snapshot()
        value["streams"] = [
            {"horizon": "5m", "samples": 0, "age_seconds": None},
            {"horizon": "15m", "samples": 9, "age_seconds": 5},
        ]
        result = assess(value)
        self.assertIn("no_recent_sample:5m", result["issues"])
        self.assertIn("missing_stream:1h", result["issues"])

    def test_recent_log_errors_trigger_warning(self):
        result = assess(snapshot(), recent_log_errors=2)
        self.assertIn("recent_collector_log_errors", result["issues"])

    def test_only_recent_timestamped_errors_are_counted(self):
        now = 1_800_000_000
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "collector.log"
            path.write_text(
                f"{now-50} settlement 5m: API timeout error\n"
                f"{now-5000} settlement 15m: old error\n"
                "Traceback (most recent call last):\n"
                f"{now-40} collector finished successfully\n"
                f"{now+50} future exception\n",
                encoding="utf-8",
            )
            self.assertEqual(count_recent_log_errors(path, now), 1)

    def test_unavailable_log_file_is_not_crash(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(count_recent_log_errors(Path(folder) / "not-found", 1000), 0)

    def test_once_journals_and_is_read_only(self):
        with tempfile.TemporaryDirectory() as folder:
            journal = Path(folder) / "checks.jsonl"
            result = run_once(provider=lambda: snapshot(), journal=journal)
            self.assertTrue(result["ok"])
            saved = [json.loads(x) for x in journal.read_text().splitlines()]
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["mode"], "read_only")
            self.assertEqual(saved[0]["status"], "healthy")

    def test_provider_failure_records_safe_code_only(self):
        def fail():
            raise OSError("secret=do_not_log")
        with tempfile.TemporaryDirectory() as folder:
            journal = Path(folder) / "checks.jsonl"
            result = run_once(provider=fail, journal=journal)
            self.assertFalse(result["ok"])
            self.assertIn("collector_status_unavailable:OSError", result["issues"])
            self.assertNotIn("do_not_log", journal.read_text())


if __name__ == "__main__":
    unittest.main(verbosity=2)
