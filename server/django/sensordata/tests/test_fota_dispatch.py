#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
import requests as req_lib
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from sensordata.actors import Actor
from sensordata.factories import (
    EndpointFactory,
    FirmwareFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.fota import (
    URI_WRITE_MAX_SECONDS,
    cancel_firmware_update,
    on_object5_report,
    on_operation_confirmed,
    reconcile_object5_from_read,
    start_firmware_update,
)
from sensordata.ingest import record_registration_event
from sensordata.models import EndpointOperation, FirmwareUpdate, Resource, SiteMembership
from sensordata.tasks import (
    STALE_SENDING_SECONDS,
    process_pending_operations,
    read_device_object,
    read_firmware_object,
    send_operation,
)


def _obj_read_response(obj_id: int, resources: list[dict]) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "status": "CONTENT",
        "code": "2.05",
        "content": {
            "kind": "obj",
            "id": obj_id,
            "instances": [{"kind": "instance", "id": 0, "resources": resources}],
        },
    }
    return resp


def _obj5_read_response(state: int, result: int = 0) -> MagicMock:
    return _obj_read_response(
        5,
        [
            {"kind": "singleResource", "id": 3, "type": "INTEGER", "value": str(state)},
            {"kind": "singleResource", "id": 5, "type": "INTEGER", "value": str(result)},
        ],
    )


def _obj3_version_response(version: str) -> MagicMock:
    return _obj_read_response(
        3,
        [{"kind": "singleResource", "id": 3, "type": "STRING", "value": version}],
    )


def _start_downloaded_update(ep, fw) -> FirmwareUpdate:
    fw_update = start_firmware_update(ep, fw)
    fw_update.send_uri_operation.status = EndpointOperation.Status.CONFIRMED
    fw_update.send_uri_operation.save(update_fields=["status"])
    on_operation_confirmed(fw_update.send_uri_operation)
    on_object5_report(ep, {3: "2"})
    fw_update.refresh_from_db()
    return fw_update


def _login_site_admin(client, site, username: str):
    user = UserFactory(username=username)
    SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.ADMIN)
    client.force_login(user)
    return user


def _abort_writes(ep):
    return EndpointOperation.objects.filter(
        endpoint=ep, resource_type__object_id=5, resource_type__resource_id=1, str_value=""
    )


