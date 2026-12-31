#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from sensordata import services
from sensordata.factories import EndpointFactory, FirmwareFactory
from sensordata.fota import (
    fota_deadline_seconds,
    on_device_firmware_version,
    on_object5_report,
    on_operation_confirmed,
    start_firmware_update,
)
from sensordata.ingest import Source, ingest_timestamped, record_registration_event
from sensordata.models import Endpoint, EndpointOperation, FirmwareUpdate, Resource, ResourceType
from sensordata.tasks import sweep_fota_deadlines


def _obj5_response(state: int, result: int) -> dict:
    return {
        "status": "CONTENT",
        "code": "2.05",
        "content": {
            "kind": "obj",
            "id": 5,
            "instances": [
                {
                    "kind": "instance",
                    "id": 0,
                    "resources": [
                        {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": state},
                        {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": result},
                    ],
                }
            ],
        },
    }


def _obj3_response(version: str) -> dict:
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
                        {"kind": "singleResource", "id": 3, "type": "STRING", "value": version},
                    ],
                }
            ],
        },
    }


def _advance(ep: Endpoint, version: str, status: FirmwareUpdate.Status) -> FirmwareUpdate:
    with patch("sensordata.fota._schedule_dispatch"):
        fw_update = start_firmware_update(ep, FirmwareFactory(version=version))
        if status == FirmwareUpdate.Status.PENDING:
            return fw_update
        fw_update.send_uri_operation.status = EndpointOperation.Status.CONFIRMED
        fw_update.send_uri_operation.save(update_fields=["status"])
        on_operation_confirmed(fw_update.send_uri_operation)
        if status == FirmwareUpdate.Status.URI_SENT:
            fw_update.refresh_from_db()
            return fw_update
        on_object5_report(ep, {3: "1", 5: "0"})
        if status == FirmwareUpdate.Status.DOWNLOADING:
            fw_update.refresh_from_db()
            return fw_update
        on_object5_report(ep, {3: "2", 5: "0"})
        fw_update.refresh_from_db()
        if status == FirmwareUpdate.Status.DOWNLOADED:
            return fw_update
        fw_update.execute_operation.status = EndpointOperation.Status.CONFIRMED
        fw_update.execute_operation.save(update_fields=["status"])
        on_operation_confirmed(fw_update.execute_operation)
        if status == FirmwareUpdate.Status.UPDATING:
            fw_update.refresh_from_db()
            return fw_update
        on_device_firmware_version(ep, version, from_registration_read=True)
        fw_update.refresh_from_db()
        return fw_update


