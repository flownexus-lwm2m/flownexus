#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""LwM2M Observe: the reconcile task, notifications, and FOTA over an observed Object 5."""

from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
import requests
from django.core.management import call_command
from django.utils import timezone

from sensordata.factories import EndpointFactory, FirmwareFactory
from sensordata.fota import start_firmware_update
from sensordata.ingest import Source, ingest_timestamped, record_registration_event
from sensordata.models import Endpoint, EndpointOperation, FirmwareUpdate, Observation, Resource
from sensordata.tasks import process_pending_operations, reconcile_observations

pytestmark = pytest.mark.django_db

ENDPOINT = "urn:imei:observe"
TEMPERATURE = "/3303/0/5700"
FIRMWARE = "/5/0"
UPDATE_URI = "/5/0/1"
UPDATE_EXECUTE = "/5/0/2"
Status = FirmwareUpdate.Status


class Answer:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self.body = body
        self.text = str(body)

    def json(self):
        return self.body


def resource(resource_id, value, type_="INTEGER"):
    return {"kind": "singleResource", "id": resource_id, "type": type_, "value": str(value)}


def object5(state, result):
    return {"kind": "instance", "id": 0, "resources": [resource(3, state), resource(5, result)]}


class FakeLeshan:
    """Command API of Leshan with one device behind it."""

    def __init__(self):
        self.observed = set()
        self.calls = []
        self.params = []
        self.attributes = {}
        self.overrides = {}
        self.values = {
            TEMPERATURE: resource(5700, 20.0, "FLOAT"),
            "/3303/0": {
                "kind": "instance",
                "id": 0,
                "resources": [resource(5700, 20.0, "FLOAT")],
            },
            FIRMWARE: object5(0, 0),
            "/3/0/3": resource(3, "1.0.0", "STRING"),
        }

    def reject(self, method, path, status=502, code="4.05"):
        self.overrides[method, path] = Answer(status, {"code": code} if status == 502 else {})

    def request(self, method, url, params=None, json=None, **_):
        path = url.partition(f"/clients/{ENDPOINT}")[2]
        self.calls.append((method, path))
        self.params.append(params)
        override = self.overrides.get((method, path))
        if callable(override):
            override()
        elif override is not None:
            return override
        base, _, action = path.rpartition("/")
        if action == "observations":
            return Answer(200, {"observations": sorted(self.observed)})
        if action == "attributes":
            self.attributes[base] = json
        elif action == "observe" and method == "DELETE":
            self.observed.discard(base)
        elif action == "observe":
            self.observed.add(base)
            return Answer(200, {"code": "2.05", "content": self.values[base]})
        elif method == "GET":
            return self.read(path)
        return Answer(200, {"code": "2.04"})

    def read(self, path):
        instance = {
            "/5": self.values[FIRMWARE],
            "/3": {"kind": "instance", "id": 0, "resources": [self.values["/3/0/3"]]},
        }[path]
        return Answer(
            200, {"content": {"kind": "obj", "id": int(path[1:]), "instances": [instance]}}
        )

    def sent(self, path):
        return self.calls.count(("PUT", path)) + self.calls.count(("POST", path))

    def take_calls(self):
        calls, self.calls = self.calls, []
        return calls


@pytest.fixture(autouse=True)
def lwm2m_models(db):
    call_command("sync_lwm2m_models")


@pytest.fixture
def leshan():
    fake = FakeLeshan()
    with patch("sensordata.tasks.requests") as mocked:
        mocked.Timeout = requests.Timeout
        mocked.request.side_effect = fake.request
        mocked.get.side_effect = partial(fake.request, "GET")
        mocked.put.side_effect = partial(fake.request, "PUT")
        mocked.post.side_effect = partial(fake.request, "POST")
        yield fake


@pytest.fixture
def endpoint():
    return EndpointFactory(endpoint=ENDPOINT, last_registration_event_at=timezone.now())


@pytest.fixture
def commit(django_capture_on_commit_callbacks):
    return lambda: django_capture_on_commit_callbacks(execute=True)


@pytest.fixture
def register(commit):
    def run(event="registered", **kwargs):
        with commit():
            record_registration_event(
                ENDPOINT, event, timezone.now() + timedelta(seconds=1), **kwargs
            )

    return run


@pytest.fixture
def notify(commit):
    def run(*nodes, source=Source.OBSERVE):
        payload = [{"null": {"nodes": dict(nodes)}}]
        with commit():
            ingest_timestamped(ENDPOINT, payload, source=source)

    return run


