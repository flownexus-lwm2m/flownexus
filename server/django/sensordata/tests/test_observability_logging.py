#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

import hashlib
import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from core.celery import _on_task_postrun, _on_task_prerun, _propagate_request_id
from core.logging import (
    JsonFormatter,
    anonymize_ip,
    client_ip,
    get_device_id,
    get_logger,
    get_request_id,
    log_audit,
    log_context,
    reset_request_id,
    set_request_id,
    validate_request_id,
)
from sensordata.fota import (
    cancel_firmware_update,
    on_device_firmware_version,
    on_object5_report,
    on_operation_confirmed,
    start_firmware_update,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Firmware,
    ResourceType,
    Site,
    SiteMembership,
)
from sensordata.tasks import send_operation


def _format_records(caplog, *, category: str | None = None) -> list[dict]:
    formatter = JsonFormatter()
    parsed = [json.loads(formatter.format(rec)) for rec in caplog.records]
    if category is not None:
        return [item for item in parsed if item.get("category") == category]
    return parsed


def _events(caplog, event: str, *, category: str | None = None) -> list[dict]:
    return [
        item for item in _format_records(caplog, category=category) if item.get("event") == event
    ]


class TestJsonFormatterAndRedaction:
    def test_required_envelope_and_correlation_ids(self):
        formatter = JsonFormatter()
        token = set_request_id("req-trace-123")
        try:
            record = logging.LogRecord(
                name="sensordata.fota",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg="FOTA transition",
                args=(),
                exc_info=None,
            )
            record.event = "fota.started"
            record.flownexus_fields = {
                "device_id": "ep-1",
                "fota_id": 42,
                "operation_id": 99,
                "duration_ms": 12.34,
            }

            raw = formatter.format(record)
            assert "\n" not in raw
            data = json.loads(raw)
        finally:
            reset_request_id(token)

        assert data["ts"].endswith("Z")
        assert data["level"] == "INFO"
        assert data["service"] == "django"
        assert data["category"] == "ops"
        assert data["event"] == "fota.started"
        assert data["msg"] == "FOTA transition"
        assert data["request_id"] == "req-trace-123"
        assert data["device_id"] == "ep-1"
        assert data["fota_id"] == 42
        assert data["operation_id"] == 99
        assert data["duration_ms"] == 12.34

    def test_redacts_secrets_and_binary_blobs(self):
        formatter = JsonFormatter()
        record = logging.LogRecord(
            name="sensordata.views",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg=(
                "Header Authorization: Bearer topsecret123 sessionid=abc12345 "
                "X-Flownexus-Token: gw-tok-secret FLOWNEXUS_LESHAN_TOKEN=gw-env-secret "
                '"password": "hunter2" token=tok987'
            ),
            args=(),
            exc_info=None,
        )
        record.flownexus_fields = {
            "password": "hunter2",
            "api_token": "tok-secret",
            "csrf_token": "csrf-123",
            "raw_firmware": b"\xde\xad\xbe\xef",
            "nested": {"secret_key": "s3cr3t", "safe": "ok"},
            "ts": "spoofed",
            "level": "spoofed",
            "extra_ok": 1,
        }

        data = json.loads(formatter.format(record))
        assert "topsecret123" not in data["msg"]
        assert "abc12345" not in data["msg"]
        assert "gw-tok-secret" not in data["msg"]
        assert "gw-env-secret" not in data["msg"]
        assert "hunter2" not in data["msg"]
        assert "tok987" not in data["msg"]
        assert data["password"] == "[REDACTED]"
        assert data["api_token"] == "[REDACTED]"
        assert data["csrf_token"] == "[REDACTED]"
        assert data["raw_firmware"] == "<bytes:4>"
        assert data["nested"] == {"secret_key": "[REDACTED]", "safe": "ok"}
        assert data["level"] == "WARNING"
        assert data["ts"] != "spoofed"
        assert data["extra_ok"] == 1

    def test_audit_event_always_has_actor(self, caplog):
        with caplog.at_level(logging.INFO, logger="flownexus.audit"):
            log_audit("fota.started", "Started FOTA", device_id="ep-1", fota_id=7)

        entries = _events(caplog, "fota.started", category="audit")
        assert len(entries) == 1
        assert entries[0]["level"] == "INFO"
        assert entries[0]["actor"] == "system"
        assert entries[0]["outcome"] == "success"
        assert entries[0]["device_id"] == "ep-1"
        assert entries[0]["fota_id"] == 7

    def test_validate_request_id(self):
        assert validate_request_id("nginx-req_01.ab") == "nginx-req_01.ab"
        assert validate_request_id("bad\nheader") is None
        assert validate_request_id("has space") is None
        assert validate_request_id("x" * 65) is None

    def test_bound_logger_and_log_context(self, caplog):
        base = get_logger("sensordata.bound_test")
        bound = base.bind(device_id="ep-bound", fota_id=12)
        child = bound.bind(fota_id=99, resource_path="5/0/2")

        with caplog.at_level(logging.INFO):
            bound.warning("fota.warn", "Bound warning", extra_flag=True)
            child.audit("fota.checked", "Child audit", outcome="failure")
            with log_context(device_id="ep-ctx", request_id="req-ctx-1", actor="user:alice"):
                base.info("ctx.ops", "Inside context")

        assert get_device_id() is None
        assert get_request_id() is None

        warn = _events(caplog, "fota.warn", category="ops")[0]
        assert warn["device_id"] == "ep-bound"
        assert warn["fota_id"] == 12
        assert warn["extra_flag"] is True

        audit = _events(caplog, "fota.checked", category="audit")[0]
        assert audit["device_id"] == "ep-bound"
        assert audit["fota_id"] == 99
        assert audit["resource_path"] == "5/0/2"
        assert audit["outcome"] == "failure"

        ctx = _events(caplog, "ctx.ops", category="ops")[0]
        assert ctx["device_id"] == "ep-ctx"
        assert ctx["request_id"] == "req-ctx-1"