@pytest.mark.django_db(transaction=True)
class TestFotaDeadlinesF1:
    @pytest.fixture(autouse=True)
    def load_models(self):
        call_command("sync_lwm2m_models")

    def test_pending_has_no_deadline_and_survives_sweep(self):
        ep = EndpointFactory(endpoint="urn:f1:pending", binding_mode="UQ", lifetime=60)
        fw_update = _advance(ep, "v1.0.0", FirmwareUpdate.Status.PENDING)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(days=30)
        )
        fw_update.refresh_from_db()

        assert fota_deadline_seconds(fw_update) is None
        assert sweep_fota_deadlines() == 0
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.PENDING

    def test_queue_mode_deadline_respects_2x_lifetime(self, settings):
        settings.FOTA_TIMEOUT_DOWNLOADING_SECONDS = 3600
        ep = EndpointFactory(endpoint="urn:f1:qm24h", binding_mode="UQ", lifetime=86400)
        fw_update = _advance(ep, "v1.1.0", FirmwareUpdate.Status.DOWNLOADING)

        # 24 h sleep device must get 2 * lifetime (48 h), not 1 h.
        assert fota_deadline_seconds(fw_update) == 172800

        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(hours=25)
        )
        assert sweep_fota_deadlines() == 0
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING

    @patch("sensordata.tasks.requests.get")
    def test_deadline_reads_object5_first_and_fails_if_sleeping_503(self, mock_get, settings):
        settings.FOTA_TIMEOUT_DOWNLOADING_SECONDS = 60
        ep = EndpointFactory(endpoint="urn:f1:sleep503", binding_mode="U")
        fw_update = _advance(ep, "v1.2.0", FirmwareUpdate.Status.DOWNLOADING)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )

        mock_get.return_value.status_code = 503
        mock_get.return_value.text = "sleeping"

        assert sweep_fota_deadlines() == 1
        assert mock_get.called
        assert f"/clients/{ep.endpoint}/5" in mock_get.call_args.args[0]

        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert "timed out" in fw_update.failure_reason.lower()
        assert fw_update.completed_at is not None

    @patch("sensordata.tasks.requests.get")
    def test_deadline_reconciles_downloaded_instead_of_failing(self, mock_get, settings):
        settings.FOTA_TIMEOUT_DOWNLOADING_SECONDS = 60
        ep = EndpointFactory(endpoint="urn:f1:reconcile", binding_mode="U")
        fw_update = _advance(ep, "v1.3.0", FirmwareUpdate.Status.DOWNLOADING)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )

        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = _obj5_response(state=2, result=0)

        assert sweep_fota_deadlines() == 0
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        assert fw_update.execute_operation is not None

    @patch("sensordata.tasks.requests.get")
    def test_verifying_deadline_reconciles_5_0_5_success_before_failing(self, mock_get, settings):
        settings.FOTA_TIMEOUT_VERIFYING_SECONDS = 60
        ep = EndpointFactory(endpoint="urn:f1:verify-ok", binding_mode="U")
        fw_update = _advance(ep, "v1.4.0", FirmwareUpdate.Status.VERIFYING)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )

        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = _obj5_response(state=0, result=1)

        assert sweep_fota_deadlines() == 0
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED

    @patch("sensordata.tasks.requests.get")
    def test_updating_deadline_reconciles_object3_and_skips_second_read_if_unreachable(
        self, mock_get, settings
    ):
        settings.FOTA_TIMEOUT_UPDATING_SECONDS = 60
        ep_ok = EndpointFactory(endpoint="urn:f1:upd-ok", binding_mode="U")
        fw_ok = _advance(ep_ok, "v1.4.1", FirmwareUpdate.Status.UPDATING)
        FirmwareUpdate.objects.filter(pk=fw_ok.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = _obj3_response("v1.4.1")
        assert sweep_fota_deadlines() == 0
        fw_ok.refresh_from_db()
        assert fw_ok.status == FirmwareUpdate.Status.VERIFYING

        mock_get.reset_mock()
        ep_down = EndpointFactory(endpoint="urn:f1:upd-down", binding_mode="U")
        fw_down = _advance(ep_down, "v1.4.2", FirmwareUpdate.Status.UPDATING)
        FirmwareUpdate.objects.filter(pk=fw_down.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )
        mock_get.return_value.status_code = 503
        mock_get.return_value.text = "sleeping"
        assert sweep_fota_deadlines() == 1
        # Only one read (/3); second read (/5) skipped because the endpoint is unreachable.
        assert mock_get.call_count == 1
        fw_down.refresh_from_db()
        assert fw_down.status == FirmwareUpdate.Status.FAILED

    @patch("sensordata.fota._schedule_dispatch")
    @patch("sensordata.tasks.requests.get")
    def test_deadline_does_not_requeue_ambiguous_execute_before_failing(
        self, mock_get, mock_dispatch, settings
    ):
        settings.FOTA_TIMEOUT_DOWNLOADED_SECONDS = 60
        ep = EndpointFactory(endpoint="urn:f1:amb-exec", binding_mode="U")
        fw_update = _advance(ep, "v1.4.3", FirmwareUpdate.Status.DOWNLOADED)
        exec_op = fw_update.execute_operation
        exec_op.status = EndpointOperation.Status.AMBIGUOUS
        exec_op.save(update_fields=["status"])
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )

        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = _obj5_response(state=2, result=0)

        assert sweep_fota_deadlines() == 1
        mock_dispatch.assert_not_called()
        fw_update.refresh_from_db()
        exec_op.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert exec_op.status == EndpointOperation.Status.CANCELLED

    def test_unchanged_object5_report_does_not_reset_deadline_timestamp(self):
        ep = EndpointFactory(endpoint="urn:f1:no-bump", binding_mode="U")
        fw_update = _advance(ep, "v1.5.0", FirmwareUpdate.Status.DOWNLOADING)
        stale_ts = timezone.now() - timedelta(minutes=30)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(timestamp_updated=stale_ts)

        on_object5_report(ep, {3: "1", 5: "0"})
        fw_update.refresh_from_db()
        assert fw_update.timestamp_updated == stale_ts

    @patch("sensordata.tasks.requests.get")
    def test_stalled_downloading_past_deadline_fails_even_when_device_answers_downloading(
        self, mock_get, settings
    ):
        settings.FOTA_TIMEOUT_DOWNLOADING_SECONDS = 60
        ep = EndpointFactory(endpoint="urn:f1:stall-dl", binding_mode="U")
        fw_update = _advance(ep, "v1.5.1", FirmwareUpdate.Status.DOWNLOADING)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(
            timestamp_updated=timezone.now() - timedelta(seconds=120)
        )

        # Device is reachable, but GET /5 confirms it is still stalled in state=1 (DOWNLOADING).
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = _obj5_response(state=1, result=0)

        assert sweep_fota_deadlines() == 1
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert (
            fw_update.failure_reason == "Update timed out in DOWNLOADING after 60s without progress"
        )
        assert fw_update.completed_at is not None


