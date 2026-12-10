"""Persistent read-only market recorder, independent of the web server reload loop."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import chainlink_twap
import cheap_side
import early_longshot_collector
import safe_lead_collector
import safe_lead_realtime
import stocks_lab

ROOT = Path(__file__).parent
LOCK = ROOT / 'data' / 'collector.lock'
PID = ROOT / 'data' / 'collector.pid'
LOG = ROOT / 'data' / 'collector.log'


def running_pid():
    try:
        pid = int(PID.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        return None


def ensure_started():
    pid = running_pid()
    if pid or os.environ.get('MARKET_COLLECTOR_SYSTEMD') == '1':
        return pid
    LOG.parent.mkdir(exist_ok=True)
    with LOG.open('a') as log:
        child = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'run'],
                                 cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                 start_new_session=True)
    return child.pid


def status():
    now_ms = int(time.time() * 1000)
    pid = running_pid()
    with cheap_side.db() as con:
        streams = []
        for horizon, config in cheap_side.HORIZONS.items():
            table = config['table']
            count, latest = con.execute(f'SELECT count(*), max(observed_ms) FROM {table}').fetchone()
            recent = con.execute(f'''SELECT period_start, observed_ms, latency_ms FROM {table}
                ORDER BY observed_ms DESC LIMIT 1''').fetchone()
            age = round((now_ms - latest) / 1000, 1) if latest else None
            streams.append({'horizon': horizon, 'samples': count, 'latest_ms': latest,
                            'age_seconds': age, 'period_start': recent[0] if recent else None,
                            'latency_ms': recent[2] if recent else None,
                            'healthy': bool(pid and age is not None and age < 30)})
    return {'pid': pid, 'running': pid is not None, 'streams': streams, 'now_ms': now_ms,
            'log_path': str(LOG)}


def run():
    LOCK.parent.mkdir(exist_ok=True)
    with LOCK.open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        PID.write_text(str(os.getpid()))
        stopping = threading.Event()

        def stop(*_):
            stopping.set()

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        cheap_side.start()
        def enrich_loop():
            # Settlement may lag the market boundary. Retry unresolved rounds.
            import fair_value
            while not stopping.is_set():
                for horizon in cheap_side.HORIZONS:
                    try:
                        fair_value.enrich_rounds(horizon)
                    except Exception as error:
                        with LOG.open('a') as log:
                            log.write(f'{time.time():.0f} settlement {horizon}: {error}\n')
                try:
                    safe_lead_realtime.persist_signal_history()
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
                    with LOG.open('a') as log:
                        log.write(f'{time.time():.0f} Safe Lead signal history: {error}\n')
                stopping.wait(60)

        enrichment = threading.Thread(target=enrich_loop, name='settlement-enrichment', daemon=True)
        enrichment.start()
        longshot = threading.Thread(target=early_longshot_collector.run, args=(stopping,),
                                    name='early-longshot', daemon=True)
        longshot.start()
        safe_lead = threading.Thread(target=safe_lead_collector.run, args=(stopping,),
                                     name='safe-lead', daemon=True)
        safe_lead.start()
        chainlink = threading.Thread(target=chainlink_twap.run, args=(stopping,),
                                     name='chainlink-twap', daemon=True)
        chainlink.start()
        stocks = threading.Thread(target=stocks_lab.run, args=(stopping,), name='swing-lab', daemon=True)
        stocks.start()
        try:
            stopping.wait()
        finally:
            cheap_side.stop()
            enrichment.join(timeout=2)
            longshot.join(timeout=8)
            safe_lead.join(timeout=3)
            chainlink.join(timeout=3)
            stocks.join(timeout=2)
            PID.unlink(missing_ok=True)


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'run':
        run()
    elif len(sys.argv) > 1 and sys.argv[1] == 'status':
        print(json.dumps(status(), ensure_ascii=False))
    else:
        print(ensure_started())
