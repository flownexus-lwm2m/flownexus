#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""When /3 is read after registration events, and how a read of a sleeping device is deferred."""

from datetime import timedelta
from unittest.mock import DEFAULT, MagicMock, patch

import pytest
import requests
from django.core.management import call_command
from django.utils import timezone

from sensordata import ingest
from sensordata.factories import EndpointFactory, FirmwareFactory
from sensordata.models import Endpoint, EndpointOperation, FirmwareUpdate, ResourceType
from sensordata.services import Reachability
from sensordata.tasks import _update_device_read, read_device_object

HOUR = timedelta(hours=1)
CONTENT = {
    "kind": "obj",
    "id": 3,
    "instances": [
        {
            "kind": "instance",
            "id": 0,
            "resources": [{"kind": "singleResource", "id": 3, "type": "STRING", "value": "v1.0.0"}],
        }
    ],
}


@pytest.fixture(autouse=True)
def types(db):
    call_command("sync_lwm2m_models")


@pytest.fixture
def enqueued():
    with (
        patch("sensordata.ingest.read_device_object.delay") as delay,
        patch("sensordata.ingest.read_firmware_object.delay"),
        patch("sensordata.ingest.process_pending_operations.delay"),
    ):
        yield delay


@pytest.fixture
def record(enqueued, django_capture_on_commit_callbacks):
    """Record an event now and return True if it enqueued a read."""

    def run(event, ep="ep", **kwargs):
        enqueued.reset_mock()
        with django_capture_on_commit_callbacks(execute=True):
            ingest.record_registration_event(ep, event, timezone.now(), **kwargs)
        return enqueued.called

    return run


@pytest.fixture
def read():
    """Run the task with an answer of Leshan; return the result, the request and the log."""

    def run(status=200, ep="ep", content=CONTENT, **kwargs):
        answer = MagicMock(status_code=status, text="reason")
        answer.json.return_value = {"content": content}
        with (
            patch("sensordata.tasks.requests.get", return_value=answer, **kwargs) as get,
            patch("sensordata.tasks.log") as log,
        ):
            return read_device_object(ep), get, log

    return run


def endpoint(**kwargs):
    now = timezone.now()
    defaults = {
        "endpoint": "ep",
        "registered": True,
        "binding_mode": "UQ",
        "last_registration_event_at": now,
        "last_seen_at": now,
        "lifetime": 86400,
    }
    return EndpointFactory(**defaults | kwargs)


def sleeping(**kwargs):
    past = timezone.now() - HOUR
    return endpoint(last_registration_event_at=past, last_seen_at=past, **kwargs)


def start_update(ep, status):
    return FirmwareUpdate.objects.create(
        endpoint=ep, firmware=FirmwareFactory(version="v2.0.0"), status=status
    )


class TestReadRule:
    @pytest.mark.parametrize(
        ("age", "expected"), [(None, True), (23 * HOUR, False), (31 * HOUR, True)]
    )
    @pytest.mark.parametrize("event", ["registered", "updated"])
    @pytest.mark.parametrize("binding", ["U", "UQ"])
    def test_missing_or_old_metadata_is_read(self, record, event, binding, age, expected):
        endpoint(device_object_read_at=age and timezone.now() - age, binding_mode=binding)
        assert record(event) is expected

    @pytest.mark.parametrize("read_age", [None, 31 * HOUR])
    @pytest.mark.parametrize(
        ("event", "minutes", "expected"),
        [("updated", 59, False), ("updated", 61, True), ("registered", 1, True)],
    )
    def test_failed_read_delays_only_updated(self, record, read_age, event, minutes, expected):
        now = timezone.now()
        endpoint(
            device_object_read_at=read_age and now - read_age,
            device_object_read_attempted_at=now - timedelta(minutes=minutes),
        )
        assert record(event) is expected

    def test_updates_spread_the_reads_of_a_fleet(self):
        now = timezone.now()
        fleet = [
            EndpointFactory.build(endpoint=f"ep-{i}", device_object_read_at=now - 27 * HOUR)
            for i in range(200)
        ]
        due = [ingest._device_read_due(ep, False, None, now) for ep in fleet]
        assert 60 < sum(due) < 140
        assert all(ingest._device_read_due(ep, True, None, now) for ep in fleet)

    def test_unregistered_does_not_read(self, record):
        endpoint(device_object_read_owed=True)
        assert record("unregistered") is False

    @pytest.mark.parametrize("event", ["registered", "updated"])
    @pytest.mark.parametrize(
        "status", [FirmwareUpdate.Status.UPDATING, FirmwareUpdate.Status.VERIFYING]
    )
    def test_version_check_always_reads(self, record, event, status):
        now = timezone.now()
        ep = endpoint(
            device_object_read_at=now,
            device_object_read_queued_at=now,
            device_object_read_attempted_at=now,
        )
        start_update(ep, status)
        assert record(event) is True
        assert record(event) is True

    @pytest.mark.parametrize(
        ("event", "op_status", "expected"),
        [
            ("registered", EndpointOperation.Status.SENDING, True),
            ("registered", EndpointOperation.Status.QUEUED, False),
            ("updated", EndpointOperation.Status.SENDING, False),
        ],
    )
    def test_registration_during_the_execute_reads(self, record, event, op_status, expected):
        ep = endpoint(device_object_read_at=timezone.now())
        update = start_update(ep, FirmwareUpdate.Status.DOWNLOADED)
        update.execute_operation = EndpointOperation.objects.create(
            endpoint=ep,
            resource_type=ResourceType.objects.get(object_id=5, resource_id=2),
            operation_type="execute",
            status=op_status,
        )
        update.save()
        assert record(event) is expected


