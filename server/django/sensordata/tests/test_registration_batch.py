#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Registration batch: order, isolation, equivalence with single requests, and query count."""

import threading
import time
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection, connections
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fleet.administration import move_endpoints
from sensordata import ingest
from sensordata.factories import (
    EndpointFactory,
    FirmwareFactory,
    ResourceTypeFactory,
    SiteFactory,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    LatestResource,
    Observation,
    Resource,
    ResourceType,
)

DTLS = Endpoint.TransportSecurity.DTLS_X509.value
PLAIN = Endpoint.TransportSecurity.PLAINTEXT.value
STATE_FIELDS = (
    "endpoint",
    "registered",
    "last_registration_event_at",
    "last_registered_at",
    "last_unregistered_at",
    "last_unregistered_expired",
    "last_seen_at",
    "lifetime",
    "binding_mode",
    "transport_security",
)


def at(minute):
    return f"2026-01-01T12:{minute:02}:00Z"


def item(ep, event="registered", minute=0, transport=DTLS, **extra):
    return {
        "ep": ep,
        "event": event,
        "time": at(minute),
        "transport_security": transport,
        **extra,
    }


def _types():
    for resource_id in (0, 1, 2):
        ResourceTypeFactory(object_id=10240, resource_id=resource_id, data_type=ResourceType.TIME)


@pytest.fixture(autouse=True)
def types(db):
    _types()


@pytest.fixture
def tasks():
    calls = []
    names = ("read_device_object", "read_firmware_object", "process_pending_operations")
    patches = [
        patch(
            f"sensordata.ingest.{name}.delay", side_effect=lambda ep, n=name: calls.append((n, ep))
        )
        for name in names
    ]
    for p in patches:
        p.start()
    yield calls
    for p in patches:
        p.stop()


@pytest.fixture
def post(leshan_client, tasks, django_capture_on_commit_callbacks):
    def _post(items):
        with django_capture_on_commit_callbacks(execute=True):
            return leshan_client.post(
                reverse("post-registration-batch"),
                {"items": items},
                content_type="application/json",
            )

    return _post


@pytest.fixture
def post_single(leshan_client, tasks, django_capture_on_commit_callbacks):
    def _post(body):
        with django_capture_on_commit_callbacks(execute=True):
            return leshan_client.post(
                reverse("post-registration-event"), body, content_type="application/json"
            )

    return _post


def state():
    return list(Endpoint.objects.order_by("endpoint").values(*STATE_FIELDS))


def broken_apply(endpoint, payload):
    if endpoint.endpoint == "broken":
        raise RuntimeError("bug")
    original_apply(endpoint, payload)


original_apply = ingest._apply_registration


