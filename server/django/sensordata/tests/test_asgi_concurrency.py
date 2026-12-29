#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import asyncio

from core.asgi import ConcurrencyLimitMiddleware


async def _call(app, path: str) -> int:
    status = 0

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]

    await app({"type": "http", "path": path}, receive, send)
    return status


def test_concurrency_limit_caps_regular_requests_and_exempts_healthz_and_events():
    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def inner(scope, receive, send):
            if scope["path"] == "/slow":
                entered.set()
                await release.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        app = ConcurrencyLimitMiddleware(inner, limit=1)
        slow_task = asyncio.create_task(_call(app, "/slow"))
        await entered.wait()

        # Non-exempt path gets 503 while the 1 slot is occupied.
        assert await _call(app, "/flownexus/ingest/resource/timestamped") == 503
        # /healthz and /events/ bypass the cap.
        assert await _call(app, "/healthz") == 200
        assert await _call(app, "/events/") == 200

        release.set()
        assert await slow_task == 200
        # Slot is released after completion.
        assert await _call(app, "/flownexus/ingest/resource/timestamped") == 200

    asyncio.run(run())
