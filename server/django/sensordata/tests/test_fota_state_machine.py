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


def _obj5_node(res_id: int, value: str, data_type: str = "INTEGER") -> dict:
    return {"kind": "singleResource", "id": res_id, "type": data_type, "value": value}


def _advance_update(
    ep,
    fw,
    to_status: FirmwareUpdate.Status = FirmwareUpdate.Status.PENDING,
) -> FirmwareUpdate:
    fw_update = start_firmware_update(ep, fw)
    if to_status == FirmwareUpdate.Status.PENDING:
        return fw_update

    on_operation_confirmed(fw_update.send_uri_operation)
    if to_status == FirmwareUpdate.Status.URI_SENT:
        fw_update.refresh_from_db()
        return fw_update

    if to_status == FirmwareUpdate.Status.DOWNLOADING:
        on_object5_report(ep, {3: "1", 5: "0"})
        fw_update.refresh_from_db()
        return fw_update

    on_object5_report(ep, {3: "2", 5: "0"})
    fw_update.refresh_from_db()
    if to_status == FirmwareUpdate.Status.DOWNLOADED:
        return fw_update

    if to_status == FirmwareUpdate.Status.UPDATING:
        on_operation_confirmed(fw_update.execute_operation)
        fw_update.refresh_from_db()
        return fw_update

    if to_status == FirmwareUpdate.Status.VERIFYING:
        on_operation_confirmed(fw_update.execute_operation)
        on_device_firmware_version(ep, fw.version, from_registration_read=True)
        fw_update.refresh_from_db()
        return fw_update

    raise ValueError(f"Unsupported target status: {to_status}")