@pytest.mark.django_db
class TestHttpMiddlewareAndHealthz:
    def test_healthz_returns_ok_and_skips_info_log(self, client, caplog):
        with caplog.at_level(logging.INFO, logger="core.request_logging"):
            response = client.get("/healthz", HTTP_X_REQUEST_ID="health-req-1")

        assert response.status_code == 200
        assert response.content == b"ok"
        assert response["X-Request-ID"] == "health-req-1"
        assert _format_records(caplog) == []

    def test_request_id_echoed_and_invalid_replaced(self, client, caplog):
        with caplog.at_level(logging.INFO, logger="core.request_logging"):
            r1 = client.get("/accounts/login/", HTTP_X_REQUEST_ID="valid-req-42")
            r2 = client.get("/accounts/login/", HTTP_X_REQUEST_ID="bad\r\nid")

        assert r1["X-Request-ID"] == "valid-req-42"
        assert r2["X-Request-ID"] != "bad\r\nid"
        assert validate_request_id(r2["X-Request-ID"]) == r2["X-Request-ID"]

        reqs = _events(caplog, "http.request")
        assert any(e["request_id"] == "valid-req-42" and "duration_ms" in e for e in reqs)

    def test_ingest_400_logs_warning_without_raw_payload(self, leshan_client, caplog):
        with caplog.at_level(logging.WARNING, logger="sensordata.views"):
            resp = leshan_client.post(
                "/flownexus/ingest/registration",
                data=json.dumps({"ep": "ep-bad", "event": "invalid", "secret": "never-log-me"}),
                content_type="application/json",
            )

        assert resp.status_code == 400
        entries = _events(caplog, "ingest.validation_failed")
        assert len(entries) == 1
        assert entries[0]["level"] == "WARNING"
        assert entries[0]["device_id"] == "ep-bad"
        assert "never-log-me" not in json.dumps(entries[0])

    def test_server_error_handler_includes_request_id_without_traceback(self):
        from django.test import RequestFactory

        from core.urls import server_error

        req = RequestFactory().get("/boom")
        req.request_id = "req-500-trace"
        resp = server_error(req)
        body = resp.text

        assert resp.status_code == 500
        assert "req-500-trace" in body
        assert "Traceback" not in body

    def test_favicon_redirects_without_404(self, client):
        resp = client.get("/favicon.ico")
        assert resp.status_code == 301
        assert resp["Location"].endswith("/img/flownexus_favicon.svg")

    def test_debug_ingest_logs_metadata_without_raw_values(self, leshan_client, caplog):
        ResourceType.objects.get_or_create(
            object_id=3303, resource_id=5700, defaults={"name": "Temperature", "data_type": "FLOAT"}
        )
        payload = {
            "ep": "urn:imei:dbg-1",
            "obj_id": 3303,
            "val": {"kind": "singleResource", "id": 5700, "type": "FLOAT", "value": "23.4567"},
        }
        with caplog.at_level(logging.DEBUG, logger="sensordata.ingest"):
            resp = leshan_client.post(
                "/flownexus/ingest/resource/single",
                data=json.dumps(payload),
                content_type="application/json",
            )

        assert resp.status_code == 201
        entries = _events(caplog, "ingest.resource_stored")
        assert len(entries) == 1
        assert entries[0]["level"] == "DEBUG"
        assert entries[0]["device_id"] == "urn:imei:dbg-1"
        assert entries[0]["resource_path"] == "3303/5700"
        assert entries[0]["data_type"] == "FLOAT"
        assert "23.4567" not in json.dumps(entries[0])