class TestDeduplication:
    def test_queued_read_is_not_repeated_until_it_expires(self, record):
        endpoint()
        assert record("registered") is True
        assert record("registered") is False
        Endpoint.objects.update(
            device_object_read_queued_at=timezone.now() - ingest.DEVICE_READ_QUEUED_EXPIRY
        )
        assert record("registered") is True

    def test_failed_read_does_not_block_the_next_registration(self, record, read):
        endpoint(binding_mode="U")
        assert record("registered") is True
        assert read(404)[0] is False
        assert record("updated") is False
        assert record("registered") is True

    def test_registration_during_a_read_enqueues_its_own(self, record):
        endpoint(binding_mode="U")
        assert record("registered") is True
        during = []

        def get(*args, **kwargs):
            during.append(record("registered"))
            raise requests.ConnectionError

        with patch("sensordata.tasks.requests.get", side_effect=get):
            read_device_object("ep")
        assert during == [True]


class TestDeferredRead:
    def test_sleeping_device_is_not_called(self, read):
        sleeping()
        result, get, log = read()
        assert result is False
        get.assert_not_called()
        log.error.assert_not_called()
        assert log.info.call_args.args[0] == "device.read_object3_deferred"
        assert Endpoint.objects.get().device_object_read_owed is True

    @pytest.mark.parametrize("status", [503, 504])
    def test_queue_mode_device_without_answer_is_deferred(self, read, status):
        endpoint()
        result, get, log = read(status)
        assert result is False
        get.assert_called_once()
        log.error.assert_not_called()
        assert log.info.call_args.args[0] == "device.read_object3_deferred"
        assert log.info.call_args.kwargs["status_code"] == status
        assert Endpoint.objects.get().device_object_read_owed is True

    @pytest.mark.parametrize(
        ("binding", "status"), [("U", 503), ("U", 504), ("UQ", 404), ("UQ", 502), ("UQ", 500)]
    )
    def test_other_failures_are_errors(self, read, binding, status):
        endpoint(binding_mode=binding)
        result, _, log = read(status)
        assert result is False
        assert log.error.call_args.args[0] == "device.read_object3_failed"
        assert Endpoint.objects.get().device_object_read_owed is False

    def test_connection_error_is_an_error(self, read):
        endpoint()
        _, _, log = read(side_effect=requests.ConnectionError)
        assert log.error.call_args.args[0] == "device.read_object3_failed"
        assert Endpoint.objects.get().device_object_read_owed is False

    @pytest.mark.parametrize("event", ["registered", "updated"])
    def test_next_event_reads_until_success(self, record, read, event):
        sleeping(device_object_read_at=timezone.now() - HOUR)
        read()
        assert record(event) is True
        assert record(event) is False
        assert read(504)[0] is False
        assert record(event) is True
        assert read()[0] is True
        stored = Endpoint.objects.get()
        assert stored.device_object_read_owed is False
        assert stored.device_object_read_queued_at is None
        assert timezone.now() - stored.device_object_read_at < timedelta(minutes=1)
        assert stored.firmware_version == "v1.0.0"
        assert record(event) is False

    @pytest.mark.parametrize(
        "answer",
        [{"status": 502}, {"content": {"kind": "obj"}}, {"content": None}],
    )
    def test_device_error_or_invalid_content_ends_the_deferral(self, record, read, answer):
        endpoint(device_object_read_owed=True)
        assert read(**answer)[0] is False
        stored = Endpoint.objects.get()
        assert (stored.device_object_read_at, stored.device_object_read_owed) == (None, False)
        assert record("updated") is False
        assert record("registered") is True

    @pytest.mark.parametrize(("binding", "owed"), [("U", False), ("UQ", True)])
    def test_unreachable_device_stays_owed_only_in_queue_mode(self, read, binding, owed):
        endpoint(binding_mode=binding, device_object_read_owed=True)
        assert read(404)[0] is False
        assert Endpoint.objects.get().device_object_read_owed is owed


