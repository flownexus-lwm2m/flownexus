#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Consumer check of the Leshan to Django contract.

The golden files in ``contract/leshan`` are recorded from the real Leshan server
(``devtools/zephyr/e2e/test_contract.py``). These tests post the recorded
ingest requests to the ingest API, answer Django's command requests with
the recorded Leshan responses, and check the resulting database state.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command

from sensordata.fota import start_firmware_update
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Event,
    Firmware,
    FirmwareUpdate,
    Observation,
    Resource,
    ResourceType,
    Site,
)
from sensordata.tasks import read_firmware_object, reconcile_observations, send_operation

GOLDEN_DIR = Path(__file__).resolve().parents[4] / "contract/leshan"
ENDPOINT = "urn:imei:contract"
BASE_TIME = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
TIME_MS = int(BASE_TIME.timestamp() * 1000)


def _timestamp(offset_seconds: int) -> str:
    return (BASE_TIME + timedelta(seconds=offset_seconds)).isoformat().replace("+00:00", "Z")


def _substitute(value, *, step_offset: int = 0):
    """Replace golden-file placeholders with concrete values."""

    base_ts = _timestamp(0)
    if isinstance(value, dict):
        return {
            (base_ts if key == "<timestamp>" else key): _substitute(item, step_offset=step_offset)
            for key, item in value.items()
        }
    if isinstance(value, list):
        # Each item of a timestamped Send gets its own, increasing timestamp
        result = [_substitute(item, step_offset=step_offset) for item in value]
        for index, item in enumerate(value):
            if isinstance(item, dict) and list(item) == ["<timestamp>"]:
                result[index] = {_timestamp(step_offset + index): result[index][base_ts]}
        return result
    return {"<endpoint>": ENDPOINT, "<time>": str(TIME_MS), "<timestamp>": base_ts}.get(
        value, value
    )


def golden(kind, name):
    return json.loads((GOLDEN_DIR / kind / f"{name}.json").read_text())


class LeshanResponse:
    """A recorded Leshan response in place of ``requests.Response``."""

    def __init__(self, recorded):
        self.status_code = recorded["status"]
        self._body = _substitute(recorded["body"])
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


def command_response(name, index=0):
    return LeshanResponse(golden("command", name)["steps"][0]["responses"][index])


def replay(client, name, *, step=None):
    steps = golden("ingest", name)["steps"]
    selected = list(enumerate(steps)) if step is None else [(step, steps[step])]
    for step_idx, current in selected:
        for request in current["requests"]:
            response = client.generic(
                request["method"],
                request["path"],
                json.dumps(_substitute(request["body"], step_offset=step_idx)),
                content_type="application/json",
            )
            assert response.status_code == 201, (request["path"], response.content)


def values(object_id, resource_id):
    return [
        r.get_value()
        for r in Resource.objects.filter(
            endpoint__endpoint=ENDPOINT,
            resource_type__object_id=object_id,
            resource_type__resource_id=resource_id,
        ).order_by("timestamp_created")
    ]


@pytest.fixture(autouse=True)
def resource_types(db):
    call_command("sync_lwm2m_models")


@pytest.fixture(autouse=True)
def leshan_read():
    """Answer Django's read of /3 after a registration with the recorded response."""

    with patch("sensordata.tasks.requests.get") as get:
        get.return_value = command_response("read_device_object")
        yield get


def _ingest_names():
    return sorted(path.stem for path in (GOLDEN_DIR / "ingest").glob("*.json"))


@pytest.mark.django_db
@pytest.mark.parametrize("name", _ingest_names())
def test_every_golden_request_is_accepted(leshan_client, name):
    replay(leshan_client, name)


