#!/usr/bin/env python3
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Load test of the SSE route /events/ against a running flownexus server.

Opens N SSE connections as one user, publishes events through core.events
(set FLOWNEXUS_EVENTS_URL to the server's Valkey) and reports delivery latency,
and CPU, memory and threads of each uvicorn worker. Event IDs carry the
publish time in microseconds. Not part of CI.

Usage (from the repository root):
  FLOWNEXUS_EVENTS_URL=redis://127.0.0.1:6379/0 PYTHONPATH=server/django \
    uv run python devtools/sse_loadtest.py --url http://127.0.0.1:8000 \
    --connections 200 --server-pid <uvicorn master pid>
"""

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests

CLK_TCK = os.sysconf("SC_CLK_TCK")


def login(url: str, username: str, password: str) -> str:
    session = requests.Session()
    login_url = f"{url}/accounts/login/"
    session.get(login_url, timeout=10).raise_for_status()
    response = session.post(
        login_url,
        data={
            "username": username,
            "password": password,
            "csrfmiddlewaretoken": session.cookies["csrftoken"],
        },
        headers={"Referer": login_url},
        timeout=10,
        allow_redirects=False,
    )
    if "sessionid" not in session.cookies:
        sys.exit(f"Login failed with HTTP {response.status_code}")
    return "; ".join(f"{k}={v}" for k, v in session.cookies.items())


def worker_pids(master_pid: int) -> list[int]:
    children = Path(f"/proc/{master_pid}/task/{master_pid}/children").read_text().split()
    return [
        int(pid) for pid in children if b"spawn_main" in Path(f"/proc/{pid}/cmdline").read_bytes()
    ]


def proc_sample(pid: int) -> dict[str, float]:
    stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    status = dict(
        line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines()
    )
    return {
        "cpu_s": (int(stat[11]) + int(stat[12])) / CLK_TCK,
        "rss_mib": int(status["VmRSS"].split()[0]) / 1024,
        "threads": int(status["Threads"]),
    }


class Connection:
    def __init__(self) -> None:
        self.connected = asyncio.Event()
        self.latencies: list[float] = []
        self.error: str | None = None

    async def run(self, host: str, port: int, path: str, cookie: str) -> None:
        try:
            reader, writer = await asyncio.open_connection(host, port)
            writer.write(
                f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nCookie: {cookie}\r\n"
                "Accept: text/event-stream\r\n\r\n".encode()
            )
            await writer.drain()
            status = (await reader.readline()).decode()
            if " 200 " not in status:
                raise RuntimeError(status.strip())
            while (await reader.readline()) not in (b"\r\n", b""):
                pass
            while line := await reader.readline():
                line = line.strip()
                if line.startswith(b"retry:"):
                    self.connected.set()
                if line.startswith(b"data: {"):
                    received = time.time()
                    for sent_us in json.loads(line[6:])["ids"]:
                        self.latencies.append(received - sent_us / 1e6)
        except (OSError, RuntimeError, ValueError) as exc:
            self.error = str(exc)
            self.connected.set()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", default="admin")
    parser.add_argument("--connections", type=int, default=50)
    parser.add_argument("--events", type=int, default=10)
    parser.add_argument("--interval", type=float, default=1.5)
    parser.add_argument("--topic", default="site.1.data")
    parser.add_argument("--server-pid", type=int, help="uvicorn master PID")
    args = parser.parse_args()

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")
    import django

    django.setup()
    from django.conf import settings

    from core import events

    if not settings.EVENTS_URL:
        sys.exit("Set FLOWNEXUS_EVENTS_URL to the Valkey URL of the server")

    parts = urlsplit(args.url)
    cookie = login(args.url, args.username, args.password)
    pids = worker_pids(args.server_pid) if args.server_pid else []
    before = {pid: proc_sample(pid) for pid in pids}

    connections = [Connection() for _ in range(args.connections)]
    path = f"/events/?topics={args.topic}"
    start = time.monotonic()
    tasks = [
        asyncio.create_task(c.run(parts.hostname, parts.port or 80, path, cookie))
        for c in connections
    ]
    await asyncio.gather(*(c.connected.wait() for c in connections))
    connect_s = time.monotonic() - start
    errors = [c.error for c in connections if c.error]
    await asyncio.sleep(2)
    idle = {pid: proc_sample(pid) for pid in pids}

    publish_start = time.monotonic()
    for _ in range(args.events):
        await asyncio.to_thread(events.send, args.topic, [int(time.time() * 1e6)])
        await asyncio.sleep(args.interval)
    await asyncio.sleep(2)
    publish_s = time.monotonic() - publish_start
    after = {pid: proc_sample(pid) for pid in pids}
    for task in tasks:
        task.cancel()

    latencies = sorted(lat for c in connections for lat in c.latencies)
    expected = args.events * (args.connections - len(errors))
    print(f"connections: {args.connections}, failed: {len(errors)}, connect: {connect_s:.2f} s")
    if errors:
        print(f"first error: {errors[0]}")
    print(f"events delivered: {len(latencies)}/{expected}")
    if latencies:
        p50 = statistics.median(latencies) * 1000
        p95 = latencies[int(len(latencies) * 0.95) - 1] * 1000
        print(f"latency ms: p50 {p50:.1f}, p95 {p95:.1f}, max {latencies[-1] * 1000:.1f}")
    for pid in pids:
        cpu = (after[pid]["cpu_s"] - idle[pid]["cpu_s"]) / publish_s * 100
        print(
            f"worker {pid}: rss {before[pid]['rss_mib']:.0f} -> {after[pid]['rss_mib']:.0f} MiB, "
            f"threads {before[pid]['threads']} -> {after[pid]['threads']}, "
            f"cpu {cpu:.1f} % while publishing"
        )


if __name__ == "__main__":
    asyncio.run(main())