def firmware_report(state, result):
    return ("/5/0/3", resource(3, state)), ("/5/0/5", resource(5, result))


def observe(endpoint, path=TEMPERATURE, **fields):
    return Observation.objects.create(endpoint=endpoint, path=path, **fields)


def temperatures():
    values = Resource.objects.filter(resource_type__object_id=3303, resource_type__resource_id=5700)
    return list(values.order_by("timestamp_created").values_list("float_value", flat=True))


class TestReconcile:
    def test_pending_row_becomes_active_and_stores_the_initial_value(self, endpoint, leshan):
        row = observe(endpoint)
        reconcile_observations(ENDPOINT)

        assert leshan.calls == [
            ("GET", "/observations"),
            ("PUT", f"{TEMPERATURE}/attributes"),
            ("POST", f"{TEMPERATURE}/observe"),
        ]
        row.refresh_from_db()
        assert row.status == Observation.Status.ACTIVE
        assert row.last_notification_at is not None
        assert temperatures() == [20.0]

    def test_active_row_is_left_alone(self, endpoint, leshan):
        observe(endpoint, status=Observation.Status.ACTIVE)
        leshan.observed = {TEMPERATURE}
        reconcile_observations(ENDPOINT)
        assert leshan.calls == [("GET", "/observations")]

    def test_active_row_missing_in_leshan_is_observed_again(self, endpoint, leshan):
        observe(endpoint, status=Observation.Status.ACTIVE)
        reconcile_observations(ENDPOINT)
        assert leshan.observed == {TEMPERATURE}

    def test_failed_row_is_not_retried_before_the_next_registration(
        self, endpoint, leshan, register
    ):
        row = observe(endpoint, status=Observation.Status.FAILED, failure_reason="x")
        reconcile_observations(ENDPOINT)
        assert leshan.observed == set()

        register()
        row.refresh_from_db()
        assert (row.status, row.failure_reason) == (Observation.Status.ACTIVE, "")

    def test_undesired_observation_is_cancelled(self, endpoint, leshan):
        observe(endpoint, status=Observation.Status.ACTIVE)
        leshan.observed = {TEMPERATURE, "/3303/0", FIRMWARE}
        reconcile_observations(ENDPOINT)
        assert leshan.observed == {TEMPERATURE}

    def test_row_deleted_during_the_observe_is_cancelled(self, endpoint, leshan):
        row = observe(endpoint)
        leshan.overrides["POST", f"{TEMPERATURE}/observe"] = lambda: Observation.objects.filter(
            pk=row.pk
        ).delete()
        reconcile_observations(ENDPOINT)
        assert leshan.observed == set()

    def test_dtls_endpoint_requires_the_transport(self, endpoint, leshan):
        Endpoint.objects.update(transport_security=Endpoint.TransportSecurity.DTLS_X509)
        observe(endpoint)
        reconcile_observations(ENDPOINT)
        assert {params.get("transport") for params in leshan.params} == {"dtls_x509"}

    @pytest.mark.parametrize("status", [404, 409, 503, 504])
    @pytest.mark.parametrize("request_", ["attributes", "observe"])
    def test_unreachable_device_keeps_the_row_pending(self, endpoint, leshan, status, request_):
        row = observe(endpoint)
        observe(endpoint, "/3303/0")
        method = "PUT" if request_ == "attributes" else "POST"
        leshan.reject(method, f"{TEMPERATURE}/{request_}", status)
        reconcile_observations(ENDPOINT)

        row.refresh_from_db()
        assert row.status == Observation.Status.PENDING
        assert leshan.calls[-1] == (method, f"{TEMPERATURE}/{request_}")

    def test_unreachable_leshan_keeps_the_row_pending(self, endpoint, leshan):
        row = observe(endpoint)

        def unreachable():
            raise requests.ConnectionError

        leshan.overrides["GET", "/observations"] = unreachable
        reconcile_observations(ENDPOINT)
        row.refresh_from_db()
        assert row.status == Observation.Status.PENDING
        assert leshan.calls == [("GET", "/observations")]

    def test_rejected_observe_fails_only_its_row(self, endpoint, leshan):
        rejected = observe(endpoint)
        accepted = observe(endpoint, "/3303/0")
        leshan.reject("POST", f"{TEMPERATURE}/observe", code="4.04")
        reconcile_observations(ENDPOINT)

        rejected.refresh_from_db()
        accepted.refresh_from_db()
        assert rejected.status == Observation.Status.FAILED
        assert "4.04" in rejected.failure_reason
        assert accepted.status == Observation.Status.ACTIVE