class TestBatch:
    def test_url(self):
        assert reverse("post-registration-batch") == "/flownexus/ingest/registration/batch"

    def test_stores_all_items(self, post, tasks):
        response = post([item("b", lifetime=60, binding_mode="UQ"), item("a")])
        assert response.status_code == 200
        assert response.json() == {"accepted": 2, "rejected": []}
        b = Endpoint.objects.get(endpoint="b")
        assert (b.registered, b.lifetime, b.binding_mode) == (True, 60, "UQ")
        assert (Resource.objects.count(), LatestResource.objects.count()) == (2, 2)
        assert tasks == [("read_device_object", "b"), ("read_device_object", "a")]

    def test_events_of_one_device_are_applied_in_array_order(self, post, tasks):
        post(
            [
                item("a", "registered", 0),
                item("b", "registered", 0),
                item("a", "unregistered", 1, expired=True),
                item("a", "registered", 2),
                item("a", "updated", 3, lifetime=90),
                item("b", "unregistered", 1),
            ]
        )
        a, b = Endpoint.objects.order_by("endpoint")
        assert (a.registered, a.lifetime, a.last_unregistered_expired) == (True, 90, True)
        assert a.last_registration_event_at.minute == 3
        assert b.registered is False
        assert Resource.objects.count() == 6
        assert tasks == [("read_device_object", "a")]

    def test_result_equals_single_requests(self, post, post_single, tasks):
        items = [
            item("a", "registered", 5, PLAIN, binding_mode="U"),
            item("a", "updated", 3, PLAIN, lifetime=10),
            item("a", "updated", 6, DTLS, lifetime=20),
            item("a", "updated", 7, PLAIN, lifetime=30),
            item("b", "unregistered", 1, expired=False),
            item("a", "updated", 6, DTLS, lifetime=40),
        ]
        statuses = [post_single(body).status_code for body in items]
        assert statuses == [201, 201, 201, 403, 201, 201]
        single_state = state()
        single_rows = Resource.objects.count()
        single_tasks = list(dict.fromkeys(tasks))
        LatestResource.objects.all().delete()
        Resource.objects.all().delete()
        Endpoint.objects.all().delete()
        tasks.clear()

        body = post(items).json()
        assert [(r["index"], r["status"], r["code"]) for r in body["rejected"]] == [
            (3, 403, "transport_downgrade")
        ]
        assert state() == single_state
        assert Resource.objects.count() == single_rows
        assert tasks == single_tasks

    def test_redelivery_has_no_side_effects(self, post, tasks):
        items = [item("a"), item("b"), item("a", "unregistered", 1)]
        post(items)
        before = state()
        tasks.clear()
        with patch("core.events.send") as send:
            assert post([*items, items[0]]).json()["accepted"] == 4
        assert (state(), tasks, Resource.objects.count()) == (before, [], 3)
        send.assert_not_called()

    def test_stale_event_is_logged(self, post):
        with patch("sensordata.ingest.log") as log:
            post([item("a", "registered", 5), item("a", "updated", 3)])
        warning = log.bind.return_value.warning
        warning.assert_called_once()
        assert warning.call_args.args[0] == "device.registration_stale"
        assert log.bind.call_args.kwargs == {"device_id": "a", "registration_event": "updated"}

    def test_each_task_is_enqueued_once_per_endpoint(self, post, tasks):
        endpoint = EndpointFactory(endpoint="a", transport_security=DTLS)
        FirmwareUpdate.objects.create(
            endpoint=endpoint, firmware=FirmwareFactory(), status=FirmwareUpdate.Status.UPDATING
        )
        post([item("a", "registered", 0), item("a", "updated", 1), item("a", "updated", 2)])
        assert tasks == [
            ("read_device_object", "a"),
            ("read_firmware_object", "a"),
            ("process_pending_operations", "a"),
        ]

    def test_dispatch_is_decided_per_endpoint(self, post, tasks):
        operation_type = ResourceTypeFactory(
            object_id=3, resource_id=4, data_type=ResourceType.NONE
        )
        for name in ("idle", "observed", "pending"):
            EndpointFactory(
                endpoint=name, transport_security=DTLS, device_object_read_at=timezone.now()
            )
        row = Observation.objects.create(
            endpoint=Endpoint.objects.get(endpoint="observed"),
            path="/3303/0",
            status=Observation.Status.ACTIVE,
        )
        EndpointOperation.objects.create(
            endpoint=Endpoint.objects.get(endpoint="pending"),
            resource_type=operation_type,
            operation_type="execute",
        )
        post([item(name, "updated", 1) for name in ("idle", "observed", "pending")])
        assert tasks == [
            ("process_pending_operations", "observed"),
            ("process_pending_operations", "pending"),
        ]
        row.refresh_from_db()
        assert row.status == Observation.Status.ACTIVE
        post([item("observed", "registered", 2)])
        row.refresh_from_db()
        assert row.status == Observation.Status.PENDING

    def test_publishes_one_event_per_site(self, post):
        site, other = SiteFactory(), SiteFactory()
        a = EndpointFactory(endpoint="a", site=site)
        b = EndpointFactory(endpoint="b", site=site)
        c = EndpointFactory(endpoint="c", site=other)
        with patch("core.events.send") as send:
            post([item("a"), item("b"), item("c"), item("a", "updated", 1)])
        assert [call.args for call in send.call_args_list] == [
            (f"site.{site.pk}.endpoints", sorted([a.pk, b.pk])),
            (f"site.{site.pk}.summary", []),
            (f"site.{other.pk}.endpoints", [c.pk]),
            (f"site.{other.pk}.summary", []),
        ]


