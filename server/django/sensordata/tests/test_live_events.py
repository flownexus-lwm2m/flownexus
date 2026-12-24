#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import asyncio
import contextlib
import gc
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import redis
from asgiref.current_thread_executor import CurrentThreadExecutor
from asgiref.sync import ThreadSensitiveContext, async_to_sync, sync_to_async
from django.conf import settings
from django.core.handlers.asgi import ASGIHandler
from django.core.management import call_command
from django.db import connections, transaction
from django.db.backends.postgresql.base import DatabaseWrapper
from django.test import AsyncClient, Client
from django.urls import reverse

from core import events, middleware, sse
from core.db import release_db_connections
from sensordata.factories import (
    EndpointFactory,
    FirmwareFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.fota import cancel_firmware_update, start_firmware_update
from sensordata.models import EndpointOperation, Site
from sensordata.tasks import send_operation


@pytest.fixture(autouse=True)
def reset_event_state(monkeypatch):
    monkeypatch.setattr(events, "_publish_paused_until", 0.0)
    monkeypatch.setattr(sse, "_open_streams", 0)


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(events, "send", lambda topic, ids: calls.append((topic, ids)))
    return calls


def _collect(topics, action):
    async def run():
        async with events.subscribe(topics) as subscription:
            await sync_to_async(action)()
            received = []
            while batch := await subscription.get(0.05):
                received.extend(batch)
            return received

    return async_to_sync(run)()


class TestTopics:
    def test_site_topic(self):
        assert events.site_topic(3, "data") == "site.3.data"
        with pytest.raises(ValueError):
            events.site_topic(3, "unknown")

    @pytest.mark.parametrize(
        ("topic", "expected"),
        [
            ("site.12.operations", ("12", "operations")),
            ("site.unassigned.firmware", None),
            ("site.12.unknown", None),
            ("site.x.data", None),
            ("site.1.data.extra", None),
            ("", None),
        ],
    )
    def test_parse_topic(self, topic, expected):
        assert events.parse_topic(topic) == expected


@pytest.mark.django_db
class TestInProcessTransport:
    def test_publish_delivers_after_commit(self, django_capture_on_commit_callbacks):
        def action():
            with django_capture_on_commit_callbacks(execute=True):
                events.publish("site.1.data", [3, 1, 3])
                events.publish("site.2.data", [9])

        received = _collect(["site.1.data"], action)

        assert received == [events.Event("site.1.data", [1, 3])]

    def test_nothing_published_on_rollback(self, django_capture_on_commit_callbacks):
        def action():
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                try:
                    with transaction.atomic():
                        events.publish("site.1.data", [1])
                        raise RuntimeError("rollback")
                except RuntimeError:
                    pass
            assert callbacks == []

        assert _collect(["site.1.data"], action) == []

    def test_unsubscribe_on_exit(self):
        async def run():
            async with events.subscribe(["site.1.data"]):
                assert "site.1.data" in events._hub._subscribers
            assert "site.1.data" not in events._hub._subscribers

        async_to_sync(run)()

    def test_valkey_failure_is_logged_not_raised(self, settings):
        settings.EVENTS_URL = "redis://127.0.0.1:1/0"
        start = time.monotonic()
        events.send("site.1.data", [1])
        assert time.monotonic() - start < 1.0


class TestSubscriptionCoalescing:
    def test_merges_ids_per_topic_and_limits_rate(self, monkeypatch):
        monkeypatch.setattr(events, "COALESCE_SECONDS", 0.3)

        async def run():
            async with events.subscribe(["site.1.data", "site.2.data"]) as subscription:
                events.send("site.1.data", [1])
                assert await subscription.get(1) == [events.Event("site.1.data", [1])]
                for ids in ([3], [2, 3], [2]):
                    events.send("site.1.data", ids)
                events.send("site.2.data", [7])
                assert await subscription.get(1) == [events.Event("site.2.data", [7])]
                assert await subscription.get(0.05) == []
                assert await subscription.get(1) == [events.Event("site.1.data", [2, 3])]

        async_to_sync(run)()

    def test_summary_topic_coalesces_trailing_event_at_summary_interval(
        self, monkeypatch, settings
    ):
        monkeypatch.setattr(events, "COALESCE_SECONDS", 0.05)
        settings.EVENTS_SUMMARY_SECONDS = 0.3

        async def run():
            async with events.subscribe(["site.1.summary", "site.1.data"]) as subscription:
                events.send("site.1.summary", [])
                assert await subscription.get(1) == [events.Event("site.1.summary", [])]
                events.send("site.1.summary", [])
                events.send("site.1.summary", [])
                events.send("site.1.data", [5])
                assert await subscription.get(1) == [events.Event("site.1.data", [5])]
                assert await subscription.get(0.1) == []
                assert await subscription.get(1) == [events.Event("site.1.summary", [])]
                assert await subscription.get(0.05) == []

        async_to_sync(run)()

    def test_resync_replaces_pending_events(self):
        async def run():
            async with events.subscribe(["site.1.data"]) as subscription:
                events.send("site.1.data", [1])
                events._hub.resync()
                await asyncio.sleep(0)
                assert await subscription.get(1) == [events.Event(events.RESYNC, [])]
                assert await subscription.get(0.05) == []

        async_to_sync(run)()


class TestPublishBackoff:
    def test_failure_pauses_publishing_with_one_warning(self, settings, monkeypatch):
        settings.EVENTS_URL = "redis://fake"
        client = MagicMock()
        client.publish.side_effect = redis.ConnectionError("down")
        log = MagicMock()
        warning = log.warning
        monkeypatch.setattr(events, "_sync_client", lambda url: client)
        monkeypatch.setattr(events, "log", log)

        events.send("site.1.data", [1])
        events.send("site.1.data", [2])
        assert client.publish.call_count == 1
        assert warning.call_count == 1

        monkeypatch.setattr(events, "_publish_paused_until", time.monotonic() - 1)
        client.publish.side_effect = None
        events.send("site.1.data", [3])
        events.send("site.1.data", [4])
        assert [c.args[0] for c in client.publish.call_args_list[1:]] == [
            events.CHANNEL_PREFIX + "site.1.data",
            events.CHANNEL_PREFIX + events.RESYNC,
            events.CHANNEL_PREFIX + "site.1.data",
        ]
        assert warning.call_count == 1


class FakePubSub:
    down = False

    def __init__(self):
        self.items = asyncio.Queue()
        self.patterns = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        pass

    async def psubscribe(self, pattern):
        if self.down:
            raise redis.ConnectionError("down")
        self.patterns.append(pattern)

    async def listen(self):
        while True:
            item = await self.items.get()
            if isinstance(item, Exception):
                raise item
            yield item


class FakeValkey:
    def __init__(self):
        self.pubsub_ = FakePubSub()
        self.closed = False

    def pubsub(self):
        return self.pubsub_

    async def aclose(self):
        self.closed = True


async def _stop_listener():
    events._hub._listener.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await events._hub._listener


def _pmessage(topic, data):
    channel = (events.CHANNEL_PREFIX + topic).encode()
    return {"type": "pmessage", "pattern": b"", "channel": channel, "data": data}


class TestValkeyListener:
    def test_parses_messages_reconnects_and_resyncs(self, settings, monkeypatch):
        settings.EVENTS_URL = "redis://fake"
        clients = []

        def connect(url):
            clients.append(FakeValkey())
            return clients[-1]

        monkeypatch.setattr(events, "_async_client", connect)
        monkeypatch.setattr(events, "RECONNECT_SECONDS", 0)
        monkeypatch.setattr(events, "RESYNC_INTERVAL_SECONDS", 0)
        resync = [events.Event(events.RESYNC, [])]

        async def run():
            try:
                async with events.subscribe(["site.1.data"]) as subscription:
                    assert await subscription.get(1) == resync
                    first = clients[0].pubsub_
                    assert first.patterns == [events.CHANNEL_PREFIX + "*"]
                    for item in (
                        {"type": "psubscribe", "channel": b"x", "data": 1},
                        _pmessage("site.1.data", b"not json"),
                        _pmessage("site.1.data", b'["x"]'),
                        _pmessage("site.2.data", b"[9]"),
                        _pmessage("site.1.data", json.dumps([4, 5]).encode()),
                    ):
                        first.items.put_nowait(item)
                    assert await subscription.get(1) == [events.Event("site.1.data", [4, 5])]

                    first.items.put_nowait(redis.ConnectionError("restart"))
                    assert await subscription.get(1) == resync
                    assert len(clients) == 2
                    assert clients[0].closed
            finally:
                events._hub._listener.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await events._hub._listener

        async_to_sync(run)()

    @pytest.fixture
    def listener(self, settings, monkeypatch):
        settings.EVENTS_URL = "redis://fake"
        clients = []

        def connect(url):
            clients.append(FakeValkey())
            return clients[-1]

        monkeypatch.setattr(events, "_async_client", connect)
        monkeypatch.setattr(events, "RECONNECT_SECONDS", 0.01)
        return clients

    def test_resync_message_is_rate_limited(self, listener, monkeypatch):
        monkeypatch.setattr(events, "RESYNC_INTERVAL_SECONDS", 0.3)
        resync = [events.Event(events.RESYNC, [])]

        async def run():
            async with events.subscribe(["site.1.data"]) as subscription:
                assert await subscription.get(1) == resync
                listener[0].pubsub_.items.put_nowait(_pmessage(events.RESYNC, b"[]"))
                listener[0].pubsub_.items.put_nowait(_pmessage(events.RESYNC, b"[]"))
                assert await subscription.get(0.2) == []
                assert await subscription.get(0.3) == resync
                assert await subscription.get(0.4) == []
            await _stop_listener()

        async_to_sync(run)()

    def test_logs_only_first_failure_and_recovery(self, listener, monkeypatch):
        log = MagicMock()
        monkeypatch.setattr(events, "log", log)

        async def wait_for_clients(count):
            while len(listener) < count:
                await asyncio.sleep(0.01)

        async def run():
            async with events.subscribe(["site.1.data"]):
                await wait_for_clients(1)
                FakePubSub.down = True
                listener[0].pubsub_.items.put_nowait(redis.ConnectionError("down"))
                await wait_for_clients(5)
                FakePubSub.down = False
                await wait_for_clients(6)
                await asyncio.sleep(0.05)
            await _stop_listener()

        try:
            async_to_sync(run)()
        finally:
            FakePubSub.down = False
        assert log.warning.call_count == 1
        assert log.info.call_count == 1

    def test_listener_uses_tcp_keepalive(self):
        kwargs = events._async_client("redis://localhost:1/0").connection_pool.connection_kwargs
        assert kwargs["socket_keepalive"] is True
        assert kwargs["socket_keepalive_options"] == events.KEEPALIVE_OPTIONS


@pytest.mark.django_db
class TestPublishHooks:
    @pytest.fixture(autouse=True)
    def resource_types(self):
        call_command("sync_lwm2m_models")

    def test_registration_publishes_endpoint_change(
        self, leshan_client, sent, django_capture_on_commit_callbacks
    ):
        site = SiteFactory()
        endpoint = EndpointFactory(endpoint="urn:imei:live-reg", registered=False, site=site)
        payload = {
            "ep": endpoint.endpoint,
            "event": "registered",
            "time": "2026-01-01T00:00:00Z",
            "transport_security": "plaintext",
        }
        with (
            patch("sensordata.ingest.read_device_object.delay"),
            patch("sensordata.ingest.process_pending_operations.delay"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = leshan_client.post(
                reverse("post-registration-event"), payload, content_type="application/json"
            )

        assert resp.status_code == 201
        assert sent == [
            (f"site.{site.pk}.endpoints", [endpoint.pk]),
            (f"site.{site.pk}.summary", []),
        ]

    def test_timestamped_ingest_publishes_data(
        self, leshan_client, sent, django_capture_on_commit_callbacks
    ):
        endpoint = EndpointFactory(endpoint="urn:imei:live-data")
        node = {"kind": "singleResource", "id": 5700, "type": "FLOAT", "value": "21.5"}
        payload = {
            "ep": endpoint.endpoint,
            "transport_security": "plaintext",
            "val": [
                {"2026-01-01T00:00:00Z": {"nodes": {"/3303/0/5700": node}}},
                {"2026-01-01T00:01:00Z": {"nodes": {"/3303/0/5700": node}}},
            ],
        }
        with django_capture_on_commit_callbacks(execute=True):
            resp = leshan_client.post(
                reverse("post-timestamped-resource"), payload, content_type="application/json"
            )

        assert resp.status_code == 201
        assert sent == [
            (f"site.{endpoint.site_id}.data", [endpoint.pk]),
            (f"site.{endpoint.site_id}.summary", []),
        ]

    def test_operation_status_changes_publish(self, sent, django_capture_on_commit_callbacks):
        site = SiteFactory()
        endpoint = EndpointFactory(site=site)
        rt = ResourceTypeFactory(object_id=3, resource_id=14, data_type="STRING")
        with django_capture_on_commit_callbacks(execute=True):
            op = EndpointOperation.objects.create(
                endpoint=endpoint, resource_type=rt, str_value="+02:00", operation_type="write"
            )
        assert sent == [
            (f"site.{site.pk}.operations", [endpoint.pk]),
            (f"site.{site.pk}.summary", []),
        ]

        sent.clear()
        with (
            patch("sensordata.tasks.requests.put", return_value=MagicMock(status_code=200)),
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_operation(op.id)

        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.CONFIRMED
        assert (
            sent
            == [
                (f"site.{site.pk}.operations", [endpoint.pk]),
                (f"site.{site.pk}.summary", []),
            ]
            * 2
        )

    def test_firmware_update_state_changes_publish(self, sent, django_capture_on_commit_callbacks):
        site = SiteFactory()
        endpoint = EndpointFactory(site=site)
        with (
            patch("sensordata.tasks.process_pending_operations.delay"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            fw_update = start_firmware_update(endpoint, FirmwareFactory())
        topics = {topic for topic, _ in sent}
        assert topics == {
            f"site.{site.pk}.operations",
            f"site.{site.pk}.firmware",
            f"site.{site.pk}.summary",
        }

        sent.clear()
        with django_capture_on_commit_callbacks(execute=True):
            cancel_firmware_update(fw_update)
        assert (f"site.{site.pk}.firmware", [endpoint.pk]) in sent
        assert (f"site.{site.pk}.operations", [endpoint.pk]) in sent


@pytest.mark.django_db
class TestSiteTransferEvents:
    @pytest.fixture
    def admin_client(self, client):
        client.force_login(UserFactory(is_superuser=True, is_staff=True))
        return client

    def _post(self, client, data, capture):
        with capture(execute=True):
            response = client.post(reverse("fleet:endpoints-move"), data)
        assert response.status_code == 302

    def test_transfer_publishes_old_and_new_site(
        self, admin_client, sent, django_capture_on_commit_callbacks
    ):
        source, target = SiteFactory(), SiteFactory()
        endpoint = EndpointFactory(site=source)
        data = {
            "source": source.pk,
            "target": target.pk,
            "endpoints": [endpoint.endpoint],
        }
        self._post(admin_client, data, django_capture_on_commit_callbacks)
        assert sorted(sent) == sorted(
            [
                (f"site.{source.pk}.endpoints", [endpoint.pk]),
                (f"site.{source.pk}.summary", []),
                (f"site.{target.pk}.endpoints", [endpoint.pk]),
                (f"site.{target.pk}.summary", []),
            ]
        )

    def test_assign_publishes_default_and_new_site(
        self, admin_client, sent, django_capture_on_commit_callbacks
    ):
        site = SiteFactory()
        endpoint = EndpointFactory()
        data = {
            "source": Site.default().pk,
            "target": site.pk,
            "endpoints": [endpoint.endpoint],
        }
        self._post(admin_client, data, django_capture_on_commit_callbacks)
        assert sorted(sent) == sorted(
            [
                (f"site.{Site.default().pk}.endpoints", [endpoint.pk]),
                (f"site.{Site.default().pk}.summary", []),
                (f"site.{site.pk}.endpoints", [endpoint.pk]),
                (f"site.{site.pk}.summary", []),
            ]
        )

    def test_bulk_assign_publishes_default_and_new_site(
        self, admin_client, sent, django_capture_on_commit_callbacks
    ):
        site = SiteFactory()
        endpoints = [EndpointFactory(), EndpointFactory()]
        ids = sorted(e.pk for e in endpoints)
        data = {
            "source": Site.default().pk,
            "target": site.pk,
            "endpoints": [e.endpoint for e in endpoints],
        }
        self._post(admin_client, data, django_capture_on_commit_callbacks)
        assert sorted(sent) == sorted(
            [
                (f"site.{Site.default().pk}.endpoints", ids),
                (f"site.{Site.default().pk}.summary", []),
                (f"site.{site.pk}.endpoints", ids),
                (f"site.{site.pk}.summary", []),
            ]
        )


async def _next_chunk(content, timeout=2.0):
    return (await asyncio.wait_for(anext(content), timeout)).decode()


@pytest.mark.django_db
class TestEventStreamView:
    url = "/events/"

    def _get(self, user, query):
        async def run():
            client = AsyncClient()
            if user is not None:
                await client.aforce_login(user)
            response = await client.get(self.url, query)
            if response.streaming:
                await response.streaming_content.aclose()
            return response

        return async_to_sync(run)()

    def test_anonymous_is_forbidden(self):
        response = self._get(None, {"topics": "site.1.data"})
        assert response.status_code == 403

    @pytest.mark.parametrize("topics", ["", "site.1.bogus", "site.1.data,nope"])
    def test_rejects_invalid_topics(self, admin_user, topics):
        assert self._get(admin_user, {"topics": topics}).status_code == 400

    def test_member_gets_only_own_sites(self, site_user):
        user, site, _ = site_user
        other = SiteFactory()
        own = {"topics": f"site.{site.pk}.data,site.{site.pk}.operations"}
        assert self._get(user, own).status_code == 200
        assert self._get(user, {"topics": f"site.{other.pk}.data"}).status_code == 403
        default = {"topics": f"site.{Site.default().pk}.data"}
        assert self._get(user, default).status_code == 403
        assert self._get(user, {"topics": "site.unassigned.data"}).status_code == 400

    def test_inactive_site_is_denied(self):
        membership = SiteMembershipFactory(site=SiteFactory(is_active=False), user=UserFactory())
        query = {"topics": f"site.{membership.site_id}.data"}
        assert self._get(membership.user, query).status_code == 403

    def test_superuser_gets_any_site(self, admin_user):
        response = self._get(admin_user, {"topics": "site.1.data,site.999.firmware"})
        assert response.status_code == 200
        assert response["Content-Type"] == "text/event-stream"
        assert response["X-Accel-Buffering"] == "no"
        assert response["Cache-Control"] == "no-cache"

    def test_streams_coalesced_events_and_heartbeat(self, admin_user, monkeypatch):
        monkeypatch.setattr(events, "COALESCE_SECONDS", 0.3)
        monkeypatch.setattr(sse, "HEARTBEAT_SECONDS", 0.5)

        async def run():
            client = AsyncClient()
            await client.aforce_login(admin_user)
            response = await client.get(self.url, {"topics": "site.1.data"})
            content = response.streaming_content
            chunks = [await _next_chunk(content)]
            events.send("site.1.data", [1])
            chunks.append(await _next_chunk(content))
            events.send("site.1.data", [2])
            events.send("site.1.data", [3])
            events.send("site.2.data", [4])
            chunks.append(await _next_chunk(content))
            chunks.append(await _next_chunk(content))
            await content.aclose()
            return chunks

        chunks = async_to_sync(run)()

        assert chunks == [
            "retry: 5000\n\n",
            'event: site.1.data\ndata: {"ids": [1]}\n\n',
            'event: site.1.data\ndata: {"ids": [2, 3]}\n\n',
            ": heartbeat\n\n",
        ]

    def test_resync_is_streamed(self, admin_user):
        async def run():
            client = AsyncClient()
            await client.aforce_login(admin_user)
            response = await client.get(self.url, {"topics": "site.1.data"})
            content = response.streaming_content
            await _next_chunk(content)
            events._hub.resync()
            chunk = await _next_chunk(content)
            await content.aclose()
            return chunk

        assert async_to_sync(run)() == 'event: resync\ndata: {"ids": []}\n\n'

    def test_stream_ends_after_max_lifetime(self, admin_user, settings):
        settings.EVENTS_STREAM_MAX_SECONDS = 0.3

        async def run():
            client = AsyncClient()
            await client.aforce_login(admin_user)
            response = await client.get(self.url, {"topics": "site.1.data"})

            async def collect():
                return [chunk.decode() async for chunk in response.streaming_content]

            return await asyncio.wait_for(collect(), 3)

        assert async_to_sync(run)() == ["retry: 5000\n\n"]
        assert not sse._open_streams

    def test_stream_above_cap_is_rejected(self, admin_user, settings):
        settings.EVENTS_MAX_STREAMS_PER_WORKER = 0
        response = self._get(admin_user, {"topics": "site.1.data"})
        assert response.status_code == 503
        assert response["Retry-After"] == str(sse.RETRY_AFTER_SECONDS)

    def test_lifetime_has_jitter(self, admin_user, monkeypatch):
        factors = []

        def uniform(low, high):
            factors.append((low, high))
            return 0.0

        monkeypatch.setattr(sse.random, "uniform", uniform)

        async def run():
            client = AsyncClient()
            await client.aforce_login(admin_user)
            response = await client.get(self.url, {"topics": "site.1.data"})
            return [chunk.decode() async for chunk in response.streaming_content]

        assert async_to_sync(run)() == ["retry: 5000\n\n"]
        assert factors == [(0.9, 1.1)]


def _events_scope(user, topics="site.7.data"):
    client = Client()
    client.force_login(user)
    cookie = f"{settings.SESSION_COOKIE_NAME}={client.cookies[settings.SESSION_COOKIE_NAME].value}"
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/events/",
        "raw_path": b"/events/",
        "query_string": f"topics={topics}".encode(),
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"cookie", cookie.encode())],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


async def _serve(scope, send, disconnect):
    """Run one request through Django's ASGIHandler until disconnect is set."""
    requested = False

    async def receive():
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    await asyncio.wait_for(ASGIHandler()(scope, receive, send), 5)


@pytest.mark.django_db(transaction=True)
def test_stream_releases_db_and_unsubscribes_on_disconnect(admin_user, monkeypatch):
    connection_states = []

    def release_spy():
        def is_open():
            return any(c.connection is not None for c in connections.all(initialized_only=True))

        connection_states.append(is_open())
        release_db_connections()
        connection_states.append(is_open())

    monkeypatch.setattr(middleware, "release_db_connections", release_spy)
    scope = _events_scope(admin_user)

    async def run():
        messages = []
        disconnect = asyncio.Event()

        async def send(message):
            messages.append(message)
            if message.get("body"):
                assert "site.7.data" in events._hub._subscribers
                disconnect.set()

        await _serve(scope, send, disconnect)
        return messages

    messages = async_to_sync(run)()

    assert messages[0]["status"] == 200
    assert messages[1]["body"] == b"retry: 5000\n\n"
    assert connection_states == [True, False]
    assert "site.7.data" not in events._hub._subscribers
    assert not sse._open_streams


@pytest.fixture
def opened_connections(monkeypatch):
    opened = []
    connect = DatabaseWrapper.get_new_connection

    def spy(self, *args):
        opened.append(self)
        return connect(self, *args)

    monkeypatch.setattr(DatabaseWrapper, "get_new_connection", spy)
    return opened


@pytest.mark.django_db(transaction=True)
def test_disconnect_while_response_unwinds_releases_db(admin_user, monkeypatch, opened_connections):
    scope = _events_scope(admin_user)
    opened_connections.clear()
    run_until_future = CurrentThreadExecutor.run_until_future

    async def run():
        loop = asyncio.get_running_loop()
        disconnect = asyncio.Event()

        def unwind_slowly(self, future):
            run_until_future(self, future)
            loop.call_soon_threadsafe(disconnect.set)
            time.sleep(0.1)

        with monkeypatch.context() as patched:
            patched.setattr(CurrentThreadExecutor, "run_until_future", unwind_slowly)
            with contextlib.suppress(RuntimeError):
                await _serve(scope, AsyncMock(), disconnect)

    asyncio.run(run())
    assert opened_connections
    assert all(conn.connection is None for conn in opened_connections)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    ("path", "last_message"),
    [("/events/", "http.response.start"), ("/fleet/endpoints.csv", "http.response.body")],
)
def test_request_in_context_of_finished_request_releases_db(
    admin_user, opened_connections, path, last_message
):
    """uvicorn can start a keep-alive request in the context of the previous one."""
    EndpointFactory()
    scope = _events_scope(admin_user) | {"path": path, "raw_path": path.encode()}
    opened_connections.clear()

    async def run():
        started, previous_finished, disconnect = (asyncio.Event() for _ in range(3))

        async def send(message):
            if message["type"] != last_message:
                return
            started.set()
            await previous_finished.wait()
            disconnect.set()

        async with ThreadSensitiveContext():
            request = asyncio.ensure_future(_serve(scope, send, disconnect))
            await started.wait()
        previous_finished.set()
        await request

    asyncio.run(run())
    assert opened_connections
    assert all(conn.connection is None for conn in opened_connections)


async def _noop():
    pass


async def _request(scope, on_body=_noop):
    """Open a stream through the ASGIHandler, await on_body() at its first chunk, then close it."""
    statuses = []
    disconnect = asyncio.Event()

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])
        elif message.get("body"):
            await on_body()
            disconnect.set()

    task = asyncio.ensure_future(_serve(scope, send, disconnect))
    while not statuses and not task.done():
        await asyncio.sleep(0.01)
    if statuses[0] != 200:
        disconnect.set()
    await task
    return statuses[0]


@pytest.mark.django_db(transaction=True)
def test_per_worker_cap_frees_slot_on_disconnect(admin_user, settings):
    settings.EVENTS_MAX_STREAMS_PER_WORKER = 1
    scope = _events_scope(admin_user)
    statuses = {}

    async def open_second():
        statuses["second"] = await _request(scope)

    async def run():
        statuses["first"] = await _request(scope, open_second)
        statuses["third"] = await _request(scope)

    async_to_sync(run)()
    assert statuses == {"first": 200, "second": 503, "third": 200}


@pytest.mark.django_db(transaction=True)
def test_disconnect_before_response_is_sent_frees_slot(admin_user, settings, monkeypatch):
    settings.EVENTS_MAX_STREAMS_PER_WORKER = 1
    scope = _events_scope(admin_user)
    created = []

    async def run():
        disconnect = asyncio.Event()
        messages = []

        class Response(sse.StreamingHttpResponse):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(True)
                disconnect.set()

        with monkeypatch.context() as patched:
            patched.setattr(sse, "StreamingHttpResponse", Response)
            await _serve(scope, messages.append, disconnect)
        assert messages == []
        return await _request(scope)

    assert async_to_sync(run)() == 200
    assert created == [True]


@pytest.mark.django_db(transaction=True)
def test_failing_send_frees_slot_after_garbage_collection(admin_user, settings):
    settings.EVENTS_MAX_STREAMS_PER_WORKER = 1
    scope = _events_scope(admin_user)

    async def run():
        async def send(message):
            if message.get("body"):
                raise OSError("connection reset")

        with pytest.raises(OSError):
            await _serve(scope, send, asyncio.Event())
        gc.collect()
        await asyncio.sleep(0.05)
        status = await _request(scope)
        assert "site.7.data" not in events._hub._subscribers
        return status

    assert async_to_sync(run)() == 200
