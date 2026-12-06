#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import IntegrityError
from django.urls import reverse

from sensordata.factories import (
    EndpointFactory,
    FirmwareFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import EndpointOperation, FirmwareUpdate, SiteMembership
from sensordata.tasks import read_device_object, send_operation


def _device_object_response(version: str) -> dict:
    return {
        "status": "CONTENT",
        "code": "2.05",
        "content": {
            "kind": "obj",
            "id": 3,
            "instances": [
                {
                    "kind": "instance",
                    "id": 0,
                    "resources": [
                        {
                            "kind": "singleResource",
                            "id": 3,
                            "type": "STRING",
                            "value": version,
                        }
                    ],
                }
            ],
        },
    }


def _mock_ok_requests(mock_requests, device_version: str) -> None:
    mock_requests.put.return_value.status_code = 200
    mock_requests.put.return_value.json.return_value = {"status": "success"}
    mock_requests.post.return_value.status_code = 200
    mock_requests.post.return_value.json.return_value = {"status": "success"}
    mock_requests.get.return_value.status_code = 200
    mock_requests.get.return_value.json.return_value = _device_object_response(device_version)


@pytest.mark.django_db(transaction=True)
class TestFirmwareUpdateFlow:
    @pytest.fixture(autouse=True)
    def setup_env(self, settings):
        call_command("load_initial_resource_types")
        settings.CELERY_TASK_ALWAYS_EAGER = True

    def _make_admin_endpoint(self, client, ep_name: str):
        site = SiteFactory(name=f"Site-{ep_name}")
        user = UserFactory(username=f"user-{ep_name}")
        SiteMembershipFactory(
            user=user,
            site=site,
            role=SiteMembership.Role.ADMIN,
            can_manage_firmware=True,
            can_view_firmware=True,
        )
        client.force_login(user)
        return EndpointFactory(endpoint=ep_name, site=site)

    def _start_frontend_update(self, client, endpoint, firmware) -> FirmwareUpdate:
        response = client.post(
            reverse("frontend:firmware_list"),
            {"start_update": "1", "endpoint": endpoint.endpoint, "firmware": firmware.id},
        )
        assert response.status_code == 302
        return FirmwareUpdate.objects.get(endpoint=endpoint, firmware=firmware)

    def _post_obj5_state(self, gateway_client, endpoint, state: FirmwareUpdate.State):
        return gateway_client.post(
            reverse("post-single-resource"),
            {
                "ep": endpoint.endpoint,
                "obj_id": 5,
                "val": {
                    "kind": "singleResource",
                    "id": 3,
                    "type": "INTEGER",
                    "value": str(state),
                },
            },
            content_type="application/json",
        )

    @patch("sensordata.tasks.requests")
    def test_full_firmware_update_cycle(self, mock_requests, client, gateway_client):
        endpoint = self._make_admin_endpoint(client, "test-device")
        firmware = FirmwareFactory(version="v2.0.0")
        _mock_ok_requests(mock_requests, "v2.0.0")

        firmware_update = self._start_frontend_update(client, endpoint, firmware)
        assert firmware_update.status == FirmwareUpdate.Status.URI_SENT
        assert firmware_update.state == FirmwareUpdate.State.STATE_IDLE
        assert firmware_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

        firmware_update.send_uri_operation.refresh_from_db()
        assert firmware_update.send_uri_operation.status == EndpointOperation.Status.CONFIRMED
        args, kwargs = mock_requests.put.call_args
        assert f"/clients/{endpoint.endpoint}/5/0/1" in args[0]
        assert kwargs["json"]["value"] == firmware.binary.url

        # Device reports DOWNLOADING
        self._post_obj5_state(gateway_client, endpoint, FirmwareUpdate.State.STATE_DOWNLOADING)
        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert firmware_update.state == FirmwareUpdate.State.STATE_DOWNLOADING

        # Device reports DOWNLOADED -> triggers 5/0/2 execute
        self._post_obj5_state(gateway_client, endpoint, FirmwareUpdate.State.STATE_DOWNLOADED)
        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.UPDATING
        assert firmware_update.execute_operation is not None
        assert firmware_update.execute_operation.status == EndpointOperation.Status.CONFIRMED
        assert f"/clients/{endpoint.endpoint}/5/0/2" in mock_requests.post.call_args.args[0]

        # Device reboots and registration read of /3 reports new version
        read_device_object(endpoint.endpoint)
        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.SUCCEEDED
        assert firmware_update.completed_at is not None

    @patch("sensordata.tasks.requests")
    def test_version_normalization_underscore_vs_hyphen(
        self, mock_requests, client, gateway_client
    ):
        """Zephyr devices may report versions with underscores where the server
        stores them with hyphens."""
        endpoint = self._make_admin_endpoint(client, "norm-device")
        firmware = FirmwareFactory(version="v0.9.13-dev1")
        _mock_ok_requests(mock_requests, "v0.9.13_dev1")

        firmware_update = self._start_frontend_update(client, endpoint, firmware)
        for state_val in (
            FirmwareUpdate.State.STATE_DOWNLOADING,
            FirmwareUpdate.State.STATE_DOWNLOADED,
            FirmwareUpdate.State.STATE_UPDATING,
        ):
            self._post_obj5_state(gateway_client, endpoint, state_val)

        read_device_object(endpoint.endpoint)
        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.SUCCEEDED

    @patch("sensordata.tasks.requests")
    def test_mid_download_version_report_does_not_abort_update(
        self, mock_requests, client, gateway_client
    ):
        """A 3/0/3 report while DOWNLOADING must not prematurely fail or finish the update."""
        endpoint = self._make_admin_endpoint(client, "reboot-device")
        firmware = FirmwareFactory(version="v2.0.0")
        _mock_ok_requests(mock_requests, "v1.0.0")

        firmware_update = self._start_frontend_update(client, endpoint, firmware)
        self._post_obj5_state(gateway_client, endpoint, FirmwareUpdate.State.STATE_DOWNLOADING)

        read_device_object(endpoint.endpoint)
        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert firmware_update.is_active is True

    @patch("sensordata.tasks.requests")
    def test_send_uri_failure_propagates_to_firmware_update(self, mock_requests, client):
        """When send_operation fails after MAX_ATTEMPTS gateway 500s, FirmwareUpdate is FAILED."""
        endpoint = self._make_admin_endpoint(client, "prop-device")
        firmware = FirmwareFactory(version="v2.0.0")

        mock_requests.put.return_value.status_code = 500
        mock_requests.put.return_value.text = "internal error"

        firmware_update = self._start_frontend_update(client, endpoint, firmware)
        op = firmware_update.send_uri_operation

        for expected_attempts, expected_status in (
            (1, EndpointOperation.Status.QUEUED),
            (2, EndpointOperation.Status.QUEUED),
            (3, EndpointOperation.Status.FAILED),
        ):
            if expected_attempts > 1:
                send_operation(op.id)
            op.refresh_from_db()
            assert op.transmit_counter == expected_attempts
            assert op.status == expected_status

        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.FAILED
        assert firmware_update.completed_at is not None
        assert firmware_update.failure_reason != ""
        # Raw device result stays DEFAULT (0); server never fabricates device result 8.
        assert firmware_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

    def test_db_unique_constraint_prevents_second_active_update(self):
        """A DB partial UniqueConstraint prevents two active updates for one endpoint."""
        endpoint = EndpointFactory(endpoint="unique-device")
        FirmwareUpdate.objects.create(
            endpoint=endpoint,
            firmware=FirmwareFactory(version="v1.0.0"),
            status=FirmwareUpdate.Status.PENDING,
        )

        with pytest.raises(IntegrityError):
            FirmwareUpdate.objects.create(
                endpoint=endpoint,
                firmware=FirmwareFactory(version="v2.0.0"),
                status=FirmwareUpdate.Status.PENDING,
            )
