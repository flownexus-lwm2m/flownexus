#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from unittest.mock import patch

import pytest
from django.db import IntegrityError
from django.urls import reverse

from sensordata.factories import (
    EndpointFactory,
    FirmwareFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import EndpointOperation, FirmwareUpdate, ResourceType, SiteMembership
from sensordata.tasks import read_device_object, send_operation


def _device_object_response(version: str):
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


@pytest.mark.django_db(transaction=True)
class TestFirmwareUpdateFlow:
    @pytest.fixture(autouse=True)
    def setup_resources(self):
        self.rt_fw_version = ResourceTypeFactory(
            object_id=3, resource_id=3, name="Firmware Version", data_type=ResourceType.STRING
        )
        self.rt_pkg_uri = ResourceTypeFactory(
            object_id=5, resource_id=1, name="Package URI", data_type=ResourceType.STRING
        )
        self.rt_update = ResourceTypeFactory(
            object_id=5, resource_id=2, name="Update", data_type="NONE"
        )
        self.rt_state = ResourceTypeFactory(
            object_id=5, resource_id=3, name="State", data_type=ResourceType.INTEGER
        )
        self.rt_result = ResourceTypeFactory(
            object_id=5, resource_id=5, name="Update Result", data_type=ResourceType.INTEGER
        )

    @patch("sensordata.tasks.requests")
    def test_full_firmware_update_cycle(self, mock_requests, client, settings):
        settings.CELERY_TASK_ALWAYS_EAGER = True

        site = SiteFactory(name="Update Site")
        user = UserFactory(username="update_user")
        SiteMembershipFactory(
            user=user,
            site=site,
            role=SiteMembership.Role.ADMIN,
            can_manage_firmware=True,
            can_view_firmware=True,
        )
        endpoint = EndpointFactory(endpoint="test-device", site=site)
        firmware = FirmwareFactory(version="v2.0.0")

        mock_requests.put.return_value.status_code = 200
        mock_requests.put.return_value.json.return_value = {"status": "success"}
        mock_requests.post.return_value.status_code = 200
        mock_requests.post.return_value.json.return_value = {"status": "success"}
        mock_requests.get.return_value.status_code = 200
        mock_requests.get.return_value.json.return_value = _device_object_response("v2.0.0")

        # Start Update (User Action via View)
        client.force_login(user)
        response = client.post(
            reverse("frontend:firmware_list"),
            {"start_update": "1", "endpoint": endpoint.endpoint, "firmware": firmware.id},
        )
        assert response.status_code == 302

        firmware_update = FirmwareUpdate.objects.get(endpoint=endpoint, firmware=firmware)
        assert firmware_update.status == FirmwareUpdate.Status.URI_SENT
        assert firmware_update.state == FirmwareUpdate.State.STATE_IDLE
        assert firmware_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

        firmware_update.send_uri_operation.refresh_from_db()
        assert firmware_update.send_uri_operation.status == EndpointOperation.Status.CONFIRMED

        args, kwargs = mock_requests.put.call_args
        assert f"/clients/{endpoint.endpoint}/5/0/1" in args[0]
        assert kwargs["json"]["value"] == firmware.binary.url

        # Device reports DOWNLOADING
        client.post(
            reverse("post-single-resource"),
            {
                "ep": endpoint.endpoint,
                "obj_id": 5,
                "val": {
                    "kind": "singleResource",
                    "id": 3,
                    "type": "INTEGER",
                    "value": str(FirmwareUpdate.State.STATE_DOWNLOADING),
                },
            },
            content_type="application/json",
        )
        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert firmware_update.state == FirmwareUpdate.State.STATE_DOWNLOADING

        # Device reports DOWNLOADED -> triggers 5/0/2 execute
        client.post(
            reverse("post-single-resource"),
            {
                "ep": endpoint.endpoint,
                "obj_id": 5,
                "val": {
                    "kind": "singleResource",
                    "id": 3,
                    "type": "INTEGER",
                    "value": str(FirmwareUpdate.State.STATE_DOWNLOADED),
                },
            },
            content_type="application/json",
        )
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
    def test_version_normalization_underscore_vs_hyphen(self, mock_requests, client, settings):
        """Zephyr devices may report versions with underscores where the server
        stores them with hyphens."""
        settings.CELERY_TASK_ALWAYS_EAGER = True

        site = SiteFactory(name="Normalize Site")
        user = UserFactory(username="norm_user")
        SiteMembershipFactory(
            user=user,
            site=site,
            role=SiteMembership.Role.ADMIN,
            can_manage_firmware=True,
            can_view_firmware=True,
        )
        endpoint = EndpointFactory(endpoint="norm-device", site=site)
        firmware = FirmwareFactory(version="v0.9.13-dev1")

        mock_requests.put.return_value.status_code = 200
        mock_requests.post.return_value.status_code = 200
        mock_requests.get.return_value.status_code = 200
        mock_requests.get.return_value.json.return_value = _device_object_response("v0.9.13_dev1")

        client.force_login(user)
        response = client.post(
            reverse("frontend:firmware_list"),
            {"start_update": "1", "endpoint": endpoint.endpoint, "firmware": firmware.id},
        )
        assert response.status_code == 302

        firmware_update = FirmwareUpdate.objects.get(endpoint=endpoint, firmware=firmware)
        for state_val in (
            FirmwareUpdate.State.STATE_DOWNLOADING,
            FirmwareUpdate.State.STATE_DOWNLOADED,
            FirmwareUpdate.State.STATE_UPDATING,
        ):
            client.post(
                reverse("post-single-resource"),
                {
                    "ep": endpoint.endpoint,
                    "obj_id": 5,
                    "val": {
                        "kind": "singleResource",
                        "id": 3,
                        "type": "INTEGER",
                        "value": str(state_val),
                    },
                },
                content_type="application/json",
            )

        # Device reboots and registration /3 read reports underscore version
        read_device_object(endpoint.endpoint)

        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.SUCCEEDED

    @patch("sensordata.tasks.requests")
    def test_mid_download_version_report_does_not_abort_update(
        self, mock_requests, client, settings
    ):
        """A 3/0/3 report while DOWNLOADING must not prematurely fail or finish the update."""
        settings.CELERY_TASK_ALWAYS_EAGER = True

        site = SiteFactory(name="Reboot Site")
        user = UserFactory(username="reboot_user")
        SiteMembershipFactory(
            user=user,
            site=site,
            role=SiteMembership.Role.ADMIN,
            can_manage_firmware=True,
            can_view_firmware=True,
        )
        endpoint = EndpointFactory(endpoint="reboot-device", site=site)
        firmware = FirmwareFactory(version="v2.0.0")

        mock_requests.put.return_value.status_code = 200
        mock_requests.post.return_value.status_code = 200
        mock_requests.get.return_value.status_code = 200
        mock_requests.get.return_value.json.return_value = _device_object_response("v1.0.0")

        client.force_login(user)
        response = client.post(
            reverse("frontend:firmware_list"),
            {"start_update": "1", "endpoint": endpoint.endpoint, "firmware": firmware.id},
        )
        assert response.status_code == 302

        firmware_update = FirmwareUpdate.objects.get(endpoint=endpoint, firmware=firmware)
        client.post(
            reverse("post-single-resource"),
            {
                "ep": endpoint.endpoint,
                "obj_id": 5,
                "val": {
                    "kind": "singleResource",
                    "id": 3,
                    "type": "INTEGER",
                    "value": str(FirmwareUpdate.State.STATE_DOWNLOADING),
                },
            },
            content_type="application/json",
        )

        # Even a /3 read mid-download must not abort the active download
        read_device_object(endpoint.endpoint)

        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert firmware_update.is_active is True

    @patch("sensordata.tasks.requests")
    def test_send_uri_failure_propagates_to_firmware_update(self, mock_requests, client, settings):
        """When send_operation fails after MAX_ATTEMPTS gateway 500s, FirmwareUpdate is FAILED."""
        settings.CELERY_TASK_ALWAYS_EAGER = True

        site = SiteFactory(name="Propagate Site")
        user = UserFactory(username="prop_user")
        SiteMembershipFactory(
            user=user,
            site=site,
            role=SiteMembership.Role.ADMIN,
            can_manage_firmware=True,
            can_view_firmware=True,
        )
        endpoint = EndpointFactory(endpoint="prop-device", site=site)
        firmware = FirmwareFactory(version="v2.0.0")

        mock_requests.put.return_value.status_code = 500
        mock_requests.put.return_value.text = "internal error"

        client.force_login(user)
        response = client.post(
            reverse("frontend:firmware_list"),
            {"start_update": "1", "endpoint": endpoint.endpoint, "firmware": firmware.id},
        )
        assert response.status_code == 302

        firmware_update = FirmwareUpdate.objects.get(endpoint=endpoint, firmware=firmware)
        firmware_update.send_uri_operation.refresh_from_db()
        assert firmware_update.send_uri_operation.status == EndpointOperation.Status.QUEUED
        assert firmware_update.send_uri_operation.transmit_counter == 1

        send_operation(firmware_update.send_uri_operation.id)
        firmware_update.send_uri_operation.refresh_from_db()
        assert firmware_update.send_uri_operation.transmit_counter == 2
        assert firmware_update.send_uri_operation.status == EndpointOperation.Status.QUEUED

        send_operation(firmware_update.send_uri_operation.id)
        firmware_update.send_uri_operation.refresh_from_db()
        assert firmware_update.send_uri_operation.transmit_counter == 3
        assert firmware_update.send_uri_operation.status == EndpointOperation.Status.FAILED

        firmware_update.refresh_from_db()
        assert firmware_update.status == FirmwareUpdate.Status.FAILED
        assert firmware_update.completed_at is not None
        assert firmware_update.failure_reason != ""
        # Raw device result stays DEFAULT (0); server never fabricates device result 8.
        assert firmware_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

    @patch("sensordata.tasks.requests")
    def test_db_unique_constraint_prevents_second_active_update(
        self, mock_requests, client, settings
    ):
        """A DB partial UniqueConstraint prevents two active updates for one endpoint."""
        settings.CELERY_TASK_ALWAYS_EAGER = True

        site = SiteFactory(name="Unique Site")
        user = UserFactory(username="unique_user")
        SiteMembershipFactory(
            user=user,
            site=site,
            role=SiteMembership.Role.ADMIN,
            can_manage_firmware=True,
            can_view_firmware=True,
        )
        endpoint = EndpointFactory(endpoint="unique-device", site=site)
        firmware_v1 = FirmwareFactory(version="v1.0.0")
        firmware_v2 = FirmwareFactory(version="v2.0.0")

        mock_requests.put.return_value.status_code = 200

        client.force_login(user)
        response = client.post(
            reverse("frontend:firmware_list"),
            {"start_update": "1", "endpoint": endpoint.endpoint, "firmware": firmware_v1.id},
        )
        assert response.status_code == 302

        with pytest.raises(IntegrityError):
            FirmwareUpdate.objects.create(
                endpoint=endpoint,
                firmware=firmware_v2,
                status=FirmwareUpdate.Status.PENDING,
            )