class TestAttributes:
    def test_attributes_are_written_before_the_observe(self, endpoint, leshan):
        observe(endpoint, pmin=10, pmax=60, gt=30.0)
        observe(endpoint, "/3303/0", pmin=5)
        reconcile_observations(ENDPOINT)
        assert leshan.attributes == {
            TEMPERATURE: {"pmin": 10, "pmax": 60, "gt": 30.0, "lt": None, "st": None},
            "/3303/0": {"pmin": 5, "pmax": None},
        }

    def test_rejected_attributes_fail_the_row(self, endpoint, leshan):
        row = observe(endpoint, pmin=10)
        leshan.reject("PUT", f"{TEMPERATURE}/attributes")
        reconcile_observations(ENDPOINT)
        row.refresh_from_db()
        assert row.status == Observation.Status.FAILED
        assert leshan.observed == set()

    def test_device_without_attributes_can_be_observed(self, endpoint, leshan):
        row = observe(endpoint)
        leshan.reject("PUT", f"{TEMPERATURE}/attributes")
        reconcile_observations(ENDPOINT)
        row.refresh_from_db()
        assert row.status == Observation.Status.ACTIVE


class TestReconnect:
    def test_leshan_restart_or_reboot_observes_again(self, endpoint, leshan, register):
        observe(endpoint, status=Observation.Status.ACTIVE)
        register("unregistered")
        assert Observation.objects.get().status == Observation.Status.PENDING
        register()
        assert leshan.observed == {TEMPERATURE}
        assert Observation.objects.get().status == Observation.Status.ACTIVE

    def test_sleeping_device_is_observed_when_it_wakes_up(self, endpoint, leshan, notify):
        Endpoint.objects.update(binding_mode="UQ")
        observe(endpoint)
        leshan.reject("PUT", f"{TEMPERATURE}/attributes", 503)
        reconcile_observations(ENDPOINT)
        assert leshan.observed == set()

        leshan.overrides.clear()
        notify(("/3303/0/5700", resource(5700, 21.0, "FLOAT")), source=Source.DEVICE)
        assert leshan.observed == {TEMPERATURE}

    def test_notification_of_a_sleeping_device_dispatches_operations(self, endpoint, notify):
        Endpoint.objects.update(binding_mode="UQ")
        observe(endpoint, "/3303/0")
        with patch("sensordata.ingest.process_pending_operations.delay") as delay:
            notify((TEMPERATURE, resource(5700, 21.0, "FLOAT")), source=Source.OBSERVE_READ)
            delay.assert_not_called()
            notify((TEMPERATURE, resource(5700, 21.0, "FLOAT")))
            delay.assert_called_once_with(ENDPOINT)

    def test_registration_update_repairs_a_lost_observation(self, endpoint, leshan, register):
        observe(endpoint, status=Observation.Status.ACTIVE)
        register("updated")
        assert leshan.observed == {TEMPERATURE}


class TestNotification:
    @pytest.mark.parametrize("path", [TEMPERATURE, "/3303/0"])
    def test_notification_is_stored_and_sets_the_time(self, endpoint, notify, path):
        row = observe(endpoint, path, status=Observation.Status.ACTIVE)
        other = observe(endpoint, "/3304/0", status=Observation.Status.ACTIVE)
        notify((TEMPERATURE, resource(5700, 22.5, "FLOAT")))
        row.refresh_from_db()
        other.refresh_from_db()
        assert row.last_notification_at is not None
        assert other.last_notification_at is None
        assert temperatures() == [22.5]

    def test_send_does_not_count_as_notification(self, endpoint, notify):
        row = observe(endpoint, status=Observation.Status.ACTIVE)
        notify((TEMPERATURE, resource(5700, 22.5, "FLOAT")), source=Source.DEVICE)
        row.refresh_from_db()
        assert row.last_notification_at is None

    def test_plaintext_notification_of_a_dtls_endpoint_is_rejected(self, endpoint, leshan_client):
        Endpoint.objects.update(transport_security=Endpoint.TransportSecurity.DTLS_X509)
        response = leshan_client.post(
            "/flownexus/ingest/resource/timestamped",
            {
                "ep": ENDPOINT,
                "source": "observe",
                "transport_security": "plaintext",
                "val": [{"null": {"nodes": {TEMPERATURE: resource(5700, 1.0, "FLOAT")}}}],
            },
            content_type="application/json",
        )
        assert response.status_code == 403
        assert temperatures() == []