@pytest.fixture
def send(enqueued, django_capture_on_commit_callbacks):
    """Ingest a Send or notification and return the number of enqueued reads."""

    def run(source=ingest.Source.DEVICE, count=1, path="/3/0/9"):
        enqueued.reset_mock()
        node = {"kind": "singleResource", "id": 9, "type": "INTEGER", "value": "90"}
        payload = ingest.TimestampedPayload(
            "ep", [{"null": {"nodes": {path: node}}}], source, "plaintext"
        )
        with django_capture_on_commit_callbacks(execute=True):
            assert ingest.ingest_timestamped_batch([payload] * count) == {}
        return enqueued.call_count

    return run


class TestRunningRead:
    @pytest.fixture
    def contact(self, record, send):
        return lambda kind: send() == 1 if kind == "send" else record(kind)

    @pytest.mark.parametrize(
        ("kind", "expected"), [("send", False), ("updated", False), ("registered", True)]
    )
    def test_contact_during_an_owed_read(self, contact, read, kind, expected):
        endpoint(device_object_read_owed=True, transport_security="plaintext")
        during = []

        def get(*args, **kwargs):
            during.append(contact(kind))
            return DEFAULT

        read(504, side_effect=get)
        assert during == [expected]

    @pytest.mark.parametrize("kind", ["send", "updated"])
    def test_contact_after_a_deferral_reads(self, contact, read, kind):
        sleeping(transport_security="plaintext")
        read()
        assert contact(kind) is True
        read(504)
        assert contact(kind) is True

    @pytest.mark.parametrize("kind", ["send", "updated"])
    @pytest.mark.parametrize(("seconds", "expected"), [(5, False), (20, True)])
    def test_lost_read_blocks_only_for_the_timeout(self, contact, kind, seconds, expected):
        endpoint(
            device_object_read_owed=True,
            device_object_read_attempted_at=timezone.now() - timedelta(seconds=seconds),
            transport_security="plaintext",
        )
        assert contact(kind) is expected

    def test_contact_before_the_marker_is_cleared_is_seen_by_the_task(self, record, read):
        sleeping(device_object_read_owed=True, device_object_read_queued_at=timezone.now())
        results = []

        def update(endpoint_id, **fields):
            if not results:
                results.append(record("updated"))
            _update_device_read(endpoint_id, **fields)

        with patch("sensordata.tasks._update_device_read", update):
            result, get, _ = read()
        assert (results, result) == ([False], True)
        get.assert_called_once()

    def test_contact_after_the_load_enqueues_its_own_read(self, record, read):
        sleeping(device_object_read_owed=True, device_object_read_queued_at=timezone.now())
        results = []

        def reachability(endpoint):
            results.append(record("updated"))
            return Reachability.SLEEPING

        with patch("sensordata.services.reachability", reachability):
            read()[1].assert_not_called()
        assert results == [True]


class TestWakeUpByData:
    def test_unknown_resource_wakes_the_device_too(self, send, read):
        sleeping(device_object_read_owed=True, transport_security="plaintext")
        assert send(path="/9999/0/9") == 1
        result, get, _ = read()
        assert result is True
        get.assert_called_once()

    @pytest.mark.parametrize("source", [ingest.Source.DEVICE, ingest.Source.OBSERVE])
    def test_owed_read_is_enqueued_once(self, record, send, source):
        sleeping(device_object_read_owed=True, transport_security="plaintext")
        assert send(source, count=3) == 1
        assert send(source) == 0
        assert record("updated") is False

    @pytest.mark.parametrize(
        "fields",
        [{}, {"device_object_read_owed": True, "registered": False}],
    )
    def test_other_devices_are_not_read(self, send, fields):
        sleeping(transport_security="plaintext", **fields)
        assert send() == 0

    def test_answer_to_a_read_is_no_contact(self, send):
        sleeping(device_object_read_owed=True, transport_security="plaintext")
        assert send(ingest.Source.OPERATOR_READ) == 0
