#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Read operations: dispatch, retry, ingest of the answer, and isolation from FOTA."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
import requests
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from sensordata.factories import EndpointFactory, FirmwareFactory, UserFactory
from sensordata.fota import cancel_firmware_update, start_firmware_update
from sensordata.ingest import Source, ingest_timestamped
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Event,
    FirmwareUpdate,
    LatestResource,
    ResourceType,
)
from sensordata.services import Principal, queue_execute, queue_read, queue_write
from sensordata.tasks import (
    MAX_ATTEMPTS,
    STALE_SENDING_SECONDS,
    process_pending_operations,
    send_operation,
)

pytestmark = pytest.mark.django_db

ENDPOINT = "urn:imei:read"
TELEMETRY_QUERIES = {Source.DEVICE: 7, Source.OBSERVE: 8}
RECEIVED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
Status = EndpointOperation.Status


def node(resource_id, value, type_="STRING"):
    return {"kind": "singleResource", "id": resource_id, "type": type_, "value": str(value)}


def instance(*nodes, instance_id=0):
    return {"kind": "instance", "id": instance_id, "resources": list(nodes)}


class Answer:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self.body = body or {}
        self.text = str(self.body)

    def json(self):
        return self.body


def content(value):
    body = {"code": "2.05", "content": value, "received_at": RECEIVED_AT.isoformat()}
    return Answer(200, body)


class FakeDevice:
    """Leshan with one device: writes change what later reads return."""

    def __init__(self):
        self.calls = []
        self.params = []
        self.answers = {("GET", "/observations"): Answer(200, {"observations": []})}

    def request(self, method, url, params=None, json=None, **_):
        path = url.partition(f"/clients/{ENDPOINT}")[2]
        self.calls.append((method, path))
        self.params.append(params)
        answer = self.answers.get((method, path), Answer(200, {"code": "2.04"}))
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            answer = answer()
        if method == "PUT" and answer.status_code == 200:
            self.answers["GET", path] = content(json)
        return answer

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


@pytest.fixture(autouse=True)
def lwm2m_models(db):
    call_command("sync_lwm2m_models")


@pytest.fixture
def device():
    fake = FakeDevice()
    with patch("sensordata.tasks.requests") as mocked:
        mocked.Timeout = requests.Timeout
        mocked.get.side_effect = fake.get
        mocked.put.side_effect = fake.put
        mocked.post.side_effect = fake.post
        mocked.request.side_effect = fake.request
        yield fake


@pytest.fixture
def endpoint():
    now = timezone.now()
    return EndpointFactory(
        endpoint=ENDPOINT, binding_mode="UQ", last_registration_event_at=now, last_seen_at=now
    )


@pytest.fixture
def principal():
    return Principal.for_user(UserFactory(is_superuser=True))


@pytest.fixture
def read(principal, endpoint):
    return lambda path: queue_read(principal, ENDPOINT, path)


def values(path):
    object_id, instance_id, resource_id = map(int, path.strip("/").split("/"))
    rows = LatestResource.objects.filter(
        endpoint__endpoint=ENDPOINT,
        resource_type__object_id=object_id,
        instance_id=instance_id,
        resource_type__resource_id=resource_id,
    )
    return [row.get_value() for row in rows]


def send(operation):
    send_operation(operation.pk)
    operation.refresh_from_db()
    return operation


