# Predict Polymarket Auto Check Log Bot

**Status: initial read-only prototype.** Runs locally against the existing
collector status implementation and its data store. Does not trade, place
orders, send external alerts, restart processes, or alter sampled data.

## What is checked

- Collector process state from `collector_service.status()`.
- Freshness and sample counts for **5m**, **15m**, **1h** BTC snapshots.
- Missing or stale streams (default stale threshold: 90 seconds).
- Recent timestamp-prefixed errors in `data/collector.log` (last 300 seconds).

Each check appends a sanitized JSON object to
`data/auto_check_log.jsonl`, with health state, timestamps, counts and
problem codes. Collector log content and API credentials are **not** copied
to the monitor journal. A missing log file is not itself a failure.

## Run locally

From the repository root, using the existing project environment:

```sh
.venv/bin/python auto_check_log_bot.py
.venv/bin/python auto_check_log_bot.py --watch --interval 60 --max-age 90
```

The default single check exits with status 0 when healthy or 2 when
unhealthy. With `--watch`, the foreground monitor prints a JSON result
after each check until interrupted. It is **not installed as a systemd
service or timer** and does not run automatically until configured by the
operator.

## Offline tests

```sh
python3 -m unittest discover -s tests -p 'test_auto_check_log_bot.py' -v
```

Tests exercise fake snapshots and temporary files; they do **not** connect
to Polymarket, start a collector, or submit orders.

## Operational limits

The existing collector's `running_pid()` checks PID existence, not full
process identity. During a PID reuse edge case the monitor could report a
live PID that belongs to another process, though stale-stream checks still
provide a separate signal. The monitor cannot assert live deployment health
until it is run on the actual host. Its error pattern intentionally ignores
untimestamped historical tracebacks rather than labelling them recent;
this can miss an unstructured exception, which should be addressed by
structured logging before treating it as a production alert system.

No notification destination is configured. Do not treat the absence of an
external alert as a successful health check.