@pytest.mark.django_db
class TestCancelAbortsDownload:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("sync_lwm2m_models")

    @pytest.fixture
    def ep(self):
        return EndpointFactory(endpoint="urn:fota:abort", binding_mode="UQ", registered=True)

    def update_in(self, ep, status, *, write=None, execute=None) -> FirmwareUpdate:
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v1.0.0"))
        if write:
            EndpointOperation.objects.filter(pk=fw_update.send_uri_operation_id).update(**write)
        if status != "PENDING":
            on_operation_confirmed(fw_update.send_uri_operation)
            if status != "URI_SENT":
                on_object5_report(ep, {3: "1" if status == "DOWNLOADING" else "2"})
        fw_update.refresh_from_db()
        if execute:
            EndpointOperation.objects.filter(pk=fw_update.execute_operation_id).update(**execute)
        FirmwareUpdate.objects.filter(pk=fw_update.pk).update(status=status)
        fw_update.refresh_from_db()
        return fw_update

    @pytest.mark.parametrize(
        ("status", "write", "execute", "aborts"),
        [
            ("PENDING", {}, {}, False),
            ("PENDING", {"last_attempt": timezone.now()}, {}, False),  # deferred with 404 or 503
            ("PENDING", {"transmit_counter": 1}, {}, True),
            ("PENDING", {"status": "SENDING"}, {}, True),
            ("PENDING", {"status": "AMBIGUOUS"}, {}, True),
            ("URI_SENT", {}, {}, True),
            ("DOWNLOADING", {}, {}, True),
            ("DOWNLOADED", {}, {}, True),
            ("DOWNLOADED", {}, {"status": "SENDING"}, False),
            ("DOWNLOADED", {}, {"status": "AMBIGUOUS"}, False),
            ("UPDATING", {}, {}, False),
            ("VERIFYING", {}, {}, False),
        ],
    )
    def test_abort_write_depends_on_what_the_device_received(
        self, ep, status, write, execute, aborts
    ):
        fw_update = self.update_in(ep, status, write=write, execute=execute)
        user = UserFactory()
        cancel_firmware_update(fw_update, actor=Actor(user=user, label="user:op"))

        assert _abort_writes(ep).count() == aborts
        for op in _abort_writes(ep):
            assert op.status == EndpointOperation.Status.QUEUED
            assert (op.actor, op.created_by) == ("user:op", user)

    def test_abort_write_waits_for_a_uri_write_in_flight(
        self, ep, django_capture_on_commit_callbacks
    ):
        fw_update = self.update_in(
            ep, "PENDING", write={"status": "SENDING", "last_attempt": timezone.now()}
        )
        with (
            patch("sensordata.tasks.reconcile_observations.delay"),
            patch("sensordata.tasks.send_operation.apply_async") as later,
            django_capture_on_commit_callbacks(execute=True),
        ):
            cancel_firmware_update(fw_update)
        abort = _abort_writes(ep).get()
        later.assert_called_once_with((abort.pk,), countdown=URI_WRITE_MAX_SECONDS)

        with patch("sensordata.tasks.requests.put") as put:
            put.return_value.status_code = 200
            send_operation(abort.pk)
            put.assert_not_called()
            EndpointOperation.objects.filter(pk=fw_update.send_uri_operation_id).update(
                last_attempt=timezone.now() - timedelta(seconds=URI_WRITE_MAX_SECONDS)
            )
            with patch("sensordata.tasks.reconcile_observations.delay"):
                send_operation(abort.pk)
            assert put.call_args.kwargs["json"]["value"] == ""

    @pytest.mark.parametrize("abort_status", [200, 502])
    def test_new_update_waits_for_the_abort_write(self, ep, abort_status):
        cancel_firmware_update(self.update_in(ep, "DOWNLOADED"))
        abort = _abort_writes(ep).get()
        new = start_firmware_update(ep, FirmwareFactory(version="v2.0.0"))

        with (
            patch("sensordata.tasks.requests.put") as put,
            patch("sensordata.tasks.reconcile_observations.delay") as reconcile,
        ):
            send_operation(new.send_uri_operation_id)
            put.assert_not_called()

            # The device still holds the cancelled image
            on_object5_report(ep, {3: "2", 5: "0"})
            reconcile_object5_from_read(ep, {3: "2", 5: "0"})
            new.refresh_from_db()
            assert new.status == FirmwareUpdate.Status.PENDING
            assert new.execute_operation is None

            put.return_value.status_code = abort_status
            put.return_value.json.return_value = {"code": "4.05"}
            send_operation(abort.pk)
            reconcile.assert_called_once_with(ep.endpoint)

            put.return_value.status_code = 200
            send_operation(new.send_uri_operation_id)
        values = [call.kwargs["json"]["value"] for call in put.call_args_list]
        assert values == ["", new.firmware.get_package_uri()]
        new.refresh_from_db()
        assert new.status == FirmwareUpdate.Status.URI_SENT

    def test_abort_write_timeouts_end_in_failed(self, ep):
        cancel_firmware_update(self.update_in(ep, "DOWNLOADING"))
        abort = _abort_writes(ep).get()
        seen = []
        with (
            patch("sensordata.tasks.requests.put", side_effect=req_lib.Timeout),
            patch("sensordata.tasks.reconcile_observations.delay") as reconcile,
        ):
            for _ in range(3):
                reconcile.assert_not_called()
                send_operation(abort.pk)
                abort.refresh_from_db()
                seen.append(abort.status)
            reconcile.assert_called_once_with(ep.endpoint)
        assert seen == ["QUEUED", "QUEUED", "FAILED"]

    def test_abort_write_of_a_crashed_worker_is_sent_again(self, ep):
        cancel_firmware_update(self.update_in(ep, "DOWNLOADING"))
        _abort_writes(ep).update(
            status="SENDING",
            last_attempt=timezone.now() - timedelta(seconds=STALE_SENDING_SECONDS + 1),
        )
        with patch("sensordata.tasks.send_operation.delay") as send:
            process_pending_operations(ep.endpoint)
        send.assert_called_once_with(_abort_writes(ep).get().pk)