class TestAnswer:
    def test_resource(self, device, read):
        device.answers["GET", "/3303/0/5700"] = content(node(5700, 21.5, "FLOAT"))
        operation = send(read("/3303/0/5700"))

        assert (operation.status, operation.transmit_counter) == (Status.CONFIRMED, 1)
        assert (operation.coap_code, operation.failure_reason) == ("2.05", "")
        assert operation.timestamp_confirmed is not None and operation.duration_ms is not None
        assert operation.get_value() is None
        assert values("/3303/0/5700") == [21.5]
        assert LatestResource.objects.get().timestamp_created == RECEIVED_AT
        assert device.params == [{"timeout": 5}]

    def test_instance_skips_unknown_resources(self, device, read):
        device.answers["GET", "/3/1"] = content(
            instance(node(0, "ACME"), node(3, "v1"), node(4711, "?"), instance_id=1)
        )
        operation = send(read("3/1/"))

        assert (operation.resource_type, operation.object_id) == (None, 3)
        assert (operation.target_path, operation.status) == ("3/1", Status.CONFIRMED)
        assert (values("/3/1/0"), values("/3/1/3")) == (["ACME"], ["v1"])
        assert Event.objects.get().resources.count() == 2

    @pytest.mark.parametrize(
        "answer",
        [
            Answer(200, {"code": "2.05"}),
            Answer(200, ["2.05"]),
            content({"kind": "instance", "id": 5700}),
            content({"kind": "instance", "id": 5700, "resources": []}),
            content({"kind": "instance", "id": 5700, "resources": [{"value": "1"}]}),
            content(node(5701, 21.5, "FLOAT")),
            content({"kind": "unknown"}),
            content(node(5700, "warm", "FLOAT")),
            content(node(5700, "text", "STRING")),
        ],
    )
    def test_unusable_answer_fails_and_stores_nothing(self, device, read, answer):
        device.answers["GET", "/3303/0/5700"] = answer
        operation = send(read("/3303/0/5700"))

        assert (operation.status, operation.transmit_counter) == (Status.FAILED, 1)
        assert "cannot be stored" in operation.failure_reason
        assert operation.timestamp_confirmed is None
        assert not LatestResource.objects.exists()

    def test_operation_cancelled_in_flight_stores_nothing(self, device, read):
        operation = read("/3303/0/5700")

        def cancel():
            EndpointOperation.objects.update(status=Status.CANCELLED)
            return content(node(5700, 21.5, "FLOAT"))

        device.answers["GET", "/3303/0/5700"] = cancel
        assert send(operation).status == Status.CANCELLED
        assert not LatestResource.objects.exists()

    def test_dtls_endpoint_is_never_read_over_plaintext(self, device, read, endpoint):
        Endpoint.objects.update(transport_security="dtls_x509")
        send(read("/3/0"))
        assert device.params == [{"timeout": 5, "transport": "dtls_x509"}]


class TestRetry:
    @pytest.mark.parametrize("status_code", [404, 503])
    def test_unreachable_endpoint_defers_without_an_attempt(self, device, read, status_code):
        device.answers["GET", "/3/0"] = Answer(status_code)
        operation = send(read("/3/0"))
        assert (operation.status, operation.transmit_counter) == (Status.QUEUED, 0)

    @pytest.mark.parametrize("answer", [Answer(504), requests.Timeout()])
    def test_timeout_is_retried_and_never_ambiguous(self, device, read, answer):
        device.answers["GET", "/3/0"] = answer
        operation = read("/3/0")
        for _attempt in range(MAX_ATTEMPTS - 1):
            assert send(operation).status == Status.QUEUED
        assert send(operation).status == Status.FAILED
        assert operation.transmit_counter == MAX_ATTEMPTS

    def test_device_error_fails_at_once(self, device, read):
        device.answers["GET", "/3/0"] = Answer(502, {"code": "4.04"})
        operation = send(read("/3/0"))
        assert (operation.status, operation.coap_code) == (Status.FAILED, "4.04")

    @pytest.mark.parametrize(
        ("attempts", "status"), [(0, Status.QUEUED), (MAX_ATTEMPTS - 1, Status.FAILED)]
    )
    @pytest.mark.parametrize("path", ["/3/0", "/5/0/3", "/5/0/1"])
    def test_stale_sending_read_is_recovered(self, device, read, endpoint, path, attempts, status):
        device.answers["GET", path] = Answer(503)
        ResourceType.objects.filter(object_id=5, resource_id=1).update(operations="RW")
        operation = read(path)
        EndpointOperation.objects.update(
            status=Status.SENDING,
            transmit_counter=attempts,
            last_attempt=timezone.now() - timedelta(seconds=STALE_SENDING_SECONDS + 1),
        )
        process_pending_operations(ENDPOINT)
        operation.refresh_from_db()
        assert (operation.status, operation.transmit_counter) == (status, attempts + 1)


