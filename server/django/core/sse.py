#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import asyncio
import json
import random

from asgiref.sync import sync_to_async
from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.http import (
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    StreamingHttpResponse,
)
from django.views.decorators.http import require_GET

from core import events
from core.db import release_db_connections
from sensordata.models import SiteMembership

HEARTBEAT_SECONDS = 15.0
RETRY_AFTER_SECONDS = 60
MAX_TOPICS = 64

_open_streams = 0


@login_not_required
@require_GET
async def event_stream(request):
    """Stream change events of the requested topics as Server-Sent Events."""
    user = await request.auser()
    if not user.is_authenticated:
        return HttpResponseForbidden()
    topics = sorted({t for t in request.GET.get("topics", "").split(",") if t})
    parsed = [events.parse_topic(t) for t in topics]
    if not topics or len(topics) > MAX_TOPICS or None in parsed:
        return HttpResponseBadRequest("Invalid topics")
    if not user.is_superuser:
        site_keys = {site_key for site_key, _ in parsed}
        member_keys = {
            str(site_id)
            async for site_id in SiteMembership.objects.filter(
                user=user, site__is_active=True
            ).values_list("site_id", flat=True)
        }
        if not site_keys <= member_keys:
            return HttpResponseForbidden()
    if _open_streams >= settings.EVENTS_MAX_STREAMS_PER_WORKER:
        return HttpResponse(
            "Too many open event streams",
            status=503,
            content_type="text/plain",
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        )
    response = StreamingHttpResponse(_stream(topics), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


def _message(event: events.Event) -> str:
    return f"event: {event.topic}\ndata: {json.dumps({'ids': event.ids})}\n\n"


async def _stream(topics: list[str]):
    global _open_streams
    _open_streams += 1
    try:
        await sync_to_async(release_db_connections)()
        loop = asyncio.get_running_loop()
        end = loop.time() + settings.EVENTS_STREAM_MAX_SECONDS * random.uniform(0.9, 1.1)
        async with events.subscribe(topics) as subscription:
            yield "retry: 5000\n\n"
            while (remaining := end - loop.time()) > 0:
                batch = await subscription.get(min(HEARTBEAT_SECONDS, remaining))
                if batch:
                    yield "".join(_message(event) for event in batch)
                elif loop.time() < end:
                    yield ": heartbeat\n\n"
    finally:
        _open_streams -= 1
