#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Change events for live updates: publish() after commit, subscribe() in async views.

Events carry a topic and IDs, never payload data. With FLOWNEXUS_EVENTS_URL set,
they travel over Valkey pub/sub; each process keeps one subscription and fans
events out to its local subscribers. Without it, events stay in the process.
"""

import asyncio
import json
import math
import re
import socket
import threading
import time
from collections.abc import Iterable
from typing import NamedTuple

import redis
import redis.asyncio
from django.conf import settings
from django.db import transaction
from redis.backoff import NoBackoff
from redis.retry import Retry

from core.logging import get_logger

log = get_logger(__name__)

CHANNEL_PREFIX = "flownexus:events:"
KINDS = ("endpoints", "data", "operations", "firmware", "summary")
UNASSIGNED = "unassigned"
RESYNC = "resync"
COALESCE_SECONDS = 1.0
RECONNECT_SECONDS = 2.0
PUBLISH_TIMEOUT_SECONDS = 0.25
PUBLISH_BACKOFF_SECONDS = 10.0
RESYNC_INTERVAL_SECONDS = 10.0
KEEPALIVE_OPTIONS = {
    getattr(socket, name): value
    for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3))
    if hasattr(socket, name)
}
_TOPIC_RE = re.compile(rf"site\.([0-9]+|{UNASSIGNED})\.({'|'.join(KINDS)})")


class Event(NamedTuple):
    topic: str
    ids: list[int]


def site_topic(site_id: int | None, kind: str) -> str:
    if kind not in KINDS:
        raise ValueError(f"Unknown event kind {kind!r}")
    return f"site.{UNASSIGNED if site_id is None else site_id}.{kind}"


def parse_topic(topic: str) -> tuple[str, str] | None:
    """Return (site key, kind) of a valid topic; the site key is an ID or UNASSIGNED."""
    match = _TOPIC_RE.fullmatch(topic)
    return (match[1], match[2]) if match else None


def publish(topic: str, ids: Iterable[int]) -> None:
    """Send an event once the current transaction commits; nothing on rollback."""
    ids = sorted(set(ids))
    transaction.on_commit(lambda: send(topic, ids))


def _coalesce_seconds(topic: str) -> float:
    parsed = parse_topic(topic)
    if parsed is not None and parsed[1] == "summary":
        return max(0.0, float(settings.EVENTS_SUMMARY_SECONDS))
    return COALESCE_SECONDS


_sync_clients: dict[str, redis.Redis] = {}
_publish_paused_until = 0.0


def send(topic: str, ids: list[int]) -> None:
    """Send an event now. After a failure, skip sending for PUBLISH_BACKOFF_SECONDS.

    The first successful send after a failure also publishes RESYNC, so that
    listeners make their clients refetch the events skipped in between.
    """
    global _publish_paused_until
    url = settings.EVENTS_URL
    if not url:
        _hub.dispatch(Event(topic, list(ids)))
        return
    if time.monotonic() < _publish_paused_until:
        return
    try:
        client = _sync_client(url)
        client.publish(CHANNEL_PREFIX + topic, json.dumps(list(ids)))
        if _publish_paused_until:
            client.publish(CHANNEL_PREFIX + RESYNC, "[]")
            _publish_paused_until = 0.0
    except redis.RedisError as exc:
        _publish_paused_until = time.monotonic() + PUBLISH_BACKOFF_SECONDS
        log.warning(
            "events.publish_failed",
            f"Publishing {topic} failed, skipping events for {PUBLISH_BACKOFF_SECONDS:g} s: {exc}",
            topic=topic,
        )


def _sync_client(url: str) -> redis.Redis:
    client = _sync_clients.get(url)
    if client is None:
        client = redis.Redis.from_url(
            url,
            socket_timeout=PUBLISH_TIMEOUT_SECONDS,
            socket_connect_timeout=PUBLISH_TIMEOUT_SECONDS,
            retry=Retry(NoBackoff(), 1),
        )
        _sync_clients[url] = client
    return client


class Subscription:
    """Coalesced Events of a set of topics; use as an async context manager.

    IDs of each topic are merged until get() returns them, and get() returns a
    topic at most once per COALESCE_SECONDS, so memory stays bounded.
    """

    def __init__(self, topics: Iterable[str]):
        self.topics = frozenset(topics)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._pending: dict[str, set[int]] = {}
        self._last_sent: dict[str, float] = {}
        self._resync = False

    async def __aenter__(self) -> Subscription:
        self._loop = asyncio.get_running_loop()
        _hub.add(self)
        if settings.EVENTS_URL:
            _hub.ensure_listener(settings.EVENTS_URL)
        return self

    async def __aexit__(self, *exc_info) -> None:
        _hub.remove(self)

    async def get(self, timeout: float | None = None) -> list[Event]:
        """Return the due Events, or [] after timeout seconds.

        After a lost connection to Valkey, return [Event(RESYNC, [])] instead:
        events may be missing, so the client must refetch everything.
        """
        loop = asyncio.get_running_loop()
        deadline = math.inf if timeout is None else loop.time() + timeout
        while True:
            now = loop.time()
            if self._resync:
                self._resync = False
                self._pending.clear()
                return [Event(RESYNC, [])]
            due = [t for t in self._pending if self._next_send(t) <= now]
            if due:
                for topic in due:
                    self._last_sent[topic] = now
                return [Event(t, sorted(self._pending.pop(t))) for t in due]
            wake_at = min([deadline, *(self._next_send(t) for t in self._pending)])
            if wake_at <= now:
                return []
            self._wake.clear()
            try:
                await asyncio.wait_for(
                    self._wake.wait(), None if wake_at == math.inf else wake_at - now
                )
            except TimeoutError:
                pass

    def _next_send(self, topic: str) -> float:
        return self._last_sent.get(topic, -math.inf) + _coalesce_seconds(topic)

    def _deliver(self, event: Event) -> None:
        self._call_soon(self._add, event)

    def _request_resync(self) -> None:
        self._call_soon(self._set_resync)

    def _call_soon(self, callback, *args) -> None:
        try:
            self._loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            pass

    def _add(self, event: Event) -> None:
        self._pending.setdefault(event.topic, set()).update(event.ids)
        self._wake.set()

    def _set_resync(self) -> None:
        self._resync = True
        self._wake.set()


def subscribe(topics: Iterable[str]) -> Subscription:
    return Subscription(topics)


def _parse_message(message: dict) -> Event | None:
    try:
        topic = message["channel"].decode()[len(CHANNEL_PREFIX) :]
        ids = json.loads(message["data"])
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise ValueError("IDs are not a list of integers")
    except (KeyError, AttributeError, UnicodeDecodeError, ValueError) as exc:
        log.warning("events.invalid_message", f"Ignored invalid event message: {exc}")
        return None
    return Event(topic, ids)


def _async_client(url: str) -> redis.asyncio.Redis:
    return redis.asyncio.Redis.from_url(
        url,
        socket_connect_timeout=2,
        socket_keepalive=True,
        socket_keepalive_options=KEEPALIVE_OPTIONS,
    )


class _Hub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[Subscription]] = {}
        self._listener: asyncio.Task | None = None

    def add(self, sub: Subscription) -> None:
        with self._lock:
            for topic in sub.topics:
                self._subscribers.setdefault(topic, set()).add(sub)

    def remove(self, sub: Subscription) -> None:
        with self._lock:
            for topic in sub.topics:
                subs = self._subscribers.get(topic)
                if subs is not None:
                    subs.discard(sub)
                    if not subs:
                        del self._subscribers[topic]

    def _all(self) -> set[Subscription]:
        with self._lock:
            return set().union(*self._subscribers.values())

    def dispatch(self, event: Event) -> None:
        with self._lock:
            subs = list(self._subscribers.get(event.topic, ()))
        for sub in subs:
            sub._deliver(event)

    def resync(self) -> None:
        for sub in self._all():
            sub._request_resync()

    def ensure_listener(self, url: str) -> None:
        loop = asyncio.get_running_loop()
        if self._listener is None or self._listener.done() or self._listener.get_loop() is not loop:
            self._listener = loop.create_task(self._listen(url))

    async def _listen(self, url: str) -> None:
        resync = _RateLimited(self.resync, RESYNC_INTERVAL_SECONDS)
        failing = False
        try:
            while True:
                client = _async_client(url)
                try:
                    async with client.pubsub() as pubsub:
                        await pubsub.psubscribe(CHANNEL_PREFIX + "*")
                        if failing:
                            failing = False
                            log.info("events.listener_recovered", "Valkey event listener recovered")
                        resync()
                        async for message in pubsub.listen():
                            if message["type"] != "pmessage":
                                continue
                            if (event := _parse_message(message)) is None:
                                continue
                            if event.topic == RESYNC:
                                resync()
                            else:
                                self.dispatch(event)
                except (redis.RedisError, OSError) as exc:
                    if not failing:
                        failing = True
                        log.warning(
                            "events.listener_failed", f"Valkey event listener failed: {exc}"
                        )
                finally:
                    await client.aclose()
                await asyncio.sleep(RECONNECT_SECONDS)
        finally:
            resync.cancel()


class _RateLimited:
    """Calls func at most once per interval; a call within the interval is delayed, not dropped."""

    def __init__(self, func, interval: float):
        self._func = func
        self._interval = interval
        self._last = -math.inf
        self._timer: asyncio.TimerHandle | None = None

    def __call__(self) -> None:
        if self._timer is not None:
            return
        loop = asyncio.get_running_loop()
        delay = max(0.0, self._last + self._interval - loop.time())
        self._timer = loop.call_later(delay, self._run)

    def _run(self) -> None:
        self._timer = None
        self._last = asyncio.get_running_loop().time()
        self._func()

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()


_hub = _Hub()