class TestWaitsForWrites:
    def test_ended_writes_do_not_retry_a_read(self, device, principal, read):
        device.answers["GET", "/3/0/14"] = Answer(504)
        operation = read("/3/0/14")
        for _write in range(MAX_ATTEMPTS):
            queue_write(principal, ENDPOINT, "/3/0/15", "Europe/Berlin")
        process_pending_operations(ENDPOINT)
        operation.refresh_from_db()
        assert (operation.status, operation.transmit_counter) == (Status.QUEUED, 1)
        assert device.calls.count(("PUT", "/3/0/15")) == MAX_ATTEMPTS

    @pytest.fixture
    def write(self, principal, endpoint):
        return queue_write(principal, ENDPOINT, "/3/0/14", "+02:00")

    def test_read_returns_the_value_written_before(self, device, write, read):
        operation = read("/3/0/14")
        assert send(operation).status == Status.QUEUED
        assert device.calls == []

        send(write)
        operation.refresh_from_db()
        assert device.calls == [("PUT", "/3/0/14"), ("GET", "/3/0/14")]
        assert (write.status, operation.status) == (Status.CONFIRMED, Status.CONFIRMED)
        assert values("/3/0/14") == ["+02:00"]

    def test_wake_up_sends_both_in_order(self, device, write, read):
        operation = read("/3/0/14")
        process_pending_operations(ENDPOINT)
        operation.refresh_from_db()
        assert device.calls == [("PUT", "/3/0/14"), ("GET", "/3/0/14")]
        assert operation.status == Status.CONFIRMED

    def test_read_waits_until_the_write_ends(self, device, write, read):
        device.answers["PUT", "/3/0/14"] = Answer(504)
        operation = read("/3/0/14")
        for _attempt in range(MAX_ATTEMPTS - 1):
            process_pending_operations(ENDPOINT)
            operation.refresh_from_db()
            assert (operation.status, operation.transmit_counter) == (Status.QUEUED, 0)
        device.answers["GET", "/3/0/14"] = content(node(14, "+00:00"))
        process_pending_operations(ENDPOINT)
        operation.refresh_from_db()
        write.refresh_from_db()
        assert (write.status, operation.status) == (Status.FAILED, Status.CONFIRMED)

    def test_ambiguous_execute_releases_the_read(self, device, principal, read):
        execute = queue_execute(principal, ENDPOINT, "/3/0/4")
        operation = read("/3/0/14")
        device.answers["POST", "/3/0/4"] = Answer(504)
        device.answers["GET", "/3/0/14"] = content(node(14, "+00:00"))
        assert send(execute).status == Status.AMBIGUOUS
        operation.refresh_from_db()
        assert operation.status == Status.CONFIRMED

    def test_only_reads_wait_and_only_for_earlier_writes(self, device, principal, read, endpoint):
        first = read("/3/0/14")
        device.answers["GET", "/3/0/14"] = content(node(14, "+00:00"))
        write = queue_write(principal, ENDPOINT, "/3/0/14", "+02:00")
        assert send(write).status == Status.CONFIRMED
        first.refresh_from_db()
        assert first.status == Status.CONFIRMED

        other = EndpointFactory(last_registration_event_at=timezone.now())
        queue_write(principal, other.endpoint, "/3/0/14", "x")
        assert send(read("/3/0/14")).status == Status.CONFIRMED

    def test_cancelled_update_releases_the_read(
        self, device, endpoint, read, django_capture_on_commit_callbacks
    ):
        update = start_firmware_update(endpoint, FirmwareFactory())
        operation = read("/3/0/14")
        device.answers["GET", "/3/0/14"] = content(node(14, "+00:00"))
        assert send(operation).status == Status.QUEUED
        with django_capture_on_commit_callbacks(execute=True):
            cancel_firmware_update(update)
        operation.refresh_from_db()
        assert operation.status == Status.CONFIRMED