@pytest.mark.django_db
class TestCeleryPropagation:
    def test_celery_headers_and_postrun_logging(self, caplog):
        token = set_request_id("req-celery-77")
        try:
            headers: dict = {}
            _propagate_request_id(headers=headers)
            assert headers["request_id"] == "req-celery-77"
        finally:
            reset_request_id(token)

        assert get_request_id() is None
        fake_task = MagicMock()
        fake_task.name = "sensordata.tasks.send_operation"
        fake_task.request.headers = {"request_id": "req-celery-77"}

        with caplog.at_level(logging.INFO, logger="core.celery"):
            _on_task_prerun(task_id="tid-1", task=fake_task)
            assert get_request_id() == "req-celery-77"
            with log_context(device_id="urn:imei:42"):
                _on_task_postrun(task_id="tid-1", task=fake_task, state="SUCCESS")

        assert get_request_id() is None
        entries = _events(caplog, "celery.task_completed")
        assert len(entries) == 1
        assert entries[0]["request_id"] == "req-celery-77"
        assert entries[0]["device_id"] == "urn:imei:42"
        assert entries[0]["duration_ms"] >= 0


@pytest.mark.django_db
class TestAuthAndAccessAuditEvents:
    def test_login_success_failure_logout_and_403_audit(self, client, caplog):
        user = User.objects.create_user(username="alice", password="secret-password-123")
        site = Site.objects.create(name="SiteA")
        SiteMembership.objects.create(user=user, site=site, role=SiteMembership.Role.VIEWER)

        with caplog.at_level(logging.INFO, logger="flownexus.audit"):
            # Failed login must not log password
            client.post(
                reverse("login"),
                {"username": "alice", "password": "wrong-password-999"},
            )
            # Successful login
            client.post(
                reverse("login"),
                {"username": "alice", "password": "secret-password-123"},
            )
            # 403 permission denied on the settings page
            resp = client.get(reverse("fleet:settings"))
            assert resp.status_code == 403
            # Logout
            client.post(reverse("logout"))

        failed = _events(caplog, "auth.login_failed", category="audit")
        assert len(failed) == 1
        assert failed[0]["actor"] == "user:alice"
        assert failed[0]["outcome"] == "failure"
        assert "wrong-password-999" not in json.dumps(failed[0])

        succeeded = _events(caplog, "auth.login_succeeded", category="audit")
        assert len(succeeded) == 1
        assert succeeded[0]["actor"] == "user:alice"
        assert succeeded[0]["outcome"] == "success"

        denied = _events(caplog, "auth.permission_denied", category="audit")
        assert len(denied) == 1
        assert denied[0]["actor"] == "user:alice"
        assert denied[0]["outcome"] == "denied"
        assert denied[0]["path"] == reverse("fleet:settings")

        logged_out = _events(caplog, "auth.logout", category="audit")
        assert len(logged_out) == 1
        assert logged_out[0]["actor"] == "user:alice"

    def test_membership_and_device_transfer_audit(self, client, caplog):
        admin = User.objects.create_superuser("root", "root@example.com", "pw123456")
        member = User.objects.create_user("bob", password="pw123456")
        site_a = Site.objects.create(name="Plant A")
        site_b = Site.objects.create(name="Plant B")
        ep = Endpoint.objects.create(site=Site.default(), endpoint="dev-transfer-1")
        client.force_login(admin)
        client.post(reverse("ui:switch_site"), {"site": site_a.pk})

        with caplog.at_level(logging.INFO, logger="flownexus.audit"):
            client.post(
                reverse("fleet:member-save"),
                {
                    "user": member.pk,
                    "role": SiteMembership.Role.ADMIN,
                    "fleet_access": "on",
                },
            )
            membership = SiteMembership.objects.get(user=member, site=site_a)
            client.post(
                reverse("fleet:endpoints-move"),
                {
                    "source": Site.default().pk,
                    "target": site_a.pk,
                    "endpoints": [ep.endpoint],
                },
            )
            client.post(
                reverse("fleet:endpoints-move"),
                {
                    "source": site_a.pk,
                    "target": site_b.pk,
                    "endpoints": [ep.endpoint],
                },
            )
            client.post(
                reverse("fleet:member-remove"),
                {"membership": membership.pk},
            )

        assert len(_events(caplog, "access.membership_created", category="audit")) == 1
        assert len(_events(caplog, "access.membership_revoked", category="audit")) == 1
        assigned = _events(caplog, "device.site_assigned", category="audit")
        assert len(assigned) == 1
        assert assigned[0]["device_id"] == "dev-transfer-1"
        assert assigned[0]["to_site"] == "Plant A"

        transferred = _events(caplog, "device.site_transferred", category="audit")
        assert len(transferred) == 1
        assert transferred[0]["from_site"] == "Plant A"
        assert transferred[0]["to_site"] == "Plant B"
        assert transferred[0]["actor"] == "user:root"