@pytest.mark.django_db(transaction=True)
class TestFotaReconciliationAndDispatchF2F3F4:
    @pytest.fixture(autouse=True)
    def load_models(self):
        call_command("sync_lwm2m_models")

    @patch("sensordata.ingest.read_firmware_object.delay")
    @patch("sensordata.ingest.read_device_object.delay")
    def test_f2_registration_update_reads_object5_for_active_non_pending_update(
        self, mock_read_dev, mock_read_fw
    ):
        ep = EndpointFactory(
            endpoint="urn:f2:lost-dl",
            binding_mode="UQ",
            registered=True,
            device_object_read_at=timezone.now(),
        )
        _advance(ep, "v2.0.0", FirmwareUpdate.Status.DOWNLOADING)

        record_registration_event(ep.endpoint, "updated", timezone.now())
        mock_read_fw.assert_called_once_with(ep.endpoint)
        mock_read_dev.assert_not_called()

    @patch("sensordata.ingest.read_firmware_object.delay")
    @patch("sensordata.ingest.read_device_object.delay")
    def test_f4_registration_update_retries_object3_while_updating_or_verifying(
        self, mock_read_dev, mock_read_fw
    ):
        ep = EndpointFactory(endpoint="urn:f4:retry3", binding_mode="UQ", registered=True)
        fw_update = _advance(ep, "v2.1.0", FirmwareUpdate.Status.UPDATING)

        t1 = timezone.now()
        record_registration_event(ep.endpoint, "updated", t1)
        mock_read_dev.assert_called_once_with(ep.endpoint)
        mock_read_fw.assert_called_once_with(ep.endpoint)

        mock_read_dev.reset_mock()
        mock_read_fw.reset_mock()
        on_device_firmware_version(ep, "v2.1.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.VERIFYING

        record_registration_event(ep.endpoint, "updated", t1 + timedelta(seconds=10))
        mock_read_dev.assert_called_once_with(ep.endpoint)
        mock_read_fw.assert_called_once_with(ep.endpoint)

    @patch("sensordata.ingest.process_pending_operations.delay")
    def test_f3_send_from_queue_mode_endpoint_dispatches_queued_ops(self, mock_dispatch):
        qm_ep = EndpointFactory(endpoint="urn:f3:qm", binding_mode="UQ", registered=True)
        normal_ep = EndpointFactory(endpoint="urn:f3:u", binding_mode="U", registered=True)
        rt = ResourceType.objects.get(object_id=3, resource_id=14)
        EndpointOperation.objects.create(
            endpoint=qm_ep, resource_type=rt, operation_type="write", str_value="+02:00"
        )
        EndpointOperation.objects.create(
            endpoint=normal_ep, resource_type=rt, operation_type="write", str_value="+02:00"
        )

        payload = [
            {
                "null": {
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
        ]
        ingest_timestamped(qm_ep.endpoint, payload, source=Source.DEVICE)
        mock_dispatch.assert_called_once_with(qm_ep.endpoint)

        mock_dispatch.reset_mock()
        ingest_timestamped(normal_ep.endpoint, payload, source=Source.DEVICE)
        mock_dispatch.assert_not_called()

        # Non-FOTA AMBIGUOUS ops must not trigger useless dispatches on every Send.
        amb_ep = EndpointFactory(endpoint="urn:f3:amb-nonfota", binding_mode="UQ", registered=True)
        reboot_rt = ResourceType.objects.get(object_id=3, resource_id=4)
        EndpointOperation.objects.create(
            endpoint=amb_ep,
            resource_type=reboot_rt,
            operation_type="execute",
            status=EndpointOperation.Status.AMBIGUOUS,
        )
        mock_dispatch.reset_mock()
        ingest_timestamped(amb_ep.endpoint, payload, source=Source.DEVICE)
        mock_dispatch.assert_not_called()

    def test_short_queue_mode_awake_refreshes_last_seen_within_5s(self, settings):
        settings.QUEUE_MODE_AWAKE_SECONDS = 2
        ep = EndpointFactory(
            endpoint="urn:f3:short-awake",
            binding_mode="UQ",
            registered=True,
            last_seen_at=timezone.now() - timedelta(seconds=1),
        )
        before = ep.last_seen_at
        payload = [
            {
                "null": {
                    "nodes": {
                        "/3303/0/5700": {
                            "kind": "singleResource",
                            "id": 5700,
                            "type": "FLOAT",
                            "value": "22.0",
                        }
                    }
                }
            }
        ]
        ingest_timestamped(ep.endpoint, payload, source=Source.DEVICE)
        ep.refresh_from_db()
        assert ep.last_seen_at > before


@pytest.mark.django_db(transaction=True)
class TestFotaVerificationAndAwakeF5F7:
    @pytest.fixture(autouse=True)
    def load_models(self):
        call_command("sync_lwm2m_models")

    @patch("sensordata.fota._schedule_device_read")
    def test_f5_stale_5_0_5_success_ignored_in_uri_sent_and_pre_execute_downloaded(
        self, mock_read_dev
    ):
        ep_uri = EndpointFactory(endpoint="urn:f5:stale-uri")
        fw_uri = _advance(ep_uri, "v2.9.1", FirmwareUpdate.Status.URI_SENT)
        on_object5_report(ep_uri, {3: "0", 5: "1"})
        fw_uri.refresh_from_db()
        assert fw_uri.status == FirmwareUpdate.Status.URI_SENT
        assert fw_uri.result == FirmwareUpdate.Result.RESULT_DEFAULT
        mock_read_dev.assert_not_called()

        ep_dl = EndpointFactory(endpoint="urn:f5:stale-dl")
        fw_dl = _advance(ep_dl, "v2.9.2", FirmwareUpdate.Status.DOWNLOADED)
        # execute_operation is still QUEUED (not dispatched yet) -> stale 5/0/5=1 ignored.
        on_object5_report(ep_dl, {3: "2", 5: "1"})
        fw_dl.refresh_from_db()
        assert fw_dl.status == FirmwareUpdate.Status.DOWNLOADED
        assert fw_dl.result == FirmwareUpdate.Result.RESULT_DEFAULT
        mock_read_dev.assert_not_called()

    @patch("sensordata.fota._schedule_device_read")
    def test_f5_5_0_5_before_3_0_3_triggers_device_read_then_succeeds(self, mock_read_dev):
        ep = EndpointFactory(endpoint="urn:f5:race")
        fw_update = _advance(ep, "v3.0.0", FirmwareUpdate.Status.UPDATING)

        on_object5_report(ep, {3: "0", 5: "1"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.UPDATING
        assert fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE
        mock_read_dev.assert_called_once_with(ep.endpoint)

        # Late out-of-order 5/0/3=3 or 5/0/5=0 must not erase result=1 or state=0.
        on_object5_report(ep, {3: "3", 5: "0"})
        on_object5_report(ep, {3: "0", 5: "0"})
        fw_update.refresh_from_db()
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE
        assert fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS

        on_device_firmware_version(ep, "v3.0.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED
        assert fw_update.state == FirmwareUpdate.State.STATE_IDLE
        assert fw_update.completed_at is not None

    def test_f5_revert_during_verifying_marks_failed(self):
        ep = EndpointFactory(endpoint="urn:f5:revert-verifying")
        fw_update = _advance(ep, "v3.1.0", FirmwareUpdate.Status.VERIFYING)

        on_device_firmware_version(ep, "v3.0.0", from_registration_read=True)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert "rollback" in fw_update.failure_reason.lower()
        assert "reverted" in fw_update.failure_reason.lower()
        assert "3.1.0" in fw_update.failure_reason
        assert "3.0.0" in fw_update.failure_reason
        assert fw_update.completed_at is not None

    def test_f5_object5_error_during_verifying_records_rollback_failure_reason(self):
        ep = EndpointFactory(endpoint="urn:f5:rollback-obj5-verifying")
        fw_rt = ResourceType.objects.get(object_id=3, resource_id=3)
        Resource.objects.create(
            endpoint=ep,
            resource_type=fw_rt,
            str_value="1.0.0",
            timestamp_created=timezone.now() - timedelta(minutes=5),
        )
        fw_update = _advance(ep, "2.0.0", FirmwareUpdate.Status.VERIFYING)

        on_object5_report(ep, {3: "0", 5: "8"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert fw_update.result == FirmwareUpdate.Result.RESULT_UPDATE_FAILED
        assert "rollback" in fw_update.failure_reason.lower()
        assert "2.0.0" in fw_update.failure_reason
        assert "1.0.0" in fw_update.failure_reason
        assert "8" in fw_update.failure_reason
        assert "UPDATE FAILED" in fw_update.failure_reason
        assert fw_update.completed_at is not None

    @patch("sensordata.fota.log_audit")
    def test_f5_revert_after_succeeded_emits_audit_warning(self, mock_audit):
        ep = EndpointFactory(endpoint="urn:f5:post-revert")
        fw_rt = ResourceType.objects.get(object_id=3, resource_id=3)
        Resource.objects.create(
            endpoint=ep,
            resource_type=fw_rt,
            str_value="v1.0.0",
            timestamp_created=timezone.now() - timedelta(minutes=10),
        )
        fw_update = _advance(ep, "v2.0.0", FirmwareUpdate.Status.VERIFYING)
        on_object5_report(ep, {3: "0", 5: "1"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED
        mock_audit.reset_mock()

        # Flashing a newer version does NOT trigger a revert warning.
        on_device_firmware_version(ep, "v2.1.0", from_registration_read=True)
        assert not any(
            call.args[0] == "fota.reverted_after_success" for call in mock_audit.call_args_list
        )

        # Returning to the pre-update version v1.0.0 logs a revert warning.
        on_device_firmware_version(ep, "v1.0.0", from_registration_read=True)
        assert any(
            call.args[0] == "fota.reverted_after_success" for call in mock_audit.call_args_list
        )

    def test_f7_configurable_queue_mode_awake_seconds(self, settings):
        settings.QUEUE_MODE_AWAKE_SECONDS = 10
        now = timezone.now()
        ep = EndpointFactory(
            endpoint="urn:f7:awake10",
            registered=True,
            binding_mode="UQ",
            lifetime=3600,
            last_registration_event_at=now - timedelta(seconds=15),
            last_seen_at=now - timedelta(seconds=15),
        )
        assert services.reachability(ep, now=now) == services.Reachability.SLEEPING

        annotated = (
            Endpoint.objects.filter(pk=ep.pk)
            .annotate(fleet_state=services._fleet_state_expression(now))
            .get()
        )
        assert annotated.fleet_state == services.Reachability.SLEEPING.value

        settings.QUEUE_MODE_AWAKE_SECONDS = 20
        assert services.reachability(ep, now=now) == services.Reachability.ONLINE
