#!/usr/bin/env python3
"""Polymarket latency test. Standard library only, so it runs on a fresh VM.

Usage:
    python3 latency_test.py            # 20 samples per endpoint
    python3 latency_test.py -n 50
"""
from __future__ import annotations

import argparse
import http.client
import json
import socket
import ssl
import statistics
import time

ENDPOINTS = [
    ("clob.polymarket.com", "/time"),
    ("gamma-api.polymarket.com", "/markets?limit=1"),
    ("data-api.polymarket.com", "/trades?limit=1"),
]
UA = {"User-Agent": "latency-test/1.0", "Accept": "application/json"}


def ms(seconds: float) -> float:
    return seconds * 1000


def cold_request(host: str, path: str, ctx: ssl.SSLContext) -> dict:
    """New connection every time: DNS + TCP + TLS + first byte."""
    t0 = time.perf_counter()
    ip = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)[0][4][0]
    t_dns = time.perf_counter()
    sock = socket.create_connection((ip, 443), timeout=10)
    t_tcp = time.perf_counter()
    tls = ctx.wrap_socket(sock, server_hostname=host)
    t_tls = time.perf_counter()
    req = f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUser-Agent: {UA['User-Agent']}\r\nConnection: close\r\n\r\n"
    tls.sendall(req.encode())
    tls.recv(1)
    t_first = time.perf_counter()
    tls.close()
    return {
        "dns": ms(t_dns - t0),
        "tcp": ms(t_tcp - t_dns),
        "tls": ms(t_tls - t_tcp),
        "ttfb": ms(t_first - t_tls),
        "total": ms(t_first - t0),
    }


def warm_requests(host: str, path: str, n: int, ctx: ssl.SSLContext) -> list[float]:
    """One kept-alive connection, n requests: what a well-written bot sees."""
    conn = http.client.HTTPSConnection(host, timeout=10, context=ctx)
    conn.request("GET", path, headers=UA)
    conn.getresponse().read()  # warm-up
    out = []
    for _ in range(n):
        t0 = time.perf_counter()
        conn.request("GET", path, headers=UA)
        resp = conn.getresponse()
        resp.read()
        out.append(ms(time.perf_counter() - t0))
    conn.close()
    return out


def stats(values: list[float]) -> str:
    v = sorted(values)
    p95 = v[min(len(v) - 1, int(len(v) * 0.95))]
    return f"min {v[0]:6.1f}  med {statistics.median(v):6.1f}  p95 {p95:6.1f}  max {v[-1]:6.1f} ms"


def geoblock() -> None:
    try:
        conn = http.client.HTTPSConnection("polymarket.com", timeout=10)
        conn.request("GET", "/api/geoblock", headers=UA)
        data = json.loads(conn.getresponse().read())
        print(f"geoblock: blocked={data.get('blocked')} country={data.get('country')} "
              f"region={data.get('region')} ip={data.get('ip')}")
    except Exception as e:  # noqa: BLE001
        print(f"geoblock: check failed ({e})")


def cf_colo(host: str) -> str:
    """Which Cloudflare edge serves us (e.g. AMS, LHR)."""
    try:
        conn = http.client.HTTPSConnection(host, timeout=10)
        conn.request("GET", "/cdn-cgi/trace", headers=UA)
        body = conn.getresponse().read().decode()
        return dict(line.split("=", 1) for line in body.splitlines() if "=" in line).get("colo", "?")
    except Exception:  # noqa: BLE001
        return "?"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=20, help="samples per endpoint")
    args = ap.parse_args()
    ctx = ssl.create_default_context()

    geoblock()
    print()
    for host, path in ENDPOINTS:
        print(f"== {host}{path}  (Cloudflare edge: {cf_colo(host)})")
        try:
            cold = [cold_request(host, path, ctx) for _ in range(max(3, args.n // 4))]
            for key in ("dns", "tcp", "tls", "ttfb", "total"):
                print(f"  cold {key:5s} {stats([c[key] for c in cold])}")
            print(f"  warm req   {stats(warm_requests(host, path, args.n, ctx))}")
        except Exception as e:  # noqa: BLE001
            print(f"  failed: {e}")
        print()

    print("How to read: 'cold tcp' is only the hop to the nearest Cloudflare edge.")
    print("'warm req' (keep-alive) includes the trip to Polymarket's origin in London;")
    print("that is the number that matters for a bot.")


if __name__ == "__main__":
    main()