@pytest.mark.django_db
class TestFirmwareFotaAndCommandAuditEvents:
    def _ensure_fota_resource_types(self):
        ResourceType.objects.get_or_create(
            object_id=5, resource_id=1, defaults={"name": "Package URI", "data_type": "STRING"}
        )
        ResourceType.objects.get_or_create(
            object_id=5, resource_id=2, defaults={"name": "Update", "data_type": "NONE"}
        )

    def test_firmware_upload_delete_and_blocked_delete_audit(
        self, client, tmp_path, settings, caplog, django_capture_on_commit_callbacks
    ):
        settings.MEDIA_ROOT = tmp_path
        admin = User.objects.create_superuser("fwadmin", "fw@example.com", "pw123456")
        site = Site.objects.create(name="Lab")
        ep = Endpoint.objects.create(endpoint="ep-fw-1", site=site)
        self._ensure_fota_resource_types()
        client.force_login(admin)

        payload = b"firmware-binary-content-v1"
        expected_sha = hashlib.sha256(payload).hexdigest()

        with (
            caplog.at_level(logging.INFO, logger="flownexus.audit"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            resp = client.post(
                reverse("fleet:firmware-upload"),
                {
                    "version": "1.2.3",
                    "file": SimpleUploadedFile("app_v123.bin", payload),
                },
            )
            assert resp.status_code == 302
            fw = Firmware.objects.get(version="1.2.3")

            with patch("sensordata.fota._schedule_dispatch"):
                fw_update = start_firmware_update(ep, fw)

            # Delete while active -> blocked
            client.post(
                reverse("fleet:firmware-delete"),
                {"version": fw.version},
            )
            cancel_firmware_update(fw_update, reason="Cancelled by fwadmin")

            # Now delete succeeds
            client.post(
                reverse("fleet:firmware-delete"),
                {"version": fw.version},
            )

        uploaded = _events(caplog, "firmware.uploaded", category="audit")
        assert len(uploaded) == 1
        assert uploaded[0]["actor"] == "user:fwadmin"
        assert uploaded[0]["firmware_version"] == "1.2.3"
        assert uploaded[0]["size_bytes"] == len(payload)
        assert uploaded[0]["sha256"] == expected_sha
        assert "firmware-binary-content" not in json.dumps(uploaded[0])

        blocked = _events(caplog, "firmware.delete_blocked", category="audit")
        assert len(blocked) == 1
        assert blocked[0]["outcome"] == "denied"

        deleted = _events(caplog, "firmware.deleted", category="audit")
        assert len(deleted) == 1
        assert deleted[0]["outcome"] == "success"

        cancelled = _events(caplog, "fota.cancelled", category="audit")
        assert len(cancelled) == 1
        assert cancelled[0]["fota_id"] == fw_update.id

    def test_fota_lifecycle_and_rejections_audit(
        self, tmp_path, settings, caplog, django_capture_on_commit_callbacks
    ):
        settings.MEDIA_ROOT = tmp_path
        self._ensure_fota_resource_types()
        ep = Endpoint.objects.create(site=Site.default(), endpoint="ep-fota-audit")
        fw = Firmware.objects.create(
            version="2.0.0", binary=SimpleUploadedFile("v2.bin", b"v2-bytes")
        )
        deleted_fw = Firmware.objects.create(
            version="0.9.0",
            binary=SimpleUploadedFile("v09.bin", b"old"),
            is_deleted=True,
        )

        with (
            caplog.at_level(logging.INFO, logger="flownexus.audit"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            with pytest.raises(ValidationError):
                start_firmware_update(ep, deleted_fw)

            with patch("sensordata.fota._schedule_dispatch"):
                fw_update = start_firmware_update(ep, fw)

            # Duplicate active rejected
            with pytest.raises(ValidationError):
                start_firmware_update(ep, fw)

            # URI confirmed -> DOWNLOADED -> execute confirmed -> VERIFYING -> SUCCEEDED
            on_operation_confirmed(fw_update.send_uri_operation)
            with patch("sensordata.fota._schedule_dispatch"):
                fw_update = on_object5_report(ep, {3: 2})
            on_operation_confirmed(fw_update.execute_operation)
            on_device_firmware_version(ep, "2.0.0", from_registration_read=True)
            on_object5_report(ep, {5: 1})

        assert len(_events(caplog, "fota.start_rejected", category="audit")) == 2
        assert len(_events(caplog, "fota.started", category="audit")) == 1
        assert len(_events(caplog, "fota.uri_confirmed", category="audit")) == 1
        assert len(_events(caplog, "fota.execute_queued", category="audit")) == 1
        assert len(_events(caplog, "fota.execute_confirmed", category="audit")) == 1
        assert len(_events(caplog, "fota.verifying", category="audit")) == 1
        succeeded = _events(caplog, "fota.succeeded", category="audit")
        assert len(succeeded) == 1
        assert succeeded[0]["fota_id"] == fw_update.id
        assert succeeded[0]["device_id"] == "ep-fota-audit"

    def test_fota_audit_not_emitted_on_outer_rollback(
        self, tmp_path, settings, caplog, django_capture_on_commit_callbacks
    ):
        from django.db import transaction

        settings.MEDIA_ROOT = tmp_path
        self._ensure_fota_resource_types()
        ep = Endpoint.objects.create(site=Site.default(), endpoint="ep-rollback-tx")
        fw = Firmware.objects.create(version="2.1.0", binary=SimpleUploadedFile("v21.bin", b"v21"))

        with (
            caplog.at_level(logging.INFO, logger="flownexus.audit"),
            django_capture_on_commit_callbacks(execute=True),
        ):
            with pytest.raises(RuntimeError):
                with transaction.atomic():
                    with patch("sensordata.fota._schedule_dispatch"):
                        start_firmware_update(ep, fw)
                    raise RuntimeError("outer failure")

        assert _events(caplog, "fota.started", category="audit") == []
        assert _events(caplog, "command.queued", category="audit") == []

    def test_drf_basic_auth_sets_same_actor_on_upload_and_fota_started(
        self, client, tmp_path, settings, caplog, django_capture_on_commit_callbacks
    ):
        import base64

        settings.MEDIA_ROOT = tmp_path
        self._ensure_fota_resource_types()
        User.objects.create_superuser("apiuser", "api@example.com", "apipassword")
        ep = Endpoint.objects.create(site=Site.default(), endpoint="ep-api-actor")
        auth = base64.b64encode(b"apiuser:apipassword").decode("ascii")

        with (
            caplog.at_level(logging.INFO, logger="flownexus.audit"),
            django_capture_on_commit_callbacks(execute=True),
            patch("sensordata.fota._schedule_dispatch"),
        ):
            resp = client.post(
                reverse("endpoint-firmware", kwargs={"endpoint_id": ep.endpoint}),
                {"version": "4.0.0", "binary": SimpleUploadedFile("v4.bin", b"v4")},
                HTTP_AUTHORIZATION=f"Basic {auth}",
            )

        assert resp.status_code == 201
        uploaded = _events(caplog, "firmware.uploaded", category="audit")
        started = _events(caplog, "fota.started", category="audit")
        assert len(uploaded) == 1
        assert len(started) == 1
        assert uploaded[0]["actor"] == "user:apiuser"
        assert started[0]["actor"] == "user:apiuser"

    def test_send_operation_propagates_request_id_and_emits_command_audit(self, caplog):
        ep = Endpoint.objects.create(site=Site.default(), endpoint="ep-cmd-audit")
        rt_exec, _ = ResourceType.objects.get_or_create(
            object_id=3, resource_id=4, defaults={"name": "Reboot", "data_type": "NONE"}
        )
        op_ok = EndpointOperation.objects.create(
            endpoint=ep,
            resource_type=rt_exec,
            operation_type="execute",
            actor="token:fnx_abcd1234",
        )
        op_timeout = EndpointOperation.objects.create(
            endpoint=ep,
            resource_type=rt_exec,
            operation_type="execute",
            actor="token:fnx_abcd1234",
        )
        op_reject = EndpointOperation.objects.create(
            endpoint=ep,
            resource_type=rt_exec,
            operation_type="execute",
            actor="token:fnx_abcd1234",
        )

        resp_200 = MagicMock(status_code=200, text='{"code":"2.04"}')
        resp_200.json.return_value = {"code": "2.04"}
        resp_504 = MagicMock(status_code=504, text='{"error":"timeout"}')
        resp_502 = MagicMock(status_code=502, text='{"code":"4.05"}')
        resp_502.json.return_value = {"code": "4.05"}

        token = set_request_id("req-cmd-trace-1")
        try:
            with (
                caplog.at_level(logging.INFO, logger="flownexus.audit"),
                patch(
                    "sensordata.tasks.requests.post", side_effect=[resp_200, resp_504, resp_502]
                ) as mock_post,
            ):
                send_operation(op_ok.id)
                send_operation(op_timeout.id)
                send_operation(op_reject.id)
        finally:
            reset_request_id(token)

        assert mock_post.call_count == 3
        for call in mock_post.call_args_list:
            assert call.kwargs["headers"]["X-Request-ID"] == "req-cmd-trace-1"

        confirmed = _events(caplog, "command.confirmed", category="audit")
        assert len(confirmed) == 1
        assert confirmed[0]["operation_id"] == op_ok.id
        assert confirmed[0]["request_id"] == "req-cmd-trace-1"
        assert confirmed[0]["actor"] == "token:fnx_abcd1234"

        ambiguous = _events(caplog, "command.ambiguous", category="audit")
        assert len(ambiguous) == 1
        assert ambiguous[0]["operation_id"] == op_timeout.id
        assert ambiguous[0]["actor"] == "token:fnx_abcd1234"

        rejected = _events(caplog, "command.rejected", category="audit")
        assert len(rejected) == 1
        assert rejected[0]["operation_id"] == op_reject.id
        assert rejected[0]["coap_code"] == "4.05"
        assert rejected[0]["actor"] == "token:fnx_abcd1234"

        op_ok.refresh_from_db()
        op_timeout.refresh_from_db()
        op_reject.refresh_from_db()
        assert (op_ok.transmit_counter, op_ok.coap_code, op_ok.failure_reason) == (1, "2.04", "")
        assert op_ok.duration_ms is not None
        assert (op_timeout.transmit_counter, op_timeout.coap_code) == (1, "")
        assert "504" in op_timeout.failure_reason
        assert op_timeout.duration_ms is not None
        assert (op_reject.transmit_counter, op_reject.coap_code) == (1, "4.05")
        assert "4.05" in op_reject.failure_reason
        assert op_reject.duration_ms is not None

    def test_failed_api_firmware_start_does_not_emit_firmware_uploaded_audit(
        self, client, admin_user, tmp_path, settings, caplog
    ):
        settings.MEDIA_ROOT = tmp_path
        self._ensure_fota_resource_types()
        client.force_login(admin_user)
        ep = Endpoint.objects.create(site=Site.default(), endpoint="ep-rollback-audit")
        existing_fw = Firmware.objects.create(
            version="1.0.0", binary=SimpleUploadedFile("v1.bin", b"v1")
        )
        with patch("sensordata.fota._schedule_dispatch"):
            start_firmware_update(ep, existing_fw)

        with caplog.at_level(logging.INFO, logger="flownexus.audit"):
            resp = client.post(
                reverse("endpoint-firmware", kwargs={"endpoint_id": ep.endpoint}),
                {"version": "2.0.0", "binary": SimpleUploadedFile("v2.bin", b"v2")},
            )

        assert resp.status_code == 400
        assert _events(caplog, "firmware.uploaded", category="audit") == []
        assert len(_events(caplog, "fota.start_rejected", category="audit")) == 1

    def test_admin_bulk_delete_emits_audit_events(self, tmp_path, settings, caplog):
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory

        from sensordata.admin import FirmwareAdmin, SiteMembershipAdmin

        settings.MEDIA_ROOT = tmp_path
        admin_user = User.objects.create_superuser("bulkroot", "b@example.com", "pw123456")
        member = User.objects.create_user("bulkmember", password="pw123456")
        site = Site.objects.create(name="BulkSite")
        SiteMembership.objects.create(user=member, site=site, role=SiteMembership.Role.VIEWER)
        Firmware.objects.create(version="3.0.0", binary=SimpleUploadedFile("v3.bin", b"v3"))

        req = RequestFactory().post("/admin/")
        req.user = admin_user

        with caplog.at_level(logging.INFO, logger="flownexus.audit"):
            FirmwareAdmin(Firmware, AdminSite()).delete_queryset(req, Firmware.objects.all())
            SiteMembershipAdmin(SiteMembership, AdminSite()).delete_queryset(
                req, SiteMembership.objects.all()
            )

        deleted_fw = _events(caplog, "firmware.deleted", category="audit")
        revoked = _events(caplog, "access.membership_revoked", category="audit")
        assert len(deleted_fw) == 1
        assert deleted_fw[0]["actor"] == "user:bulkroot"
        assert len(revoked) == 1
        assert revoked[0]["target_user"] == "bulkmember"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("203.0.113.77", "203.0.113.0"),
        ("2001:db8:1:2::9", "2001:db8:1::"),
        ("::ffff:10.1.2.3", "10.1.2.0"),
        ("not-an-ip", None),
        ("", None),
        (None, None),
    ],
)
def test_anonymize_ip(raw, expected):
    assert anonymize_ip(raw) == expected


def test_client_ip_is_truncated():
    request = MagicMock()
    request.META = {
        "HTTP_X_FORWARDED_FOR": "198.51.100.23, 10.0.0.1",
        "REMOTE_ADDR": "10.0.0.1",
    }
    assert client_ip(request) == "198.51.100.0"
    request.META = {"REMOTE_ADDR": "192.0.2.200"}
    assert client_ip(request) == "192.0.2.0"