@pytest.mark.django_db
class TestFotaStateMachine:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("sync_lwm2m_models")

    def _post_timestamped(self, leshan_client, ep: str, nodes: dict):
        return leshan_client.post(
            reverse("post-timestamped-resource"),
            {"ep": ep, "transport_security": "plaintext", "val": [{"null": {"nodes": nodes}}]},
            content_type="application/json",
        )

    def test_happy_path_via_5_0_5_success(self, leshan_client):
        ep = EndpointFactory(endpoint="urn:fota:happy505")
        fw_update = _advance_update(ep, FirmwareFactory(version="v2.0.0"))
        assert fw_update.status == FirmwareUpdate.Status.PENDING

        on_operation_confirmed(fw_update.send_uri_operation)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.URI_SENT

        # 5/0/3=1 (DOWNLOADING) + 5/0/5=0 (DEFAULT) together must NOT abort
        resp = self._post_timestamped(
            leshan_client,
            ep.endpoint,
            {"/5/0/3": _obj5_node(3, "1"), "/5/0/5": _obj5_node(5, "0")},
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert fw_update.state == FirmwareUpdate.State.STATE_DOWNLOADING
        assert fw_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

        # 5/0/3=2 (DOWNLOADED) creates exactly one execute op
        resp = self._post_timestamped(leshan_client, ep.endpoint, {"/5/0/3": _obj5_node(3, "2")})
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        assert fw_update.execute_operation is not None
        first_exec_id = fw_update.execute_operation_id

        # Repeated 5/0/3=2 does NOT create a second execute op
        resp = self._post_timestamped(leshan_client, ep.endpoint, {"/5/0/3": _obj5_node(3, "2")})
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.execute_operation_id == first_exec_id
        assert (
            EndpointOperation.objects.filter(
                endpoint=ep,
                resource_type__object_id=5,
                resource_type__resource_id=2,
            ).count()
            == 1
        )

        # Execute confirmed -> UPDATING
        on_operation_confirmed(fw_update.execute_operation)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.UPDATING

        # Post-reboot 3/0/3 match -> VERIFYING (awaits 5/0/5=1 confirmation)
        on_device_firmware_version(ep, "v2.0.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.VERIFYING
        assert fw_update.completed_at is None

        # Co-reported 5/0/5=1 + 5/0/3=0 returns 201 and SUCCEEDS
        resp = self._post_timestamped(
            leshan_client,
            ep.endpoint,
            {"/5/0/5": _obj5_node(5, "1"), "/5/0/3": _obj5_node(3, "0")},
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE
        assert fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS
        assert fw_update.completed_at is not None

    @pytest.mark.parametrize("order", [("/5/0/3", "/5/0/5"), ("/5/0/5", "/5/0/3")])
    def test_co_reported_downloading_and_default_result_order_independent(
        self, leshan_client, order
    ):
        ep = EndpointFactory(endpoint=f"urn:fota:order-{order[0][-1]}")
        fw_update = _advance_update(
            ep, FirmwareFactory(version=f"v2.1.{order[0][-1]}"), FirmwareUpdate.Status.URI_SENT
        )

        raw = {"/5/0/3": _obj5_node(3, "1"), "/5/0/5": _obj5_node(5, "0")}
        resp = self._post_timestamped(leshan_client, ep.endpoint, {k: raw[k] for k in order})
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert fw_update.is_active is True

    @pytest.mark.parametrize("result_code", list(range(2, 10)))
    def test_all_device_failure_result_codes_fail_update(self, result_code):
        ep = EndpointFactory(endpoint=f"urn:fota:err-{result_code}")
        fw_update = _advance_update(
            ep, FirmwareFactory(version=f"v3.0.{result_code}"), FirmwareUpdate.Status.URI_SENT
        )

        on_object5_report(ep, {3: "0", 5: str(result_code)})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert fw_update.result == result_code
        assert fw_update.completed_at is not None
        assert str(result_code) in fw_update.failure_reason

    def test_fast_device_failure_while_uri_in_flight_fails_pending_update(self):
        ep = EndpointFactory(endpoint="urn:fota:fast-fail")
        fw_update = _advance_update(ep, FirmwareFactory(version="v3.1.0"))
        op = fw_update.send_uri_operation
        op.status = EndpointOperation.Status.SENDING
        op.save(update_fields=["status"])

        on_object5_report(ep, {3: "0", 5: "7"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert fw_update.result == FirmwareUpdate.Result.RESULT_INVALID_URI

    def test_out_of_band_object5_report_without_active_update_is_stored_and_returns_201(
        self, leshan_client
    ):
        ep = EndpointFactory(endpoint="urn:fota:oob")
        resp = self._post_timestamped(
            leshan_client,
            ep.endpoint,
            {
                "/5/0/3": _obj5_node(3, "0"),
                "/5/0/5": _obj5_node(5, "0"),
                "/5/0/6": _obj5_node(6, "app", "STRING"),
                "/5/0/7": _obj5_node(7, "1.0.0", "STRING"),
                "/5/0/9": _obj5_node(9, "0"),
            },
        )
        assert resp.status_code == 201
        assert Resource.objects.filter(endpoint=ep, resource_type__object_id=5).count() == 5

    def test_invalid_non_integer_object5_value_does_not_crash(self):
        ep = EndpointFactory(endpoint="urn:fota:badint")
        fw_update = _advance_update(ep, FirmwareFactory(version="v2.2.0"))

        on_object5_report(ep, {3: "not-an-int", 5: "99"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.PENDING
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE

    def test_stale_5_0_5_in_pending_is_ignored(self):
        ep = EndpointFactory(endpoint="urn:fota:stale")
        fw_update = _advance_update(ep, FirmwareFactory(version="v2.3.0"))

        for op_status in (
            EndpointOperation.Status.QUEUED,
            EndpointOperation.Status.AMBIGUOUS,
        ):
            fw_update.send_uri_operation.status = op_status
            fw_update.send_uri_operation.save(update_fields=["status"])
            for stale_code in ("1", "4", "8"):
                on_object5_report(ep, {3: "0", 5: stale_code})
                fw_update.refresh_from_db()
                assert fw_update.status == FirmwareUpdate.Status.PENDING
                assert fw_update.is_active is True

    def test_3_0_3_ignored_mid_download_even_for_same_version_reflash(self):
        ep = EndpointFactory(endpoint="urn:fota:reflash")
        fw_update = _advance_update(
            ep, FirmwareFactory(version="v1.0.0"), FirmwareUpdate.Status.DOWNLOADING
        )

        # Non-registration and registration 3/0/3 reads mid-download both ignored
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=False)
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING

    @pytest.mark.parametrize(
        ("reported_version", "expected_status", "expect_completed", "expect_mismatch_reason"),
        [
            ("v2.0.0", FirmwareUpdate.Status.VERIFYING, False, False),
            ("v1.0.0", FirmwareUpdate.Status.FAILED, True, True),
        ],
    )
    def test_3_0_3_after_updating_resolves_update(
        self, reported_version, expected_status, expect_completed, expect_mismatch_reason
    ):
        ep = EndpointFactory(endpoint=f"urn:fota:ver-{reported_version}")
        fw_update = _advance_update(
            ep, FirmwareFactory(version="v2.0.0"), FirmwareUpdate.Status.UPDATING
        )

        # Non-registration 3/0/3 read ignored
        on_device_firmware_version(ep, reported_version, from_registration_read=False)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.UPDATING

        # Post-reboot registration 3/0/3 read moves to VERIFYING on match or FAILED on mismatch
        on_device_firmware_version(ep, reported_version, from_registration_read=True, rebooted=True)
        fw_update.refresh_from_db()
        assert fw_update.status == expected_status
        if expect_completed:
            assert fw_update.completed_at is not None
        else:
            assert fw_update.completed_at is None
        if expect_mismatch_reason:
            assert "mismatch" in fw_update.failure_reason.lower()

    def test_cancel_firmware_update_aborts_pending_ops_and_allows_retry(self):
        ep = EndpointFactory(endpoint="urn:fota:cancel")
        fw = FirmwareFactory(version="v2.4.0")
        fw_update = _advance_update(ep, fw)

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

    @pytest.mark.parametrize(
        "target_status",
        [FirmwareUpdate.Status.DOWNLOADING, FirmwareUpdate.Status.DOWNLOADED],
    )
    def test_idle_with_default_result_during_download_fails_update(self, target_status):
        ep = EndpointFactory(endpoint=f"urn:fota:idle-{target_status}")
        fw_update = _advance_update(
            ep, FirmwareFactory(version=f"v2.6.{target_status}"), target_status
        )
        assert fw_update.status == target_status

        on_object5_report(ep, {3: "0", 5: "0"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert fw_update.completed_at is not None
        assert "idle" in fw_update.failure_reason.lower()
        if fw_update.execute_operation is not None:
            fw_update.execute_operation.refresh_from_db()
            assert fw_update.execute_operation.status == EndpointOperation.Status.CANCELLED

    def test_downloaded_ambiguous_execute_idle_then_3_0_3_match_succeeds(self):
        ep = EndpointFactory(endpoint="urn:fota:ambiguous-exec-idle")
        fw_update = _advance_update(
            ep, FirmwareFactory(version="v2.6.9"), FirmwareUpdate.Status.DOWNLOADED
        )

        exec_op = fw_update.execute_operation
        exec_op.status = EndpointOperation.Status.AMBIGUOUS
        exec_op.save(update_fields=["status"])

        # After an MCUboot swap reboot, Object 5 resets to {3: 0, 5: 0} before /3 is read.
        on_object5_report(ep, {3: "0", 5: "0"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        assert fw_update.completed_at is None

        # The subsequent post-reboot /3 read moves to VERIFYING and confirms execute_operation.
        on_device_firmware_version(ep, "v2.6.9", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.VERIFYING
        assert fw_update.completed_at is None
        exec_op.refresh_from_db()
        assert exec_op.status == EndpointOperation.Status.CONFIRMED

        # Confirming with 5/0/5=1 completes the update.
        on_object5_report(ep, {3: "0", 5: "1"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED
        assert fw_update.completed_at is not None

    def test_5_0_5_success_ignored_during_downloading(self):
        ep = EndpointFactory(endpoint="urn:fota:stale-success-dl")
        fw_update = _advance_update(
            ep, FirmwareFactory(version="v2.7.0"), FirmwareUpdate.Status.URI_SENT
        )

        # Co-reported 5/0/3=1 + stale 5/0/5=1 while URI_SENT must move to DOWNLOADING, not SUCCEEDED
        on_object5_report(ep, {3: "1", 5: "1"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert fw_update.completed_at is None

        # Standalone 5/0/5=1 while DOWNLOADING must also be ignored without storing result=1
        on_object5_report(ep, {5: "1"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        assert fw_update.result == FirmwareUpdate.Result.RESULT_DEFAULT
        assert fw_update.completed_at is None

    def test_co_reported_success_and_idle_in_reverse_key_order(self, leshan_client):
        ep = EndpointFactory(endpoint="urn:fota:rev-order")
        fw_update = _advance_update(
            ep, FirmwareFactory(version="v2.9.0"), FirmwareUpdate.Status.VERIFYING
        )

        # Key 3 (IDLE) appears before key 5 (SUCCESS)
        resp = self._post_timestamped(
            leshan_client,
            ep.endpoint,
            {"/5/0/3": _obj5_node(3, "0"), "/5/0/5": _obj5_node(5, "1")},
        )
        assert resp.status_code == 201
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE
        assert fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS
        assert fw_update.completed_at is not None