@pytest.mark.django_db
class TestFotaDispatchAndReliability:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("sync_lwm2m_models")

    def test_api_firmware_creation_schedules_process_pending_operations_on_commit(
        self, client, admin_user, django_capture_on_commit_callbacks
    ):
        client.force_login(admin_user)
        ep = EndpointFactory(endpoint="urn:fota:api-dispatch")
        binary = SimpleUploadedFile("fw.bin", b"\x01\x02\x03\x04")

        with (
            patch("sensordata.tasks.process_pending_operations.delay") as mock_delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = client.post(
                reverse("endpoint-firmware", kwargs={"endpoint_id": ep.endpoint}),
                {"version": "v9.0.0", "binary": binary},
            )
            assert resp.status_code == 201

        mock_delay.assert_called_once_with(ep.endpoint)

    def test_atomic_claim_prevents_double_send(self):
        ep = EndpointFactory(endpoint="urn:fota:claim")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.0.0"))
        op = fw_update.send_uri_operation
        op.status = EndpointOperation.Status.SENDING
        op.save(update_fields=["status"])

        with patch("sensordata.tasks.requests.put") as mock_put:
            send_operation(op.id)
            mock_put.assert_not_called()

    def test_404_and_503_keep_queued_without_incrementing_retries(self):
        ep = EndpointFactory(endpoint="urn:fota:offline")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.1.0"))
        op = fw_update.send_uri_operation

        for code in (404, 503, 404, 503):
            with patch("sensordata.tasks.requests.put") as mock_put:
                mock_put.return_value.status_code = code
                send_operation(op.id)
            op.refresh_from_db()
            assert op.status == EndpointOperation.Status.QUEUED
            assert op.transmit_counter == 0

        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.PENDING

    def test_502_device_rejection_fails_immediately_without_fabricating_device_result(self):
        ep = EndpointFactory(endpoint="urn:fota:502")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.2.0"))
        op = fw_update.send_uri_operation

        with patch("sensordata.tasks.requests.put") as mock_put:
            mock_put.return_value.status_code = 502
            mock_put.return_value.json.return_value = {"code": "4.05"}
            send_operation(op.id)

        op.refresh_from_db()
        fw_update.refresh_from_db()
        assert op.status == EndpointOperation.Status.FAILED
        assert fw_update.status == FirmwareUpdate.Status.FAILED
        assert "4.05" in fw_update.failure_reason
        assert fw_update.result == FirmwareUpdate.Result.RESULT_DEFAULT

    def test_504_on_execute_marks_ambiguous_without_retry_and_reconciles_on_reboot_read(self):
        ep = EndpointFactory(endpoint="urn:fota:504-exec")
        fw_update = _start_downloaded_update(ep, FirmwareFactory(version="v4.3.0"))
        exec_op = fw_update.execute_operation

        # 504 on POST /5/0/2 -> AMBIGUOUS, triggers /5 read (which fails while rebooting)
        with (
            patch("sensordata.tasks.requests.post") as mock_post,
            patch("sensordata.tasks.read_firmware_object.delay") as mock_read5,
        ):
            mock_post.return_value.status_code = 504
            send_operation(exec_op.id)

        exec_op.refresh_from_db()
        fw_update.refresh_from_db()
        assert exec_op.status == EndpointOperation.Status.AMBIGUOUS
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        mock_read5.assert_called_once_with(ep.endpoint)

        # Calling process_pending_operations must NOT blindly re-send the AMBIGUOUS execute
        with (
            patch("sensordata.tasks.send_operation.delay") as mock_send,
            patch("sensordata.tasks.read_firmware_object.delay") as mock_read5,
        ):
            process_pending_operations(ep.endpoint)
            mock_send.assert_not_called()
            mock_read5.assert_called_once_with(ep.endpoint)

        # Device finishes rebooting and /3 registration read reports new version -> VERIFYING
        with patch("sensordata.tasks.requests.get", return_value=_obj3_version_response("v4.3.0")):
            read_device_object(ep.endpoint)

        fw_update.refresh_from_db()
        exec_op.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.VERIFYING
        assert exec_op.status == EndpointOperation.Status.CONFIRMED

        # Device confirms MCUboot image and reports 5/0/5=1 -> SUCCEEDED
        on_object5_report(ep, {3: "0", 5: "1"})
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.SUCCEEDED

    @pytest.mark.parametrize("ambiguous", [False, True])
    @pytest.mark.parametrize(
        ("event", "seconds", "state", "version", "expected"),
        [
            (None, 0, None, "v1.0.0", "active"),
            ("registered", -1, None, "v1.0.0", "active"),
            ("updated", 1, "3", "v1.0.0", "active"),
            ("updated", 1, "3", "v2.0.0", "VERIFYING"),
            ("registered", 1, None, "v2.0.0", "VERIFYING"),
            ("registered", 1, None, "v1.0.0", "FAILED"),
            ("updated", 1, "0", "v1.0.0", "FAILED"),
        ],
    )
    def test_version_mismatch_fails_only_after_reboot(
        self, event, seconds, state, version, expected, ambiguous
    ):
        ep = EndpointFactory(endpoint="urn:fota:reboot", registered=True)
        fw_update = _start_downloaded_update(ep, FirmwareFactory(version="v2.0.0"))
        with (
            patch("sensordata.tasks.requests.post") as mock_post,
            patch("sensordata.tasks.read_firmware_object.delay"),
        ):
            mock_post.return_value.status_code = 504 if ambiguous else 200
            send_operation(fw_update.execute_operation_id)
        fw_update.refresh_from_db()
        before = fw_update.status

        if event:
            sent = fw_update.execute_operation.last_attempt
            record_registration_event(ep.endpoint, event, sent + timedelta(seconds=seconds))
        if state:
            on_object5_report(ep, {3: state})
            fw_update.refresh_from_db()
            before = fw_update.status
        with patch("sensordata.tasks.requests.get", return_value=_obj3_version_response(version)):
            read_device_object(ep.endpoint)

        fw_update.refresh_from_db()
        assert fw_update.status == (before if expected == "active" else expected)
        assert fw_update.is_active is (expected != "FAILED")

    def test_reboot_during_the_version_read_does_not_fail_the_update(self):
        ep = EndpointFactory(endpoint="urn:fota:reboot-race", registered=True)
        fw_update = _start_downloaded_update(ep, FirmwareFactory(version="v2.0.0"))
        with patch("sensordata.tasks.requests.post") as mock_post:
            mock_post.return_value.status_code = 200
            send_operation(fw_update.execute_operation_id)

        def reboot_while_reading(*args, **kwargs):
            record_registration_event(ep.endpoint, "registered", timezone.now())
            return _obj3_version_response("v1.0.0")

        with patch("sensordata.tasks.requests.get", side_effect=reboot_while_reading):
            read_device_object(ep.endpoint)
        fw_update.refresh_from_db()
        assert fw_update.status == FirmwareUpdate.Status.UPDATING

    def test_504_on_package_uri_write_reconciles_via_object5_read(
        self, django_capture_on_commit_callbacks
    ):
        ep = EndpointFactory(endpoint="urn:fota:504-uri")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.4.0"))
        op = fw_update.send_uri_operation

        # 504 on PUT /5/0/1 -> AMBIGUOUS
        with (
            patch("sensordata.tasks.requests.put") as mock_put,
            patch("sensordata.tasks.read_firmware_object.delay") as mock_read5,
        ):
            mock_put.return_value.status_code = 504
            send_operation(op.id)
        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.AMBIGUOUS
        assert op.failure_reason != ""
        mock_read5.assert_called_once_with(ep.endpoint)

        # Case A: GET /5 shows 5/0/3=0 (IDLE) -> re-queues 5/0/1 and clears failure_reason
        with (
            patch("sensordata.tasks.requests.get", return_value=_obj5_read_response(state=0)),
            patch("sensordata.tasks.process_pending_operations.delay") as mock_proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            read_firmware_object(ep.endpoint)
        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.QUEUED
        assert op.failure_reason == ""
        mock_proc.assert_called_once_with(ep.endpoint)

        # Case B: Next 504, but GET /5 shows 5/0/3=1 -> confirms op and clears failure_reason
        op.status = EndpointOperation.Status.AMBIGUOUS
        op.failure_reason = "Device did not respond within timeout (HTTP 504)"
        op.save(update_fields=["status", "failure_reason"])
        with (
            patch("sensordata.tasks.requests.get", return_value=_obj5_read_response(state=1)),
            patch("sensordata.tasks.process_pending_operations.delay") as mock_proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            read_firmware_object(ep.endpoint)
        op.refresh_from_db()
        fw_update.refresh_from_db()
        assert op.status == EndpointOperation.Status.CONFIRMED
        assert op.failure_reason == ""
        assert fw_update.status == FirmwareUpdate.Status.DOWNLOADING
        mock_proc.assert_not_called()

    def test_stale_sending_recovery_marks_fota_op_ambiguous(self):
        ep = EndpointFactory(endpoint="urn:fota:stale-sending")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.5.0"))
        op = fw_update.send_uri_operation
        op.status = EndpointOperation.Status.SENDING
        op.coap_code = "5.00"
        op.duration_ms = 123.45
        op.last_attempt = timezone.now() - timedelta(seconds=STALE_SENDING_SECONDS + 10)
        op.save(update_fields=["status", "coap_code", "duration_ms", "last_attempt"])

        with (
            patch("sensordata.tasks.send_operation.delay") as mock_send,
            patch("sensordata.tasks.read_firmware_object.delay") as mock_read5,
        ):
            process_pending_operations(ep.endpoint)

        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.AMBIGUOUS
        assert op.transmit_counter == 1
        assert op.coap_code == ""
        assert op.duration_ms is None
        assert "stale" in op.failure_reason.lower()
        mock_send.assert_not_called()
        mock_read5.assert_called_once_with(ep.endpoint)

    def test_normal_write_timeout_final_failure_reports_timeout_reason(self):
        ep = EndpointFactory(endpoint="urn:fota:write-timeout")
        from sensordata.models import ResourceType

        rt = ResourceType.objects.get(object_id=3, resource_id=14)
        op_req = EndpointOperation.objects.create(
            endpoint=ep, resource_type=rt, str_value="+02:00", operation_type="write"
        )
        with patch("sensordata.tasks.requests.put", side_effect=req_lib.Timeout):
            for _ in range(3):
                send_operation(op_req.id)
        op_req.refresh_from_db()
        assert op_req.status == EndpointOperation.Status.FAILED
        assert "timed out after 3 attempts (request timed out)" in op_req.failure_reason

        op_504 = EndpointOperation.objects.create(
            endpoint=ep, resource_type=rt, str_value="+02:00", operation_type="write"
        )
        with patch("sensordata.tasks.requests.put") as mock_put:
            mock_put.return_value.status_code = 504
            for _ in range(3):
                send_operation(op_504.id)
        op_504.refresh_from_db()
        assert op_504.status == EndpointOperation.Status.FAILED
        assert "timed out after 3 attempts (last HTTP 504)" in op_504.failure_reason

    def test_atomic_ingest_rolls_back_on_mid_batch_error(self, leshan_client):
        ep = EndpointFactory(endpoint="urn:fota:atomic")
        # First node is valid (3303/0/5700 FLOAT), second has mismatched type (STRING for FLOAT)
        payload = {
            "ep": ep.endpoint,
            "val": [
                {
                    "null": {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "21.5",
                            },
                            "/3304/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "STRING",
                                "value": "invalid-for-float",
                            },
                        }
                    }
                }
            ],
        }
        resp = leshan_client.post(
            reverse("post-timestamped-resource"),
            payload,
            content_type="application/json",
        )
        assert resp.status_code == 400
        assert Resource.objects.filter(endpoint=ep).count() == 0

    def test_mid_send_cancel_is_not_overwritten_by_in_flight_response(self):
        ep = EndpointFactory(endpoint="urn:fota:mid-cancel")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.6.0"))
        op = fw_update.send_uri_operation

        def cancel_while_in_flight(*args, **kwargs):
            EndpointOperation.objects.filter(pk=op.pk).update(
                status=EndpointOperation.Status.CANCELLED
            )
            resp = MagicMock()
            resp.status_code = 500
            return resp

        with patch("sensordata.tasks.requests.put", side_effect=cancel_while_in_flight):
            send_operation(op.id)

        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.CANCELLED

    def test_client_timeout_on_execute_marks_ambiguous_and_reconciles_when_still_downloaded(
        self, django_capture_on_commit_callbacks
    ):
        ep = EndpointFactory(endpoint="urn:fota:client-timeout")
        fw_update = _start_downloaded_update(ep, FirmwareFactory(version="v4.7.0"))
        exec_op = fw_update.execute_operation

        with (
            patch("sensordata.tasks.requests.post", side_effect=req_lib.ReadTimeout("timed out")),
            patch("sensordata.tasks.read_firmware_object.delay") as mock_read5,
        ):
            send_operation(exec_op.id)

        exec_op.refresh_from_db()
        assert exec_op.status == EndpointOperation.Status.AMBIGUOUS
        mock_read5.assert_called_once_with(ep.endpoint)

        # GET /5 confirms device is still DOWNLOADED with result=0 -> safe to re-queue
        with (
            patch("sensordata.tasks.requests.get", return_value=_obj5_read_response(state=2)),
            patch("sensordata.tasks.process_pending_operations.delay") as mock_proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            read_firmware_object(ep.endpoint)

        exec_op.refresh_from_db()
        assert exec_op.status == EndpointOperation.Status.QUEUED
        mock_proc.assert_called_once_with(ep.endpoint)

    def test_partial_object5_read_omitting_state_or_result_does_not_requeue_ambiguous_op(
        self, django_capture_on_commit_callbacks
    ):
        ep = EndpointFactory(endpoint="urn:fota:partial-read")
        fw_update = start_firmware_update(ep, FirmwareFactory(version="v4.8.0"))
        uri_op = fw_update.send_uri_operation
        uri_op.status = EndpointOperation.Status.AMBIGUOUS
        uri_op.save(update_fields=["status"])

        # Partial read omitting key 3 must NOT re-queue send_uri_operation
        with (
            patch("sensordata.tasks.process_pending_operations.delay") as mock_proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            reconcile_object5_from_read(ep, {5: "0"})
        uri_op.refresh_from_db()
        assert uri_op.status == EndpointOperation.Status.AMBIGUOUS
        mock_proc.assert_not_called()

        # Advance to DOWNLOADED with an AMBIGUOUS execute_operation
        uri_op.status = EndpointOperation.Status.CONFIRMED
        uri_op.save(update_fields=["status"])
        on_operation_confirmed(uri_op)
        on_object5_report(ep, {3: "2", 5: "0"})
        fw_update.refresh_from_db()
        exec_op = fw_update.execute_operation
        exec_op.status = EndpointOperation.Status.AMBIGUOUS
        exec_op.save(update_fields=["status"])

        # Partial read omitting key 5 (only key 3) or omitting key 3 (only key 5) must NOT re-queue
        for partial in ({3: "2"}, {5: "0"}):
            with (
                patch("sensordata.tasks.process_pending_operations.delay") as mock_proc,
                django_capture_on_commit_callbacks(execute=True),
            ):
                reconcile_object5_from_read(ep, partial)
            exec_op.refresh_from_db()
            assert exec_op.status == EndpointOperation.Status.AMBIGUOUS
            mock_proc.assert_not_called()

    def test_fleet_creation_schedules_process_pending_operations_on_commit(
        self, client, django_capture_on_commit_callbacks
    ):
        site = SiteFactory(name="Dispatch Site")
        _login_site_admin(client, site, "fleet_dispatch_user")
        ep = EndpointFactory(endpoint="urn:fota:fleet-dispatch", site=site)
        fw = FirmwareFactory(version="v9.1.0")

        with (
            patch("sensordata.tasks.process_pending_operations.delay") as mock_delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = client.post(
                reverse("fleet:update-start"),
                {"endpoint": ep.endpoint, "firmware": fw.version},
            )
            assert resp.status_code == 302

        mock_delay.assert_called_once_with(ep.endpoint)

    def test_admin_creation_schedules_dispatch_and_handles_validation_error(
        self, client, django_capture_on_commit_callbacks
    ):
        admin_user = UserFactory(username="fota_admin", is_staff=True, is_superuser=True)
        ep = EndpointFactory(endpoint="urn:fota:admin-dispatch")
        fw = FirmwareFactory(version="v9.2.0")
        client.force_login(admin_user)

        with (
            patch("sensordata.tasks.process_pending_operations.delay") as mock_delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = client.post(
                reverse("admin:sensordata_firmwareupdate_add"),
                {"endpoint": ep.pk, "firmware": fw.id},
            )
            assert resp.status_code == 302

        mock_delay.assert_called_once_with(ep.endpoint)

        # Simulate a race where form validation passes for a new endpoint,
        # but start_firmware_update raises ValidationError in save_model.
        ep2 = EndpointFactory(endpoint="urn:fota:admin-race")
        with patch(
            "sensordata.admin.start_firmware_update",
            side_effect=ValidationError("An active update with this endpoint already exists."),
        ):
            resp = client.post(
                reverse("admin:sensordata_firmwareupdate_add"),
                {"endpoint": ep2.pk, "firmware": fw.id},
                follow=True,
            )
        assert resp.status_code == 200
        assert any("already exists" in str(m) for m in resp.context["messages"])

    def test_fleet_cancel_and_delete_handle_invalid_inputs(self, client):
        site = SiteFactory(name="Bad ID Site")
        ep = EndpointFactory(endpoint="urn:fota:bad-id", site=site)
        admin = UserFactory(username="bad_id_superuser", is_superuser=True, is_staff=True)
        client.force_login(admin)

        cancel_resp = client.post(
            reverse("fleet:update-cancel"),
            {"endpoint": ep.endpoint, "update": "not-an-int"},
        )
        assert cancel_resp.status_code == 404

        delete_resp = client.post(
            reverse("fleet:firmware-delete"),
            {"version": "no-such-version"},
        )
        assert delete_resp.status_code == 302