class TestFota:
    @pytest.fixture
    def start(self, endpoint, commit):
        def run(version="2.0.0"):
            with commit():
                return start_firmware_update(endpoint, FirmwareFactory(version=version))

        return run

    def status(self):
        return FirmwareUpdate.objects.get().status

    def test_observe_comes_before_the_package_uri(self, leshan, start):
        start()
        assert leshan.calls.index(("POST", "/5/0/observe")) < leshan.calls.index(
            ("PUT", UPDATE_URI)
        )
        assert leshan.sent(UPDATE_URI) == 1
        assert self.status() == Status.URI_SENT
        assert not Observation.objects.exists()

    def test_observe_alone_completes_the_update(self, leshan, start, notify, register):
        start()
        notify(*firmware_report(1, 0))
        assert self.status() == Status.DOWNLOADING
        notify(*firmware_report(2, 0))
        assert leshan.sent(UPDATE_EXECUTE) == 1
        assert self.status() == Status.UPDATING

        leshan.values["/3/0/3"] = resource(3, "2.0.0", "STRING")
        leshan.values[FIRMWARE] = object5(0, 1)
        leshan.observed.clear()
        register()
        assert self.status() == Status.SUCCEEDED
        assert leshan.observed == set()

    def test_send_and_observe_execute_once(self, leshan, start, notify):
        start()
        for source in (Source.DEVICE, Source.OBSERVE, Source.DEVICE):
            notify(*firmware_report(2, 0), source=source)
        assert leshan.sent(UPDATE_EXECUTE) == 1
        assert EndpointOperation.objects.filter(resource_type__resource_id=2).count() == 1

    def test_failed_download_keeps_the_result_code(self, leshan, start, notify):
        start()
        notify(*firmware_report(1, 0))
        notify(*firmware_report(0, 5))
        update = FirmwareUpdate.objects.get()
        assert (update.status, update.result) == (Status.FAILED, 5)
        assert "5" in update.failure_reason
        assert leshan.observed == set()

    @pytest.mark.parametrize(("state", "result"), [(0, 5), (0, 1), (2, 0)])
    def test_leftovers_before_the_package_uri_are_ignored(
        self, leshan, start, notify, state, result
    ):
        leshan.values[FIRMWARE] = object5(state, result)
        leshan.reject("PUT", UPDATE_URI, 503)
        start()
        notify(*firmware_report(state, result))
        assert self.status() == Status.PENDING
        assert leshan.sent(UPDATE_EXECUTE) == 0

        leshan.overrides.clear()
        process_pending_operations(ENDPOINT)
        assert self.status() == Status.URI_SENT

    @pytest.mark.parametrize(("state", "result"), [(0, 5), (0, 1), (2, 0)])
    def test_leftovers_notified_after_the_package_uri_are_ignored(
        self, leshan, start, notify, state, result
    ):
        leshan.values[FIRMWARE] = object5(state, result)
        leshan.overrides["PUT", UPDATE_URI] = lambda: notify(*firmware_report(state, result))
        start()
        notify(*firmware_report(state, result))
        assert self.status() == Status.URI_SENT
        assert leshan.sent(UPDATE_EXECUTE) == 0

        notify(*firmware_report(1, 0))
        notify(*firmware_report(2, 0))
        assert leshan.sent(UPDATE_EXECUTE) == 1
        assert self.status() == Status.UPDATING

    def test_new_error_after_a_leftover_error_fails_the_update(self, leshan, start, notify):
        leshan.values[FIRMWARE] = object5(0, 5)
        start()
        notify(*firmware_report(0, 9))
        update = FirmwareUpdate.objects.get()
        assert (update.status, update.result) == (Status.FAILED, 9)

    @pytest.mark.parametrize("result", [4, 5])
    def test_same_error_in_two_updates_fails_both(self, leshan, start, notify, result):
        for version in ("2.0.0", "2.1.0"):
            start(version)
            notify(*firmware_report(0, 0))
            assert self.latest().status == Status.URI_SENT
            notify(*firmware_report(0, result))
            assert (self.latest().status, self.latest().result) == (Status.FAILED, result)
            leshan.values[FIRMWARE] = object5(0, result)

    def latest(self):
        return FirmwareUpdate.objects.order_by("-pk").first()

    @pytest.mark.parametrize("answer", [404, 503])
    @pytest.mark.parametrize(
        "request_", [("GET", "/observations"), ("POST", "/5/0/observe")], ids=["list", "observe"]
    )
    def test_unreachable_device_does_not_get_the_package_uri(
        self, leshan, start, notify, answer, request_
    ):
        leshan.reject(*request_, answer)
        start()
        assert leshan.sent(UPDATE_URI) == 0
        operation = FirmwareUpdate.objects.get().send_uri_operation
        assert operation.status == EndpointOperation.Status.QUEUED
        assert operation.last_attempt is None

        leshan.overrides.clear()
        process_pending_operations(ENDPOINT)
        assert leshan.sent(UPDATE_URI) == 1
        assert self.status() == Status.URI_SENT

    @pytest.mark.parametrize("answer", [400, 409, 502, 504])
    def test_failed_observe_does_not_block_the_update(self, leshan, start, notify, answer):
        leshan.reject("POST", "/5/0/observe", answer)
        start()
        assert self.status() == Status.URI_SENT
        notify(*firmware_report(1, 0), source=Source.DEVICE)
        notify(*firmware_report(2, 0), source=Source.DEVICE)
        assert self.status() == Status.UPDATING

    def test_older_leshan_does_not_block_the_update(self, leshan, start):
        leshan.reject("GET", "/observations", 400)
        start()
        assert self.status() == Status.URI_SENT
        assert ("POST", "/5/0/observe") not in leshan.calls

    def test_sleeping_device_is_observed_on_wake_up(self, leshan, start, notify):
        Endpoint.objects.update(binding_mode="UQ")
        for method, path in (("POST", "/5/0/observe"), ("PUT", UPDATE_URI)):
            leshan.reject(method, path, 503)
        start()
        assert self.status() == Status.PENDING
        assert leshan.observed == set()

        leshan.overrides.clear()
        leshan.take_calls()
        notify((TEMPERATURE, resource(5700, 21.0, "FLOAT")), source=Source.DEVICE)
        calls = leshan.take_calls()
        assert calls.index(("POST", "/5/0/observe")) < calls.index(("PUT", UPDATE_URI))
        assert self.status() == Status.URI_SENT

    def test_sleeping_device_is_cancelled_in_leshan_after_the_update(self, leshan, start, notify):
        start()
        leshan.take_calls()
        notify(*firmware_report(0, 5))
        assert ("DELETE", "/5/0/observe") in leshan.calls

    def test_delete_observation_404_does_not_log_deferred(self, endpoint, leshan, caplog):
        leshan.observed = {FIRMWARE}
        leshan.reject("DELETE", f"{FIRMWARE}/observe", 404)
        with caplog.at_level("INFO", logger="sensordata.tasks"):
            reconcile_observations(ENDPOINT)
        assert not any(
            getattr(record, "event", None) == "observation.deferred" for record in caplog.records
        )

    def test_initial_observe_received_at_does_not_overwrite_newer_notification(
        self, endpoint, leshan, commit
    ):
        from sensordata.models import LatestResource

        t_initial = timezone.now() - timedelta(seconds=2)
        t_notify = t_initial + timedelta(seconds=1)
        observe(endpoint, TEMPERATURE)

        # Simulate a newer notification arriving in DB before the initial Observe answer is stored.
        with commit():
            ingest_timestamped(
                ENDPOINT,
                [
                    {
                        t_notify.isoformat().replace("+00:00", "Z"): {
                            "nodes": {TEMPERATURE: resource(5700, 25.5, "FLOAT")}
                        }
                    }
                ],
                source=Source.OBSERVE,
            )

        leshan.overrides["POST", f"{TEMPERATURE}/observe"] = Answer(
            200,
            {
                "code": "2.05",
                "content": resource(5700, 20.0, "FLOAT"),
                "received_at": t_initial.isoformat().replace("+00:00", "Z"),
            },
        )
        reconcile_observations(ENDPOINT)

        latest = LatestResource.objects.get(
            endpoint=endpoint, resource_type__object_id=3303, resource_type__resource_id=5700
        )
        assert latest.float_value == 25.5
        assert latest.timestamp_created == t_notify

    def test_leshan_restart_during_the_download(self, leshan, start, notify, register):
        start()
        notify(*firmware_report(1, 0))
        leshan.observed.clear()
        leshan.values[FIRMWARE] = object5(2, 0)
        register()
        assert FIRMWARE in leshan.observed
        assert leshan.sent(UPDATE_URI) == 1
        assert leshan.sent(UPDATE_EXECUTE) == 1
        assert self.status() == Status.UPDATING

    def test_user_observation_of_object_5_survives_the_update(
        self, endpoint, leshan, start, notify
    ):
        observe(endpoint, FIRMWARE)
        start()
        assert leshan.calls.count(("POST", "/5/0/observe")) == 1
        notify(*firmware_report(0, 5))
        assert self.status() == Status.FAILED
        assert leshan.observed == {FIRMWARE}
