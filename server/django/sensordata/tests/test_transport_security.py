#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Transport security of endpoints: recording and the plaintext downgrade block."""

from unittest import mock

import pytest
from django.core.management import call_command
from django.urls import reverse

from sensordata import tasks
from sensordata.factories import EndpointFactory
from sensordata.models import Endpoint, EndpointOperation, Resource, ResourceType

pytestmark = pytest.mark.django_db

DTLS = Endpoint.TransportSecurity.DTLS_X509
PLAIN = Endpoint.TransportSecurity.PLAINTEXT


@pytest.fixture(autouse=True)
def models_and_tasks():
    call_command("sync_lwm2m_models")
    with (
        mock.patch("sensordata.tasks.read_device_object.delay"),
        mock.patch("sensordata.tasks.read_firmware_object.delay"),
        mock.patch("sensordata.tasks.process_pending_operations.delay"),
    ):
        yield


def register(client, ep, transport, event="registered", time="2026-01-01T00:00:00Z"):
    body = {"ep": ep, "event": event, "time": time}
    if transport is not None:
        body["transport_security"] = transport
    return client.post(reverse("post-registration-event"), body, content_type="application/json")


def send(client, ep, transport):
    body = {
        "ep": ep,
        "transport_security": transport,
        "val": [
            {
                "2026-01-01T00:00:01Z": {
                    "nodes": {
                        "/3303/0/5700": {
                            "kind": "singleResource",
                            "id": 5700,
                            "type": "FLOAT",
                            "value": "21.5",
                        }
                    }
                }
            }
        ],
    }
    return client.post(reverse("post-timestamped-resource"), body, content_type="application/json")


class TestRecording:
    def test_registration_records_transport(self, leshan_client):
        assert register(leshan_client, "ep-1", DTLS).status_code == 201
        assert Endpoint.objects.get(endpoint="ep-1").transport_security == DTLS

    def test_plaintext_endpoint_upgrades_to_dtls(self, leshan_client):
        EndpointFactory(endpoint="ep-1", transport_security=PLAIN)
        assert register(leshan_client, "ep-1", DTLS).status_code == 201
        assert Endpoint.objects.get(endpoint="ep-1").transport_security == DTLS

    def test_send_records_transport_for_a_new_endpoint(self, leshan_client):
        assert send(leshan_client, "ep-new", PLAIN).status_code == 201
        assert Endpoint.objects.get(endpoint="ep-new").transport_security == PLAIN

    @pytest.mark.parametrize("event", ["registered", "updated", "unregistered"])
    def test_registration_without_transport_is_rejected(self, leshan_client, event):
        response = register(leshan_client, "ep-1", None, event=event)
        assert response.status_code == 400
        assert "transport_security" in response.json()

    def test_send_without_transport_is_rejected(self, leshan_client):
        body = {"ep": "ep-1", "val": []}
        response = leshan_client.post(
            reverse("post-timestamped-resource"), body, content_type="application/json"
        )
        assert response.status_code == 400

    def test_unknown_transport_is_rejected(self, leshan_client):
        assert register(leshan_client, "ep-1", "psk").status_code == 400


class TestDowngradeBlock:
    @pytest.fixture
    def dtls_endpoint(self):
        return EndpointFactory(endpoint="ep-1", transport_security=DTLS, registered=True)

    @pytest.mark.parametrize("event", ["registered", "updated", "unregistered"])
    def test_plaintext_registration_is_forbidden_and_audited(
        self, leshan_client, dtls_endpoint, event
    ):
        with mock.patch("core.audit.log_audit") as log_audit:
            response = register(leshan_client, "ep-1", PLAIN, event=event)
        assert response.status_code == 403
        assert response.json()["code"] == "transport_downgrade"
        log_audit.assert_called_once()
        assert log_audit.call_args.args[0] == "security.transport_downgrade_blocked"
        assert log_audit.call_args.kwargs["device_id"] == "ep-1"
        assert log_audit.call_args.kwargs["endpoint_view"] == "registration"
        dtls_endpoint.refresh_from_db()
        assert dtls_endpoint.transport_security == DTLS
        assert dtls_endpoint.registered is True
        assert not Resource.objects.filter(endpoint=dtls_endpoint).exists()

    def test_plaintext_send_is_forbidden_and_not_stored(self, leshan_client, dtls_endpoint):
        with mock.patch("core.audit.log_audit") as log_audit:
            response = send(leshan_client, "ep-1", PLAIN)
        assert response.status_code == 403
        assert log_audit.call_args.kwargs["endpoint_view"] == "timestamped_resource"
        assert not Resource.objects.filter(endpoint=dtls_endpoint).exists()

    def test_dtls_traffic_is_accepted(self, leshan_client, dtls_endpoint):
        assert register(leshan_client, "ep-1", DTLS).status_code == 201
        assert send(leshan_client, "ep-1", DTLS).status_code == 201

    def test_unregistered_endpoint_stays_protected(self, leshan_client, dtls_endpoint):
        assert register(leshan_client, "ep-1", DTLS, event="unregistered").status_code == 201
        later = "2026-01-02T00:00:00Z"
        assert register(leshan_client, "ep-1", PLAIN, time=later).status_code == 403


class TestCommandTransport:
    """Leshan refuses a command whose transport differs from the registration."""

    @pytest.mark.parametrize(
        ("transport", "expected"), [(DTLS, "dtls_x509"), (PLAIN, None), ("", None)]
    )
    def test_commands_name_the_transport_of_dtls_endpoints(self, transport, expected):
        endpoint = EndpointFactory(endpoint="ep-1", transport_security=transport)
        operation = EndpointOperation.objects.create(
            endpoint=endpoint,
            resource_type=ResourceType.objects.get(object_id=3, resource_id=4),
            operation_type="send",
        )
        with (
            mock.patch("sensordata.tasks.requests.get") as get,
            mock.patch("sensordata.tasks.requests.post") as post,
        ):
            get.return_value.status_code = post.return_value.status_code = 404
            tasks.read_device_object("ep-1")
            tasks.read_firmware_object("ep-1")
            tasks.send_operation(operation.id)
        calls = [*get.call_args_list, *post.call_args_list]
        assert [c.kwargs["params"].get("transport") for c in calls] == [expected] * 3


class TestSendLocking:
    def test_send_checks_a_locked_row_on_first_contact(self, leshan_client):
        from sensordata import ingest

        seen = []

        def check(endpoint, ts):
            seen.append(endpoint)
            Endpoint.objects.filter(pk=endpoint.pk).update(transport_security=DTLS)
            endpoint.refresh_from_db()
            original(endpoint, ts)

        original = ingest.check_transport
        with mock.patch.object(ingest, "check_transport", side_effect=check):
            assert send(leshan_client, "ep-new", PLAIN).status_code == 403
        assert seen and seen[0] is not None
        assert not Endpoint.objects.filter(endpoint="ep-new").exists()
        assert not Resource.objects.filter(endpoint__endpoint="ep-new").exists()