@pytest.mark.django_db
class TestRegistrationLifecycle:
    def test_registration_marks_endpoint_registered(self, leshan_client):
        replay(leshan_client, "registration_lifecycle", step=0)

        assert Endpoint.objects.get(endpoint=ENDPOINT).registered is True
        assert values(10240, 0) == [TIME_MS]

    def test_registration_reads_device_object(
        self, leshan_client, leshan_read, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            replay(leshan_client, "registration_lifecycle", step=0)

        assert leshan_read.call_args.args[0].endswith(f"/api/clients/{ENDPOINT}/3")
        assert values(3, 0) == ["Zephyr"]
        assert values(3, 3) == ["v1.0.0"]
        assert Event.objects.filter(endpoint__endpoint=ENDPOINT, event_type="3").count() == 1
        multi = Resource.objects.filter(
            endpoint__endpoint=ENDPOINT,
            resource_type__object_id=3,
            resource_type__resource_id__in=(6, 7, 8, 11),
        )
        assert sorted(
            multi.values_list("resource_type__resource_id", "resource_instance_id", "int_value")
        ) == [(6, 0, 5), (7, 0, 5000), (8, 0, 900), (11, 0, 0)]

    def test_update_and_deregistration(
        self, leshan_client, leshan_read, django_capture_on_commit_callbacks
    ):
        with django_capture_on_commit_callbacks(execute=True):
            replay(leshan_client, "registration_lifecycle", step=0)
            replay(leshan_client, "registration_lifecycle", step=1)
        assert values(10240, 2) == [TIME_MS]
        assert Endpoint.objects.get(endpoint=ENDPOINT).registered is True

        with django_capture_on_commit_callbacks(execute=True):
            replay(leshan_client, "registration_lifecycle", step=2)
        assert values(10240, 1) == [TIME_MS]
        assert Endpoint.objects.get(endpoint=ENDPOINT).registered is False
        assert leshan_read.call_count == 1

    def test_late_event_does_not_change_the_state(self, leshan_client):
        replay(leshan_client, "registration_lifecycle", step=0)
        late = {
            "ep": ENDPOINT,
            "event": "unregistered",
            "time": "2025-12-31T23:59:59Z",
            "transport_security": "plaintext",
        }
        url = "/flownexus/ingest/registration"
        response = leshan_client.post(url, late, content_type="application/json")

        assert response.status_code == 201
        assert Endpoint.objects.get(endpoint=ENDPOINT).registered is True
        assert len(values(10240, 1)) == 1


@pytest.mark.django_db
class TestSend:
    def test_single_resource(self, leshan_client):
        replay(leshan_client, "send_single_resource")

        assert values(3303, 5700) == [21.5]
        assert not Event.objects.filter(endpoint__endpoint=ENDPOINT).exists()
        assert Endpoint.objects.get(endpoint=ENDPOINT).last_seen_at is not None

    def test_multiple_resources_form_one_event(self, leshan_client):
        replay(leshan_client, "send_multiple_resources")

        assert values(3303, 5700) == [17.25]
        assert values(3304, 5700) == [45.5]
        event = Event.objects.get(endpoint__endpoint=ENDPOINT)
        assert event.resources.count() == 2

    def test_object_instance_stores_known_resources(self, leshan_client):
        replay(leshan_client, "send_object_instance")

        assert values(3303, 5700) == [20.0]

    def test_cached_timeseries_keeps_device_timestamps(self, leshan_client):
        replay(leshan_client, "send_cached_timeseries")

        rows = Resource.objects.filter(endpoint__endpoint=ENDPOINT).order_by("timestamp_created")
        assert [r.get_value() for r in rows] == [10.5, 11.5, 12.5]
        assert [r.timestamp_created for r in rows] == [
            BASE_TIME + timedelta(seconds=i) for i in range(3)
        ]

    def test_fota_state_and_result_transitions_active_update(self, leshan_client):
        endpoint = Endpoint.objects.create(site=Site.default(), endpoint=ENDPOINT, registered=True)
        firmware = Firmware.objects.create(
            version="2.0.0",
            binary=SimpleUploadedFile("app.bin", b"FW:2.0.0"),
        )
        update = start_firmware_update(endpoint, firmware)

        replay(leshan_client, "send_fota_state_and_result", step=0)
        update.refresh_from_db()
        assert update.status == FirmwareUpdate.Status.DOWNLOADING
        assert update.state == 1
        assert update.result == 0

        replay(leshan_client, "send_fota_state_and_result", step=1)
        update.refresh_from_db()
        assert update.status == FirmwareUpdate.Status.FAILED
        assert update.state == 0
        assert update.result == 5


@pytest.mark.django_db
class TestNotification:
    def test_notified_resource_is_stored(self, leshan_client):
        endpoint = Endpoint.objects.create(site=Site.default(), endpoint=ENDPOINT, registered=True)
        row = Observation.objects.create(endpoint=endpoint, path="/3303/0/5700")
        replay(leshan_client, "notify_resource")

        assert values(3303, 5700) == [22.5]
        row.refresh_from_db()
        assert row.last_notification_at is not None

    def test_notified_object_5_advances_the_update(self, leshan_client):
        endpoint = Endpoint.objects.create(site=Site.default(), endpoint=ENDPOINT, registered=True)
        firmware = Firmware.objects.create(
            version="2.0.0", binary=SimpleUploadedFile("app.bin", b"FW:2.0.0")
        )
        update = start_firmware_update(endpoint, firmware)
        EndpointOperation.objects.update(status=EndpointOperation.Status.CONFIRMED)
        replay(leshan_client, "notify_object_instance")

        update.refresh_from_db()
        assert update.status == FirmwareUpdate.Status.DOWNLOADING


# Expected operation status for each response of each command golden file.
# read_device_object answers the read of /3 (TestRegistrationLifecycle);
# read_firmware_object answers the read of /5 (TestCommandResults).
# OBSERVE_RESULTS are answers to the requests of reconcile_observations (TestObserve).
COMMAND_RESULTS = {
    "write_resource": ["CONFIRMED"],
    "write_package_uri": ["CONFIRMED"],
    "execute_resource": ["CONFIRMED"],
    "execute_fota_update": ["CONFIRMED"],
    "write_rejected": ["FAILED"],
    "invalid_request": ["FAILED", "FAILED"],
    "device_timeout": ["QUEUED"],
    "execute_timeout_504": ["QUEUED"],
    "unknown_endpoint": ["QUEUED"],
    "transport_mismatch": ["QUEUED"],
}


OBSERVE_RESULTS = {
    "observe_resource": ("/3303/0/5700", "ACTIVE"),
    "observe_object_instance": ("/5/0", "ACTIVE"),
    "observe_rejected": ("/3303/0/5700", "FAILED"),
}


def test_every_command_golden_file_is_covered():
    recorded = {path.stem for path in (GOLDEN_DIR / "command").glob("*.json")}
    assert recorded == {
        *COMMAND_RESULTS,
        *OBSERVE_RESULTS,
        "cancel_observation",
        "read_device_object",
        "read_firmware_object",
        "read_object_instance",
        "read_resource",
        "write_attributes",
    }
    for name, statuses in COMMAND_RESULTS.items():
        assert len(golden("command", name)["steps"][0]["responses"]) == len(statuses), name


@pytest.mark.django_db
class TestCommandResults:
    def operation(self, object_id, resource_id, value=None):
        endpoint, _ = Endpoint.objects.get_or_create(
            endpoint=ENDPOINT, defaults={"site": Site.default}
        )
        resource_type = ResourceType.objects.get(object_id=object_id, resource_id=resource_id)
        field = resource_type.get_value_field()
        return EndpointOperation.objects.create(
            endpoint=endpoint,
            resource_type=resource_type,
            operation_type="send",
            **({field: value} if field else {}),
        )

    def send(self, operation, name, index=0):
        with patch("sensordata.tasks.requests") as requests:
            requests.put.return_value = command_response(name, index)
            requests.post.return_value = command_response(name, index)
            send_operation(operation.id)
        operation.refresh_from_db()
        return requests

    @pytest.mark.parametrize(
        "name,index,status",
        [
            (name, index, status)
            for name, statuses in COMMAND_RESULTS.items()
            for index, status in enumerate(statuses)
        ],
    )
    def test_leshan_response_sets_operation_status(self, name, index, status):
        operation = self.operation(3, 14, "+02:00")
        self.send(operation, name, index)

        assert operation.status == status
        deferred = name in ("unknown_endpoint", "transport_mismatch")
        expected_attempts = 0 if deferred else 1
        assert operation.transmit_counter == expected_attempts
        if deferred:
            assert operation.duration_ms is None
            assert operation.failure_reason == ""
            assert operation.coap_code == ""
        else:
            assert operation.duration_ms is not None
        if status == "CONFIRMED":
            assert operation.failure_reason == ""
            assert operation.coap_code == "2.04"
        elif name == "write_rejected":
            assert operation.coap_code == "4.05"
            assert "4.05" in operation.failure_reason
        elif status == "FAILED":
            assert operation.failure_reason != ""

    @pytest.mark.parametrize(
        ("name", "resource_id", "count"),
        [("read_resource", 5700, 1), ("read_object_instance", None, 6)],
    )
    def test_read_stores_the_content(self, name, resource_id, count):
        endpoint = Endpoint.objects.create(site=Site.default(), endpoint=ENDPOINT, registered=True)
        operation = EndpointOperation.objects.create(
            endpoint=endpoint,
            operation_type=EndpointOperation.READ,
            resource_type=ResourceType.objects.filter(
                object_id=3303, resource_id=resource_id
            ).first(),
            object_id=None if resource_id else 3303,
        )
        with patch("sensordata.tasks.requests.get", return_value=command_response(name)):
            send_operation(operation.id)

        operation.refresh_from_db()
        assert (operation.status, operation.coap_code) == ("CONFIRMED", "2.05")
        assert values(3303, 5700) == [20.0]
        assert Resource.objects.count() == count
        assert Resource.objects.first().timestamp_created == BASE_TIME

    def test_execute_timeout_is_marked_ambiguous(self):
        operation = self.operation(5, 2)
        self.send(operation, "execute_timeout_504")

        assert operation.status == EndpointOperation.Status.AMBIGUOUS
        assert operation.transmit_counter == 1

    def test_read_firmware_object_reconciles_ambiguous_uri_write(self):
        endpoint = Endpoint.objects.create(site=Site.default(), endpoint=ENDPOINT, registered=True)
        firmware = Firmware.objects.create(
            version="2.0.1",
            binary=SimpleUploadedFile("app.bin", b"FW:2.0.1"),
        )
        update = start_firmware_update(endpoint, firmware)
        op = update.send_uri_operation
        op.status = EndpointOperation.Status.AMBIGUOUS
        op.save(update_fields=["status"])

        with patch("sensordata.tasks.requests.get") as get:
            get.return_value = command_response("read_firmware_object")
            read_firmware_object(ENDPOINT)

        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.QUEUED

    def test_execute_is_sent_as_post(self):
        operation = self.operation(3, 4)
        requests = self.send(operation, "execute_resource")

        requests.post.assert_called_once()
        requests.put.assert_not_called()

    def test_instance_id_is_part_of_the_path(self):
        operation = self.operation(3, 14, "+02:00")
        operation.instance_id = 2
        operation.save()
        requests = self.send(operation, "write_resource")

        assert requests.put.call_args.args[0].endswith(f"/clients/{ENDPOINT}/3/2/14")


@pytest.mark.django_db
class TestObserve:
    def reconcile(self, path, *names_and_indexes):
        endpoint = Endpoint.objects.create(site=Site.default(), endpoint=ENDPOINT, registered=True)
        row = Observation.objects.create(endpoint=endpoint, path=path)
        with patch("sensordata.tasks.requests.request") as request:
            request.side_effect = [command_response(*item) for item in names_and_indexes]
            reconcile_observations(ENDPOINT)
        row.refresh_from_db()
        return row, [(call.args[0], call.args[1].rpartition("/")[2]) for call in request.mock_calls]

    @pytest.mark.parametrize("name", OBSERVE_RESULTS)
    def test_observe_answer_sets_the_status(self, name):
        path, status = OBSERVE_RESULTS[name]
        row, calls = self.reconcile(
            path, ("cancel_observation", 3), ("write_attributes", 0), (name, 0)
        )
        assert calls == [("GET", "observations"), ("PUT", "attributes"), ("POST", "observe")]
        assert row.status == status
        assert bool(row.failure_reason) == (status == "FAILED")

    def test_undesired_observation_is_cancelled(self):
        row, calls = self.reconcile(
            "/3304/0/5700",
            ("cancel_observation", 1),
            ("write_attributes", 0),
            ("observe_resource", 0),
            ("cancel_observation", 2),
        )
        assert row.status == "ACTIVE"
        assert calls[-1] == ("DELETE", "observe")