class TestQueryCount:
    @pytest.mark.parametrize("event", ["registered", "updated", "unregistered"])
    @pytest.mark.parametrize("known", [True, False])
    def test_queries_do_not_depend_on_the_batch_size(self, post, post_single, event, known):
        def names(prefix, count):
            result = [f"{prefix}-{i}" for i in range(count)]
            if known:
                for name in result:
                    EndpointFactory(endpoint=name, transport_security=DTLS)
            return result

        def queries(send, body):
            with CaptureQueriesContext(connection) as ctx:
                assert send(body).status_code in (200, 201)
            return len(ctx.captured_queries)

        post([item("warm-up", name) for name in ("registered", "updated", "unregistered")])
        single = queries(post_single, item(*names("single", 1), event, 1))
        small = queries(post, [item(name, event, 1) for name in names("small", 2)])
        large = queries(post, [item(name, event, 1) for name in names("large", 50)])
        assert small == large
        assert large / 50 < single / 10

    def test_locks_endpoints_in_id_order(self, post):
        with CaptureQueriesContext(connection) as ctx:
            post([item("b"), item("a")])
        locks = [q["sql"] for q in ctx.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        assert locks
        assert all('ORDER BY "sensordata_endpoint"."id" ASC' in sql for sql in locks)


class TestIsolation:
    def test_invalid_items_do_not_affect_the_others(self, post):
        EndpointFactory(endpoint="secured", transport_security=DTLS)
        with patch("core.audit.log_audit") as log_audit:
            body = post(
                [
                    item("good"),
                    {"ep": "no-event", "time": at(0), "transport_security": DTLS},
                    item("secured", transport=PLAIN),
                    "not an object",
                    item("bad-lifetime", lifetime=0),
                    item("good", "updated", 1),
                ]
            ).json()
        assert body["accepted"] == 2
        assert [(r["index"], r["status"], r.get("code")) for r in body["rejected"]] == [
            (1, 400, None),
            (2, 403, "transport_downgrade"),
            (3, 400, None),
            (4, 400, None),
        ]
        assert set(Endpoint.objects.values_list("endpoint", flat=True)) == {"good", "secured"}
        assert set(Resource.objects.values_list("endpoint__endpoint", flat=True)) == {"good"}
        log_audit.assert_called_once()
        assert log_audit.call_args.args[0] == "security.transport_downgrade_blocked"
        assert log_audit.call_args.kwargs["device_id"] == "secured"

    def test_unexpected_error_is_limited_to_its_item(self, post, tasks):
        with (
            patch.object(ingest, "_apply_registration", broken_apply),
            patch("core.events.send") as send,
        ):
            body = post(
                [item("z"), item("broken"), item("a"), item("a", "updated", 1), item("a", "bad")]
            ).json()
        assert body["accepted"] == 3
        assert body["rejected"][0] == {"index": 1, "status": 500, "detail": "Internal error."}
        assert (body["rejected"][1]["index"], body["rejected"][1]["status"]) == (4, 400)
        assert set(Endpoint.objects.values_list("endpoint", flat=True)) == {"a", "z"}
        assert set(Resource.objects.values_list("endpoint__endpoint", flat=True)) == {"a", "z"}
        assert sorted(tasks) == [("read_device_object", "a"), ("read_device_object", "z")]
        published = {pk for call in send.call_args_list for pk in call.args[1]}
        assert published == set(Endpoint.objects.values_list("pk", flat=True))

    def test_later_events_of_a_failed_device_are_retried_too(self, post):
        def apply(endpoint, payload):
            if endpoint.endpoint == "a" and payload.event == "registered":
                raise RuntimeError("bug")
            original_apply(endpoint, payload)

        items = [
            item("a", "updated", 0),
            item("a", "registered", 1),
            item("b", "registered", 1),
            item("a", "updated", 2),
        ]
        with patch.object(ingest, "_apply_registration", apply):
            body = post(items).json()
        assert [(r["index"], r["status"]) for r in body["rejected"]] == [(1, 500), (3, 500)]
        assert Endpoint.objects.get(endpoint="a").last_registration_event_at.minute == 0
        assert Endpoint.objects.get(endpoint="b").registered is True

    def test_redo_locks_first_and_goes_by_name(self, post):
        for name in ("z", "broken", "b"):
            EndpointFactory(endpoint=name, transport_security=DTLS)
        seen = []

        def apply(endpoint, payload):
            seen.append((endpoint.endpoint, payload.event))
            broken_apply(endpoint, payload)

        items = [
            item("z"),
            item("broken"),
            item("b"),
            item("new"),
            item("b", "updated", 1),
        ]
        with (
            patch.object(ingest, "_apply_registration", apply),
            patch("sensordata.views.lock_endpoints", wraps=ingest.lock_endpoints) as lock,
        ):
            lock.side_effect = lambda names: seen.append("lock") or ingest.lock_endpoints(names)
            post(items)
        redo = seen[seen.index("lock") + 1 :]
        assert redo == [
            ("b", "registered"),
            ("b", "updated"),
            ("broken", "registered"),
            ("new", "registered"),
            ("z", "registered"),
        ]
        lock.assert_called_once()

    def test_database_failure_fails_the_whole_batch(self, post, leshan_client):
        leshan_client.raise_request_exception = False
        with patch("sensordata.views.record_registration_batch", side_effect=OperationalError):
            assert post([item("a")]).status_code == 500
        assert not Endpoint.objects.exists()

    @pytest.mark.parametrize("items", [None, [], {}, [item("a")] * 501])
    def test_rejects_an_empty_or_oversized_batch(self, post, items):
        assert post(items).status_code == 400
        assert not Resource.objects.exists()

    def test_accepts_the_maximum_size(self, post):
        items = [item(f"ep-{i}", minute=i % 60) for i in range(500)]
        assert post(items).json() == {"accepted": 500, "rejected": []}

    def test_requires_the_leshan_token(self, client):
        response = client.post(
            reverse("post-registration-batch"),
            {"items": [item("a")]},
            content_type="application/json",
        )
        assert response.status_code == 403


class TestBrokerFailure:
    @pytest.fixture
    def refuse(self, tasks):
        def run(names):
            calls = []

            def delay(ep):
                calls.append(ep)
                if ep in names:
                    raise ConnectionError("broker")

            return patch("sensordata.ingest.read_device_object.delay", side_effect=delay), calls

        return run

    def test_one_failure_does_not_drop_the_other_tasks(self, post, refuse):
        broker, calls = refuse({"a"})
        with broker, patch("sensordata.ingest.log") as log:
            assert post([item("a"), item("b"), item("c")]).status_code == 200
        assert calls == ["a", "b", "c"]
        assert log.error.call_args.args[0] == "ingest.enqueue_failed"
        assert log.error.call_args.kwargs["device_id"] == "a"
        queued = Endpoint.objects.exclude(device_object_read_queued_at=None)
        assert set(queued.values_list("endpoint", flat=True)) == {"b", "c"}

    def test_next_event_repeats_the_read(self, post, refuse, tasks):
        broker, _ = refuse({"a"})
        with broker:
            post([item("a")])
        post([item("a", "updated", 1)])
        assert tasks == [("read_device_object", "a")]

    def test_dead_broker_is_not_tried_for_each_task(self, post, refuse):
        names = [f"ep-{i}" for i in range(20)]
        broker, calls = refuse(set(names))
        with broker, patch.object(ingest, "ENQUEUE_FAILURE_SECONDS", 1e-9):
            assert post([item(name) for name in names]).status_code == 200
        assert len(calls) == 1
        assert not Endpoint.objects.exclude(device_object_read_queued_at=None).exists()


def notification(ep, **fields):
    node = {"kind": "singleResource", "id": 5700, "type": "FLOAT", "value": "1.0"}
    return {
        "ep": ep,
        "source": "observe",
        "transport_security": DTLS,
        "val": [{"null": {"nodes": {"/3303/0/5700": node}}}],
        **fields,
    }


def run_both(leshan_client, step, telemetry, registrations):
    """Post both batches; the telemetry pauses after its first call of step."""
    reached = threading.Event()
    bodies = {}
    original = getattr(ingest, step)

    def slow(*args):
        result = original(*args)
        if not reached.is_set():
            reached.set()
            time.sleep(0.5)
        return result

    def run(url, items):
        try:
            bodies[url] = leshan_client.post(
                reverse(url), {"items": items}, content_type="application/json"
            ).json()
        finally:
            connections.close_all()

    with patch.object(ingest, step, slow):
        first = threading.Thread(target=run, args=("post-timestamped-batch", telemetry))
        second = threading.Thread(target=run, args=("post-registration-batch", registrations))
        first.start()
        assert reached.wait(timeout=30)
        second.start()
        first.join()
        second.join()
    return bodies


@pytest.mark.django_db(transaction=True)
def test_registrations_and_notifications_do_not_deadlock(leshan_client, tasks):
    ResourceTypeFactory()
    names = [f"ep-{i}" for i in range(3)]
    for name in names:
        endpoint = EndpointFactory(
            endpoint=name, transport_security=DTLS, last_seen_at=timezone.now()
        )
        Observation.objects.create(endpoint=endpoint, path="/3303/0")
    telemetry = [notification(name) for name in reversed(names)]
    bodies = run_both(leshan_client, "_record_notifications", telemetry, [item(n) for n in names])
    assert bodies == {
        "post-timestamped-batch": {"accepted": 3, "rejected": []},
        "post-registration-batch": {"accepted": 3, "rejected": []},
    }


@pytest.mark.django_db(transaction=True)
def test_batches_with_a_new_and_a_known_endpoint_do_not_deadlock(leshan_client, tasks):
    ResourceTypeFactory()
    EndpointFactory(endpoint="zz", transport_security=DTLS)
    names = ["new", "zz"]
    bodies = run_both(
        leshan_client,
        "_sending_endpoint",
        [notification(name) for name in names],
        [item(name) for name in names],
    )
    assert bodies == {
        "post-timestamped-batch": {"accepted": 2, "rejected": []},
        "post-registration-batch": {"accepted": 2, "rejected": []},
    }


def telemetry_queries(leshan_client, items):
    with CaptureQueriesContext(connection) as ctx:
        response = leshan_client.post(
            reverse("post-timestamped-batch"), {"items": items}, content_type="application/json"
        )
    assert response.json() == {"accepted": len(items), "rejected": []}
    return [q["sql"] for q in ctx.captured_queries]


def test_notifications_update_all_observations_in_one_ordered_step(leshan_client, tasks):
    ResourceTypeFactory()
    now = timezone.now()
    node = notification("x")["val"][0]["null"]["nodes"]["/3303/0/5700"]
    for name in "ab":
        endpoint = EndpointFactory(endpoint=name, transport_security=DTLS, last_seen_at=now)
        for path in ("/3303/0", "/3303/1/5700", "/3303/2"):
            Observation.objects.create(endpoint=endpoint, path=path)
    items = [
        notification(name, val=[{"null": {"nodes": {f"/3303/{instance}/5700": node}}}])
        for name, instance in (("b", 1), ("b", 0), ("a", 1))
    ]
    queries = telemetry_queries(leshan_client, items)
    updates = [sql for sql in queries if "UPDATE sensordata_observation" in sql]
    assert len(updates) == 1
    assert "ORDER BY o.endpoint_id, o.id FOR UPDATE" in updates[0]
    updated = Observation.objects.exclude(last_notification_at=None).order_by("pk")
    assert list(updated.values_list("endpoint__endpoint", "path")) == [
        ("a", "/3303/1/5700"),
        ("b", "/3303/0"),
        ("b", "/3303/1/5700"),
    ]


def test_registrations_reset_observations_in_order(post):
    for name in "ab":
        Observation.objects.create(endpoint=EndpointFactory(endpoint=name), path="/3303/0")
    with CaptureQueriesContext(connection) as ctx:
        post([item("b"), item("a")])
    updates = [
        q["sql"] for q in ctx.captured_queries if 'UPDATE "sensordata_observation"' in q["sql"]
    ]
    assert len(updates) == 1
    assert "ORDER BY" in updates[0]
    assert "FOR UPDATE" in updates[0]


def test_hooks_run_in_endpoint_id_order(leshan_client, tasks):
    ResourceTypeFactory()
    for name in "ba":
        EndpointFactory(endpoint=name, transport_security=DTLS)
    calls = []
    with patch.object(
        ingest, "POST_INGEST_HOOKS", (lambda endpoint, *_: calls.append(endpoint.endpoint),)
    ):
        telemetry_queries(leshan_client, [notification(name) for name in "aba"])
    assert calls == ["b", "a", "a"]


@pytest.mark.parametrize(
    ("transport", "names", "locks"),
    [(DTLS, "ba", False), (PLAIN, "ba", True), (DTLS, "ban", True)],
)
def test_telemetry_locks_known_endpoints_before_a_create_or_transport_change(
    leshan_client, tasks, transport, names, locks
):
    ResourceTypeFactory()
    for name in "ba":
        EndpointFactory(endpoint=name, transport_security=transport)
    queries = telemetry_queries(leshan_client, [notification(name) for name in names])
    ordered = 'ORDER BY "sensordata_endpoint"."id" ASC FOR NO KEY UPDATE'
    lock = [i for i, sql in enumerate(queries) if sql.endswith(ordered) and "LIMIT" not in sql]
    writes = [
        i
        for i, sql in enumerate(queries)
        if sql.startswith(('INSERT INTO "sensordata_endpoint"', 'UPDATE "sensordata_endpoint"'))
    ]
    assert bool(lock) is locks
    assert bool(writes) is locks
    if locks:
        assert lock[0] < writes[0]


def test_moving_endpoints_locks_in_id_order():
    source, target = SiteFactory(), SiteFactory()
    names = [EndpointFactory(endpoint=name, site=source).endpoint for name in "ba"]
    with CaptureQueriesContext(connection) as ctx:
        assert move_endpoints(source, target, names) == 2
    lock = next(q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"])
    assert lock.endswith("ORDER BY 1 ASC FOR UPDATE")
    assert lock.startswith('SELECT "sensordata_endpoint"."id"')


def test_telemetry_locks_all_endpoints_before_it_writes(leshan_client, tasks):
    ResourceTypeFactory(object_id=3, resource_id=3, data_type=ResourceType.STRING)
    now = timezone.now()
    endpoints = [
        EndpointFactory(endpoint=name, transport_security=DTLS, last_seen_at=now) for name in "ab"
    ]
    version = {"kind": "singleResource", "id": 3, "type": "STRING", "value": "1.0"}
    items = [notification(name, val=[{"null": {"nodes": {"/3/0/3": version}}}]) for name in "ba"]
    with CaptureQueriesContext(connection) as ctx:
        leshan_client.post(
            reverse("post-timestamped-batch"), {"items": items}, content_type="application/json"
        )
    queries = [q["sql"] for q in ctx.captured_queries]
    lock = next(i for i, sql in enumerate(queries) if "FOR NO KEY UPDATE" in sql)
    write = next(i for i, sql in enumerate(queries) if "INSERT INTO sensordata" in sql)
    assert lock < write
    assert all(str(e.pk) in queries[lock] for e in endpoints)


@pytest.mark.django_db(transaction=True)
def test_concurrent_batches_in_opposite_order_do_not_deadlock(leshan_client, tasks):
    known = [EndpointFactory(endpoint=f"known-{i}").endpoint for i in range(10)]
    barrier = threading.Barrier(2)
    results = []

    def run(offset, reverse_order):
        try:
            for minute in range(10):
                names = [*known, *(f"new-{minute}-{i}" for i in range(10))]
                if reverse_order:
                    names.reverse()
                items = [item(name, "updated", 2 * minute + offset) for name in names]
                barrier.wait(timeout=30)
                response = leshan_client.post(
                    reverse("post-registration-batch"),
                    {"items": items},
                    content_type="application/json",
                )
                results.append(response.json())
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=args) for args in ((0, False), (1, True))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results == [{"accepted": 20, "rejected": []}] * 20
    assert Resource.objects.count() == 400
