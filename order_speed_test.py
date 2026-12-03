#!/usr/bin/env python3
"""Polymarket "snipe speed" test -- places NO orders, needs NO keys or funds.

A snipe has two legs, measured separately:
  1. SEE   : how late book updates arrive over the market WebSocket
             (server timestamp in the message vs. local receive time).
  2. SEND  : round trip of POST /order over a kept-alive connection. The request
             carries no credentials, so the CLOB rejects it (HTTP 401) -- this
             measures network + gateway time to the order endpoint, not matching.

Standard library only.  Usage:
    python3 order_speed_test.py              # 30 s WebSocket, 50 POSTs
    python3 order_speed_test.py -t 60 -n 100
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import socket
import ssl
import statistics
import struct
import time

CLOB = "clob.polymarket.com"
GAMMA = "gamma-api.polymarket.com"
WS_HOST = "ws-subscriptions-clob.polymarket.com"
WS_PATH = "/ws/market"
UA = "speed-test/1.0"


def summary(name: str, v: list[float]) -> None:
    if not v:
        print(f"  {name:22s} no samples")
        return
    v = sorted(v)
    pct = lambda p: v[min(len(v) - 1, int(len(v) * p))]  # noqa: E731
    print(f"  {name:22s} n={len(v):<5d} min {v[0]:7.1f}  med {statistics.median(v):7.1f}  "
          f"p90 {pct(.9):7.1f}  p99 {pct(.99):7.1f}  max {v[-1]:7.1f} ms")


# ---------------------------------------------------------------- markets
def active_token_ids(limit: int) -> list[str]:
    conn = http.client.HTTPSConnection(GAMMA, timeout=10)
    conn.request("GET", f"/markets?active=true&closed=false&order=volume24hr&ascending=false&limit={limit}",
                 headers={"User-Agent": UA})
    ids: list[str] = []
    for m in json.loads(conn.getresponse().read()):
        try:
            ids += json.loads(m.get("clobTokenIds") or "[]")
        except ValueError:
            pass
    return ids


# ---------------------------------------------------------------- minimal WebSocket client
class WS:
    def __init__(self, host: str, path: str):
        raw = socket.create_connection((host, 443), timeout=10)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.s = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        key = base64.b64encode(os.urandom(16)).decode()
        self.s.sendall((f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\n"
                        f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                        f"Sec-WebSocket-Version: 13\r\nUser-Agent: {UA}\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("closed during handshake")
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise ConnectionError(f"handshake failed: {status!r}")
        self.buf = head.split(b"\r\n\r\n", 1)[1]

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text: str, opcode: int = 1) -> None:
        data = text.encode()
        mask = os.urandom(4)
        hdr = bytes([0x80 | opcode])
        n = len(data)
        if n < 126:
            hdr += bytes([0x80 | n])
        elif n < 65536:
            hdr += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            hdr += bytes([0x80 | 127]) + struct.pack(">Q", n)
        self.s.sendall(hdr + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self) -> tuple[int, bytes]:
        """Return (opcode, payload) of one complete message."""
        payload, first_op = b"", None
        while True:
            b1, b2 = self._read(2)
            op, fin = b1 & 0x0F, b1 & 0x80
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if op == 9:                      # ping -> pong
                self.send(data.decode(errors="ignore"), opcode=10)
                continue
            if first_op is None:
                first_op = op
            payload += data
            if fin:
                return first_op, payload


def ws_feed_test(seconds: float, token_ids: list[str]) -> None:
    print(f"\n[1] SEE: market WebSocket, {len(token_ids)} tokens, {seconds:.0f}s")
    t0 = time.perf_counter()
    ws = WS(WS_HOST, WS_PATH)
    print(f"  connect+handshake      {1000 * (time.perf_counter() - t0):.1f} ms")
    ws.send(json.dumps({"assets_ids": token_ids, "type": "market"}))
    ws.s.settimeout(1.0)

    lag: dict[str, list[float]] = {}
    end = time.time() + seconds
    last_ping = time.time()
    msgs = 0
    while time.time() < end:
        if time.time() - last_ping > 10:
            ws.send("PING")
            last_ping = time.time()
        try:
            op, data = ws.recv()
        except socket.timeout:
            continue
        now_ms = time.time() * 1000
        if op != 1 or data in (b"PONG", b""):
            continue
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        for ev in obj if isinstance(obj, list) else [obj]:
            ts = ev.get("timestamp") if isinstance(ev, dict) else None
            # "book" snapshots carry the time of the last change, not send time: skip them
            if ts and ev.get("event_type") != "book":
                msgs += 1
                lag.setdefault(ev.get("event_type", "?"), []).append(now_ms - float(ts))
    ws.s.close()
    if not msgs:
        print("  no timestamped messages received (quiet markets? try -t 60)")
    for kind, v in sorted(lag.items()):
        summary(f"lag {kind}", v)
    print("  (lag = local receive time - server timestamp; relies on NTP, GCE clocks are ~sub-ms)")


# ---------------------------------------------------------------- order endpoint RTT
def order_rtt_test(n: int) -> None:
    print(f"\n[2] SEND: POST /order round trip, {n} unauthenticated requests (all rejected, nothing traded)")
    ctx = ssl.create_default_context()
    conn = http.client.HTTPSConnection(CLOB, timeout=10, context=ctx)
    body = b"{}"
    hdrs = {"Content-Type": "application/json", "User-Agent": UA, "Connection": "keep-alive"}

    t0 = time.perf_counter()
    conn.request("POST", "/order", body=body, headers=hdrs)
    r = conn.getresponse()
    first = r.read()
    print(f"  cold (new conn)        {1000 * (time.perf_counter() - t0):.1f} ms  -> HTTP {r.status} {first[:60]!r}")
    conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    warm, codes = [], {}
    for _ in range(n):
        t = time.perf_counter()
        conn.request("POST", "/order", body=body, headers=hdrs)
        r = conn.getresponse()
        r.read()
        warm.append(1000 * (time.perf_counter() - t))
        codes[r.status] = codes.get(r.status, 0) + 1
        time.sleep(0.1)  # be gentle: ~10 req/s
    conn.close()
    summary("warm POST /order", warm)
    print(f"  status codes           {codes}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("-t", type=float, default=30, help="seconds to listen on the WebSocket")
    ap.add_argument("-n", type=int, default=50, help="POST /order samples")
    ap.add_argument("-m", type=int, default=10, help="number of top-volume markets to subscribe")
    args = ap.parse_args()

    print(f"host time {time.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    ws_feed_test(args.t, active_token_ids(args.m))
    order_rtt_test(args.n)
    print("\nSnipe estimate ~= SEE lag (med) + signing time + SEND warm (med).")
    print("Signing an order (EIP-712) is local CPU work, typically a few ms in Python.")


if __name__ == "__main__":
    main()
