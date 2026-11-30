#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.urls import reverse

from sensordata.factories import EndpointFactory, FirmwareFactory
from sensordata.fota import (
    cancel_firmware_update,
    on_device_firmware_version,
    on_object5_report,
    on_operation_confirmed,
    start_firmware_update,
)
from sensordata.models import EndpointOperation, FirmwareUpdate, Resource


@pytest.mark.django_db
class TestFotaStateMachine:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("load_initial_resource_types")

    def _post_timestamped(self, client, ep: str, nodes: dict):
        payload = {
            "ep": ep,
            "val": [{"null": {"nodes": nodes}}],
        }
        return client.post(
            reverse("post-timestamped-resource"),
            payload,
            content_type="application/json",
        )

    def test_happy_path_via_5_0_5_success(self, client):
        ep = EndpointFactory(endpoint="urn:fota:happy505")
        fw = FirmwareFactory(version="v2.0.0")
        fw_update = start_firmware_update(ep, fw)
        assert fw_update.status == FirmwareUpdate.Status.PENDING

        on_operation_confirmed(fw_update.send_uri_operation)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.URI_SENT

        # 5/0/3=1 (DOWNLOADING) + 5/0/5=0 (DEFAULT) together must NOT abort
        resp = self._post_timestamped(
            client,
            ep.endpoint,
            {
                "/5/0/3": {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": "1"},
                "/5/0/5": {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": "0"},
            },
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert fw_update.state == FirmwareUpdate.State.STATE_DOWNLOADING
        assert fw_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

        # 5/0/3=2 (DOWNLOADED) creates exactly one execute op
        resp = self._post_timestamped(
            client,
            ep.endpoint,
            {"/5/0/3": {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": "2"}},
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        assert fw_update.execute_operation is not None
        first_exec_id = fw_update.execute_operation_id

        # Repeated 5/0/3=2 does NOT create a second execute op
        resp = self._post_timestamped(
            client,
            ep.endpoint,
            {"/5/0/3": {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": "2"}},
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.execute_operation_id == first_exec_id
        assert (
            EndpointOperation.objects.filter(
                resource__endpoint=ep,
                resource__resource_type__object_id=5,
                resource__resource_type__resource_id=2,
            ).count()
            == 1
        )

        # Execute confirmed -> UPDATING
        on_operation_confirmed(fw_update.execute_operation)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.UPDATING

        # Co-reported 5/0/5=1 + 5/0/3=0 in either order returns 201 and SUCCEEDS
        resp = self._post_timestamped(
            client,
            ep.endpoint,
            {
                "/5/0/5": {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": "1"},
                "/5/0/3": {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": "0"},
            },
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE
        assert fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS
        assert fw_update.completed_at is not None

    @pytest.mark.parametrize(
        "order",
        [
            ("/5/0/3", "/5/0/5"),
            ("/5/0/5", "/5/0/3"),
        ],
    )
    def test_co_reported_downloading_and_default_result_order_independent(self, client, order):
        ep = EndpointFactory(endpoint=f"urn:fota:order-{order[0][-1]}")
        fw = FirmwareFactory(version=f"v2.1.{order[0][-1]}")
        fw_update = start_firmware_update(ep, fw)
        on_operation_confirmed(fw_update.send_uri_operation)

        raw = {
            "/5/0/3": {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": "1"},
            "/5/0/5": {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": "0"},
        }
        nodes = {k: raw[k] for k in order}
        resp = self._post_timestamped(client, ep.endpoint, nodes)
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert fw_update.is_active is True

    @pytest.mark.parametrize("result_code", list(range(2, 10)))
    def test_all_device_failure_result_codes_fail_update(self, result_code):
        ep = EndpointFactory(endpoint=f"urn:fota:err-{result_code}")
        fw = FirmwareFactory(version=f"v3.0.{result_code}")
        fw_update = start_firmware_update(ep, fw)
        on_operation_confirmed(fw_update.send_uri_operation)

        on_object5_report(ep, {3: "0", 5: str(result_code)})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert fw_update.result == result_code
        assert fw_update.completed_at is not None
        assert str(result_code) in fw_update.failure_reason

    def test_out_of_band_object5_report_without_active_update_is_stored_and_returns_201(
        self, client
    ):
        ep = EndpointFactory(endpoint="urn:fota:oob")
        resp = self._post_timestamped(
            client,
            ep.endpoint,
            {
                "/5/0/3": {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": "0"},
                "/5/0/5": {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": "0"},
                "/5/0/6": {"kind": "singleResource", "id": 6, "type": "STRING", "value": "app"},
                "/5/0/7": {"kind": "singleResource", "id": 7, "type": "STRING", "value": "1.0.0"},
                "/5/0/9": {"kind": "singleResource", "id": 9, "type": "INTEGER", "value": "0"},
            },
        )
        assert resp.status_code == 201
        assert Resource.objects.filter(endpoint=ep, resource_type__object_id=5).count() == 5

    def test_invalid_non_integer_object5_value_does_not_crash(self):
        ep = EndpointFactory(endpoint="urn:fota:badint")
        fw = FirmwareFactory(version="v2.2.0")
        fw_update = start_firmware_update(ep, fw)

        on_object5_report(ep, {3: "not-an-int", 5: "99"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.PENDING
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE

    def test_stale_5_0_5_in_pending_is_ignored(self):
        ep = EndpointFactory(endpoint="urn:fota:stale")
        fw = FirmwareFactory(version="v2.3.0")
        fw_update = start_firmware_update(ep, fw)

        for stale_code in ("1", "8"):
            on_object5_report(ep, {5: stale_code})
            fw_update.refresh_from_db()
            assert fw_update.status == FirmwareUpdate.Status.PENDING
            assert fw_update.is_active is True

    def test_3_0_3_ignored_mid_download_even_for_same_version_reflash(self):
        ep = EndpointFactory(endpoint="urn:fota:reflash")
        fw = FirmwareFactory(version="v1.0.0")
        fw_update = start_firmware_update(ep, fw)
        on_operation_confirmed(fw_update.send_uri_operation)
        on_object5_report(ep, {3: "1"})

        # Non-registration and registration 3/0/3 reads mid-download both ignored
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=False)
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING

    def test_3_0_3_mismatch_after_updating_fails_update(self):
        ep = EndpointFactory(endpoint="urn:fota:rollback")
        fw = FirmwareFactory(version="v2.0.0")
        fw_update = start_firmware_update(ep, fw)
        on_operation_confirmed(fw_update.send_uri_operation)
        on_object5_report(ep, {3: "2"})
        fw_update.refresh_from_db()
        on_operation_confirmed(fw_update.execute_operation)
        assert FirmwareUpdate.objects.get(pk=fw_update.pk).status == FirmwareUpdate.Status.UPDATING

        # Non-registration read ignored
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=False)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.UPDATING

        # Post-reboot registration read mismatch fails update
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert "mismatch" in fw_update.failure_reason.lower()

    def test_cancel_firmware_update_aborts_pending_ops_and_allows_retry(self):
        ep = EndpointFactory(endpoint="urn:fota:cancel")
        fw = FirmwareFactory(version="v2.4.0")
        fw_update = start_firmware_update(ep, fw)

        # Second active update rejected
        with pytest.raises(ValidationError):
            start_firmware_update(ep, fw)

        cancel_firmware_update(fw_update, reason="Cancelled by admin")
        fw_update.refresh_from_db()
        fw_update.send_uri_operation.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.CANCELLED
        assert fw_update.completed_at is not None
        assert fw_update.send_uri_operation.status == EndpointOperation.Status.CANCELLED

        # Retry creates a new FirmwareUpdate row preserving history
        retry_update = start_firmware_update(ep, fw)
        assert retry_update.pk != fw_update.pk
        assert FirmwareUpdate.objects.filter(endpoint=ep).count() == 2

    def test_package_uri_uses_firmware_base_url_and_validates_length(self, settings):
        ep = EndpointFactory(endpoint="urn:fota:uri")
        fw = FirmwareFactory(version="v2.5.0")

        settings.FIRMWARE_BASE_URL = ""
        assert fw.get_package_uri().startswith("/binaries/")

        settings.FIRMWARE_BASE_URL = "https://fw.flownexus.org/"
        uri = fw.get_package_uri()
        assert uri.startswith("https://fw.flownexus.org/binaries/")
        assert "//binaries" not in uri

        settings.FIRMWARE_BASE_URL = "https://" + "a" * 250 + ".example.com"
        with pytest.raises(ValidationError, match="255"):
            start_firmware_update(ep, fw)