class TestIsolation:
    def test_stale_object_5_does_not_drive_an_update(self, device, endpoint, read):
        operation = read("/5/0")
        update = start_firmware_update(endpoint, FirmwareFactory())
        before = FirmwareUpdate.objects.values().get()
        device.answers["GET", "/5/0"] = content(
            instance(node(3, 2, "INTEGER"), node(5, 8, "INTEGER"))
        )
        assert send(operation).status == Status.CONFIRMED
        assert FirmwareUpdate.objects.values().get() == before
        writes = EndpointOperation.objects.exclude(pk=operation.pk)
        assert [op.pk for op in writes] == [update.send_uri_operation_id]
        assert (values("/5/0/3"), values("/5/0/5")) == ([2], [8])

    @pytest.mark.parametrize("leftover", [(0, 8), (2, 0)])
    def test_late_leftover_stays_ignored_after_a_read(self, device, endpoint, read, leftover):
        def report(state, result, timestamp):
            nodes = {"/5/0/3": node(3, state, "INTEGER"), "/5/0/5": node(5, result, "INTEGER")}
            ingest_timestamped(
                ENDPOINT, [{timestamp.isoformat(): {"nodes": nodes}}], source=Source.OBSERVE
            )

        report(*leftover, timezone.now() - timedelta(hours=1))
        update = start_firmware_update(endpoint, FirmwareFactory())
        send(update.send_uri_operation)
        sent = timezone.now()
        answer = content(instance(node(3, 1, "INTEGER"), node(5, 0, "INTEGER")))
        answer.body["received_at"] = (sent + timedelta(milliseconds=300)).isoformat()
        device.answers["GET", "/5/0"] = answer
        assert send(read("/5/0")).status == Status.CONFIRMED

        report(*leftover, sent + timedelta(milliseconds=50))
        update.refresh_from_db()
        assert update.status == FirmwareUpdate.Status.URI_SENT

    def test_firmware_version_does_not_drive_an_update(self, device, endpoint, read):
        operation = read("/3/0")
        update = start_firmware_update(endpoint, FirmwareFactory(version="v2"))
        FirmwareUpdate.objects.update(status=FirmwareUpdate.Status.VERIFYING)
        device.answers["GET", "/3/0"] = content(instance(node(3, "v1")))
        assert send(operation).status == Status.CONFIRMED
        update.refresh_from_db()
        assert update.status == FirmwareUpdate.Status.VERIFYING
        endpoint.refresh_from_db()
        assert endpoint.firmware_version == "v1"

    def test_answer_does_not_dispatch_operations(
        self, device, endpoint, read, django_capture_on_commit_callbacks
    ):
        device.answers["GET", "/3/0/14"] = content(node(14, "+00:00"))
        operation = read("/3/0/14")
        with (
            patch("sensordata.ingest.process_pending_operations.delay") as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            send(operation)
        dispatch.assert_not_called()

    @pytest.mark.parametrize("source", [Source.DEVICE, Source.OBSERVE])
    def test_telemetry_needs_no_more_queries(self, endpoint, source):
        nodes = {"nodes": {"/3303/0/5700": node(5700, 21.5, "FLOAT")}}
        ingest_timestamped(ENDPOINT, [{"null": nodes}], source=source)
        with CaptureQueriesContext(connection) as ctx, transaction.atomic():
            ingest_timestamped(ENDPOINT, [{"null": nodes}], source=source)
        sql = [q["sql"] for q in ctx.captured_queries]
        assert len(sql) == TELEMETRY_QUERIES[source], sql


class TestModel:
    @pytest.mark.parametrize(
        "fields",
        [
            {"operation_type": "read"},
            {"operation_type": "write", "object_id": 3},
            {"operation_type": "read", "object_id": 3, "resource": True},
        ],
    )
    def test_target_constraint(self, endpoint, fields):
        fields = dict(fields)
        if fields.pop("resource", False):
            fields["resource_type"] = ResourceType.objects.get(object_id=3, resource_id=14)
        with pytest.raises(IntegrityError, match="one_target"), transaction.atomic():
            EndpointOperation.objects.create(endpoint=endpoint, **fields)

    def test_older_api_lists_but_does_not_create_reads(self, admin_client, read):
        read("/3/0")
        url = reverse("endpoint-operations", args=[ENDPOINT])
        (row,) = admin_client.get(url).json()
        assert (row["object_id"], row["instance_id"], row["resource_id"]) == (3, 0, None)
        assert (row["operation_type"], row["value"]) == ("read", None)

        payload = {"object_id": 3, "resource_id": 14, "instance_id": 0, "operation_type": "read"}
        response = admin_client.post(url, payload, content_type="application/json")
        assert response.status_code == 400
        assert "operation_type" in response.json()
        assert EndpointOperation.objects.count() == 1
