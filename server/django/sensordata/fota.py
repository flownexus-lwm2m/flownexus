#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from typing import Any

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from core.logging import get_actor, get_logger, get_request_id, log_audit, log_context

from .actors import Actor
from .live_events import publish_endpoint_change
from .models import Endpoint, EndpointOperation, Firmware, FirmwareUpdate, ResourceType
from .versions import normalize_version

log = get_logger(__name__)

MAX_PACKAGE_URI_LENGTH = 255
MAX_WRITE_RETRIES = 3

_VALID_STATES = {choice.value for choice in FirmwareUpdate.State}
_VALID_RESULTS = {choice.value for choice in FirmwareUpdate.Result}
_CANCELLABLE_OP_STATUSES = (
    EndpointOperation.Status.QUEUED,
    EndpointOperation.Status.SENDING,
    EndpointOperation.Status.AMBIGUOUS,
)
_TERMINAL_UPDATE_FIELDS = ["status", "failure_reason", "completed_at", "timestamp_updated"]


def _schedule_dispatch(endpoint_id: str) -> None:
    from .tasks import process_pending_operations

    transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))


def _audit_on_commit(event: str, msg: str, **kwargs: Any) -> None:
    actor = kwargs.pop("actor", None) or get_actor()
    request_id = get_request_id()

    def _emit() -> None:
        with log_context(request_id=request_id):
            log_audit(event, msg, actor=actor, **kwargs)

    transaction.on_commit(_emit)


def _fota_fields(fw_update: FirmwareUpdate) -> dict[str, Any]:
    return {
        "device_id": fw_update.endpoint.endpoint,
        "fota_id": fw_update.id,
        "firmware_id": fw_update.firmware_id,
        "firmware_version": fw_update.firmware.version,
    }


def _audit_start_rejected(
    endpoint: Endpoint,
    firmware: Firmware,
    reason: str,
    msg: str,
    **extra: Any,
) -> None:
    log_audit(
        "fota.start_rejected",
        msg,
        outcome="denied",
        device_id=endpoint.endpoint,
        firmware_id=firmware.pk,
        firmware_version=firmware.version,
        reason=reason,
        **extra,
    )


def _mark_succeeded(fw_update: FirmwareUpdate, *, source: str = "object5_result") -> None:
    fw_update.status = FirmwareUpdate.Status.SUCCEEDED
    fw_update.completed_at = timezone.now()
    abort_pending_operations(fw_update)
    _audit_on_commit(
        "fota.succeeded",
        f"FOTA update {fw_update.id} succeeded for {fw_update.endpoint.endpoint}",
        outcome="success",
        source=source,
        **_fota_fields(fw_update),
    )


def _mark_failed(
    fw_update: FirmwareUpdate,
    reason: str,
    *,
    save: bool = False,
    result_code: int | None = None,
) -> None:
    fw_update.status = FirmwareUpdate.Status.FAILED
    fw_update.failure_reason = reason
    fw_update.completed_at = timezone.now()
    if save:
        fw_update.save(update_fields=_TERMINAL_UPDATE_FIELDS)
    abort_pending_operations(fw_update)
    _audit_on_commit(
        "fota.failed",
        f"FOTA update {fw_update.id} failed for {fw_update.endpoint.endpoint}: {reason}",
        outcome="failure",
        reason=reason,
        result_code=result_code,
        **_fota_fields(fw_update),
    )


def get_active_update(endpoint: Endpoint) -> FirmwareUpdate | None:
    """Return the active FirmwareUpdate for an endpoint, if any."""
    qs = FirmwareUpdate.objects.select_related(
        "endpoint", "firmware", "send_uri_operation", "execute_operation"
    ).filter(endpoint=endpoint, status__in=FirmwareUpdate.ACTIVE_STATUSES)
    if transaction.get_connection().in_atomic_block:
        qs = qs.select_for_update(of=("self",))
    return qs.first()


def abort_pending_operations(fw_update: FirmwareUpdate) -> None:
    """Cancel any non-terminal operations owned by a FirmwareUpdate."""
    for op in (fw_update.send_uri_operation, fw_update.execute_operation):
        if op is not None:
            updated = EndpointOperation.objects.filter(
                id=op.id, status__in=_CANCELLABLE_OP_STATUSES
            ).update(status=EndpointOperation.Status.CANCELLED)
            if updated:
                op.status = EndpointOperation.Status.CANCELLED
                publish_endpoint_change("operations", fw_update.endpoint)


def start_firmware_update(
    endpoint: Endpoint, firmware: Firmware, actor: Actor | None = None
) -> FirmwareUpdate:
    """Atomically create an active FirmwareUpdate and schedule Package URI dispatch."""
    actor = actor or Actor()
    if firmware.is_deleted:
        msg = "Cannot start an update with a deleted firmware."
        _audit_start_rejected(
            endpoint, firmware, "deleted_firmware", f"Rejected FOTA start for {endpoint}: {msg}"
        )
        raise ValidationError(msg)

    package_uri = firmware.get_package_uri()
    if len(package_uri) > MAX_PACKAGE_URI_LENGTH:
        msg = (
            f"Package URI length ({len(package_uri)}) exceeds LwM2M 5/0/1 limit "
            f"of {MAX_PACKAGE_URI_LENGTH} characters."
        )
        _audit_start_rejected(
            endpoint,
            firmware,
            "package_uri_too_long",
            f"Rejected FOTA start for {endpoint}: {msg}",
            uri_length=len(package_uri),
        )
        raise ValidationError(msg)

    duplicate_msg = "An active update with this endpoint already exists."
    duplicate_log = f"Rejected duplicate FOTA start for {endpoint.endpoint}"
    try:
        with transaction.atomic():
            locked_fw = Firmware.objects.select_for_update().get(pk=firmware.pk)
            if locked_fw.is_deleted:
                msg = "Cannot start an update with a deleted firmware."
                _audit_start_rejected(
                    endpoint,
                    locked_fw,
                    "deleted_firmware",
                    f"Rejected FOTA start for {endpoint}: {msg}",
                )
                raise ValidationError(msg)

            if FirmwareUpdate.objects.filter(
                endpoint=endpoint, status__in=FirmwareUpdate.ACTIVE_STATUSES
            ).exists():
                _audit_start_rejected(endpoint, locked_fw, "active_update_exists", duplicate_log)
                raise ValidationError(duplicate_msg)

            uri_rt = ResourceType.objects.get(object_id=5, resource_id=1)
            send_op = EndpointOperation.objects.create(
                endpoint=endpoint,
                resource_type=uri_rt,
                str_value=package_uri,
                operation_type="write",
                **actor.operation_fields(),
            )
            fw_update = FirmwareUpdate.objects.create(
                endpoint=endpoint,
                firmware=locked_fw,
                status=FirmwareUpdate.Status.PENDING,
                send_uri_operation=send_op,
                created_by=actor.user,
            )
            _schedule_dispatch(endpoint.endpoint)
    except IntegrityError as exc:
        _audit_start_rejected(endpoint, firmware, "active_update_exists", duplicate_log)
        raise ValidationError(duplicate_msg) from exc

    _audit_on_commit(
        "fota.started",
        f"Started FOTA update {fw_update.id} for {endpoint.endpoint} (firmware {firmware.version})",
        operation_id=send_op.id,
        package_uri=package_uri,
        **_fota_fields(fw_update),
    )
    _audit_on_commit(
        "command.queued",
        f"Queued write 5/0/1 (operation {send_op.id}) for {endpoint.endpoint}",
        device_id=endpoint.endpoint,
        fota_id=fw_update.id,
        operation_id=send_op.id,
        operation_type="write",
        resource_path="5/0/1",
    )
    return fw_update


def cancel_firmware_update(
    fw_update: FirmwareUpdate, reason: str = "Cancelled by user", *, cancelled_by=None
) -> FirmwareUpdate:
    """Cancel an active FirmwareUpdate server-side and abort pending operations."""
    with transaction.atomic():
        fw_update = FirmwareUpdate.objects.select_related(
            "endpoint", "firmware", "send_uri_operation", "execute_operation"
        ).get(pk=fw_update.pk)
        if not fw_update.is_active:
            return fw_update

        fw_update.status = FirmwareUpdate.Status.CANCELLED
        fw_update.failure_reason = reason
        fw_update.completed_at = timezone.now()
        fw_update.cancelled_by = cancelled_by
        fw_update.save(update_fields=[*_TERMINAL_UPDATE_FIELDS, "cancelled_by"])
        abort_pending_operations(fw_update)

    _audit_on_commit(
        "fota.cancelled",
        f"Cancelled FOTA update {fw_update.id} for {fw_update.endpoint.endpoint}: {reason}",
        reason=reason,
        **_fota_fields(fw_update),
    )
    return fw_update


def _find_active_update_for_operation(op: EndpointOperation) -> FirmwareUpdate | None:
    return (
        FirmwareUpdate.objects.select_related(
            "endpoint", "firmware", "send_uri_operation", "execute_operation"
        )
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .filter(Q(send_uri_operation=op) | Q(execute_operation=op))
        .first()
    )


def on_operation_confirmed(op: EndpointOperation) -> None:
    """Advance FirmwareUpdate status when a FOTA command is confirmed by the device."""
    fw_update = _find_active_update_for_operation(op)
    if fw_update is None:
        return

    device_id = fw_update.endpoint.endpoint
    fields = {
        "device_id": device_id,
        "fota_id": fw_update.id,
        "operation_id": op.id,
        "firmware_version": fw_update.firmware.version,
    }
    if (
        fw_update.send_uri_operation_id == op.id
        and fw_update.status == FirmwareUpdate.Status.PENDING
    ):
        fw_update.status = FirmwareUpdate.Status.URI_SENT
        fw_update.save(update_fields=["status", "timestamp_updated"])
        _audit_on_commit(
            "fota.uri_confirmed",
            f"FOTA update {fw_update.id} Package URI confirmed by {device_id}",
            **fields,
        )
    elif (
        fw_update.execute_operation_id == op.id
        and fw_update.status == FirmwareUpdate.Status.DOWNLOADED
    ):
        fw_update.status = FirmwareUpdate.Status.UPDATING
        fw_update.save(update_fields=["status", "timestamp_updated"])
        _audit_on_commit(
            "fota.execute_confirmed",
            f"FOTA update {fw_update.id} execute confirmed by {device_id}",
            **fields,
        )


def on_operation_failed(op: EndpointOperation, reason: str = "") -> None:
    """Mark an active FirmwareUpdate as FAILED when one of its operations fails."""
    fw_update = _find_active_update_for_operation(op)
    if fw_update is None:
        return

    log.warning(
        "fota.operation_failed",
        f"Operation {op.id} failed; marking FirmwareUpdate {fw_update.id} as FAILED",
        device_id=fw_update.endpoint.endpoint,
        fota_id=fw_update.id,
        operation_id=op.id,
    )
    _mark_failed(fw_update, reason or f"Operation {op.id} failed", save=True)


def _parse_int(value: Any, valid_values: set[int], label: str, endpoint: Endpoint) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except TypeError, ValueError:
        log.warning(
            "fota.invalid_value",
            f"Ignoring non-integer {label} value {value!r} from {endpoint}",
            device_id=endpoint.endpoint,
            resource_path=label,
        )
        return None
    if parsed not in valid_values:
        log.warning(
            "fota.invalid_value",
            f"Ignoring out-of-range {label} value {parsed} from {endpoint}",
            device_id=endpoint.endpoint,
            resource_path=label,
        )
        return None
    return parsed


def _confirm_if_ambiguous(op: EndpointOperation | None) -> None:
    if op is not None and op.status == EndpointOperation.Status.AMBIGUOUS:
        op.status = EndpointOperation.Status.CONFIRMED
        op.timestamp_confirmed = timezone.now()
        op.save(update_fields=["status", "timestamp_confirmed"])


def on_object5_report(endpoint: Endpoint, resources_by_id: dict[int, Any]) -> FirmwareUpdate | None:
    """Process all Object 5 resources from a single ingest message as one batch."""
    fw_update = get_active_update(endpoint)
    if fw_update is None:
        return None

    state_val = _parse_int(resources_by_id.get(3), _VALID_STATES, "5/0/3", endpoint)
    result_val = _parse_int(resources_by_id.get(5), _VALID_RESULTS, "5/0/5", endpoint)

    if state_val is None and result_val is None:
        return fw_update

    if state_val is not None:
        fw_update.state = state_val
    if result_val is not None:
        fw_update.result = result_val

    should_dispatch_execute = False
    upd_log = log.bind(device_id=endpoint.endpoint, fota_id=fw_update.id)

    # 1. Process Update Result (5/0/5) first so co-reported 5/0/3 + 5/0/5 is order-independent.
    if result_val is not None and result_val != FirmwareUpdate.Result.RESULT_DEFAULT:
        # While PENDING, ignore 5/0/5 if 5/0/1 was never confirmed/sent (QUEUED or
        # AMBIGUOUS after a 504 timeout), because GET /5 reconciliation can read a
        # stale result code from a previous update. Fast failures reported while
        # 5/0/1 is actively SENDING are still accepted.
        uri_not_delivered = (
            fw_update.send_uri_operation is None
            or fw_update.send_uri_operation.status
            in (EndpointOperation.Status.QUEUED, EndpointOperation.Status.AMBIGUOUS)
        )
        if fw_update.status == FirmwareUpdate.Status.PENDING and (
            result_val == FirmwareUpdate.Result.RESULT_SUCCESS or uri_not_delivered
        ):
            upd_log.debug(
                "fota.stale_result_ignored",
                f"Ignoring stale 5/0/5={result_val} for {endpoint} while PENDING",
                result_code=result_val,
            )
        elif result_val == FirmwareUpdate.Result.RESULT_SUCCESS:
            if (
                fw_update.status
                in (
                    FirmwareUpdate.Status.URI_SENT,
                    FirmwareUpdate.Status.DOWNLOADED,
                    FirmwareUpdate.Status.UPDATING,
                )
                and state_val != FirmwareUpdate.State.STATE_DOWNLOADING
            ):
                upd_log.info(
                    "fota.state_succeeded",
                    f"FOTA Success (5/0/5=1) for {endpoint.endpoint} (update {fw_update.id})",
                )
                _confirm_if_ambiguous(fw_update.send_uri_operation)
                _confirm_if_ambiguous(fw_update.execute_operation)
                _mark_succeeded(fw_update, source="object5_result")
            else:
                upd_log.debug(
                    "fota.result_ignored",
                    f"Ignoring 5/0/5=1 for {endpoint} while {fw_update.status}",
                    status=fw_update.status,
                )
        else:
            label = FirmwareUpdate.Result(result_val).label
            upd_log.error(
                "fota.device_result_error",
                f"FOTA Failed (5/0/5={result_val} {label}) for {endpoint.endpoint} "
                f"(update {fw_update.id})",
                result_code=result_val,
            )
            _mark_failed(
                fw_update,
                f"Device reported update result {result_val} ({label})",
                result_code=result_val,
            )

    # 2. Process State (5/0/3) if update is still active.
    if fw_update.is_active and state_val is not None:
        if state_val == FirmwareUpdate.State.STATE_DOWNLOADING:
            _confirm_if_ambiguous(fw_update.send_uri_operation)
            if fw_update.status in (
                FirmwareUpdate.Status.PENDING,
                FirmwareUpdate.Status.URI_SENT,
            ):
                fw_update.status = FirmwareUpdate.Status.DOWNLOADING
        elif state_val == FirmwareUpdate.State.STATE_DOWNLOADED:
            _confirm_if_ambiguous(fw_update.send_uri_operation)
            if fw_update.status in (
                FirmwareUpdate.Status.PENDING,
                FirmwareUpdate.Status.URI_SENT,
                FirmwareUpdate.Status.DOWNLOADING,
            ):
                fw_update.status = FirmwareUpdate.Status.DOWNLOADED
            if fw_update.execute_operation_id is None:
                exec_rt = ResourceType.objects.get(object_id=5, resource_id=2)
                exec_op = EndpointOperation.objects.create(
                    endpoint=endpoint,
                    resource_type=exec_rt,
                    operation_type="execute",
                    **Actor.copied_from(fw_update.send_uri_operation).operation_fields(),
                )
                fw_update.execute_operation = exec_op
                should_dispatch_execute = True
                _audit_on_commit(
                    "fota.execute_queued",
                    f"Queued FOTA execute (operation {exec_op.id}) for {endpoint.endpoint}",
                    device_id=endpoint.endpoint,
                    fota_id=fw_update.id,
                    operation_id=exec_op.id,
                    firmware_version=fw_update.firmware.version,
                )
                _audit_on_commit(
                    "command.queued",
                    f"Queued execute 5/0/2 (operation {exec_op.id}) for {endpoint.endpoint}",
                    device_id=endpoint.endpoint,
                    fota_id=fw_update.id,
                    operation_id=exec_op.id,
                    operation_type="execute",
                    resource_path="5/0/2",
                )
        elif state_val == FirmwareUpdate.State.STATE_UPDATING:
            _confirm_if_ambiguous(fw_update.send_uri_operation)
            _confirm_if_ambiguous(fw_update.execute_operation)
            fw_update.status = FirmwareUpdate.Status.UPDATING
        elif state_val == FirmwareUpdate.State.STATE_IDLE:
            # IDLE in PENDING/URI_SENT is normal before download starts.
            # IDLE in DOWNLOADING, or in DOWNLOADED before 5/0/2 has ever been
            # sent (execute_operation is None or QUEUED), without a non-zero
            # 5/0/5 code indicates an unexpected abort (e.g. mid-download
            # reboot or power-cut). Once 5/0/2 is SENDING/AMBIGUOUS/CONFIRMED,
            # IDLE/0 may come from a successful MCUboot reboot before /3 is read.
            execute_not_sent = (
                fw_update.execute_operation is None
                or fw_update.execute_operation.status == EndpointOperation.Status.QUEUED
            )
            aborted_before_execute = fw_update.status == FirmwareUpdate.Status.DOWNLOADING or (
                fw_update.status == FirmwareUpdate.Status.DOWNLOADED and execute_not_sent
            )
            if aborted_before_execute and result_val in (
                None,
                FirmwareUpdate.Result.RESULT_DEFAULT,
            ):
                upd_log.warning(
                    "fota.idle_abort",
                    f"Endpoint {endpoint} returned to 5/0/3=IDLE while {fw_update.status}",
                    status=fw_update.status,
                )
                _mark_failed(fw_update, "Device returned to IDLE during download")
            elif fw_update.status in (
                FirmwareUpdate.Status.DOWNLOADED,
                FirmwareUpdate.Status.UPDATING,
            ):
                # IDLE while execute is in flight/ambiguous or UPDATING is left
                # for subsequent 5/0/5 or registration /3 read to resolve.
                upd_log.info(
                    "fota.idle_reported",
                    f"Endpoint {endpoint} reported 5/0/3=IDLE while {fw_update.status}",
                    status=fw_update.status,
                )

    fw_update.save()

    if should_dispatch_execute:
        _schedule_dispatch(endpoint.endpoint)

    return fw_update


def on_device_firmware_version(
    endpoint: Endpoint,
    version: str,
    *,
    from_registration_read: bool = False,
) -> FirmwareUpdate | None:
    """Evaluate 3/0/3 Firmware Version against an active FirmwareUpdate after reboot."""
    if not from_registration_read:
        return None

    fw_update = get_active_update(endpoint)
    if fw_update is None:
        return None

    execute_ambiguous = (
        fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        and fw_update.execute_operation is not None
        and fw_update.execute_operation.status == EndpointOperation.Status.AMBIGUOUS
    )
    if fw_update.status != FirmwareUpdate.Status.UPDATING and not execute_ambiguous:
        return fw_update

    expected = normalize_version(fw_update.firmware.version)
    reported = normalize_version(version)
    upd_log = log.bind(device_id=endpoint.endpoint, fota_id=fw_update.id)
    if expected == reported:
        upd_log.info(
            "fota.version_matched",
            f"FOTA Success (3/0/3 version match) for {endpoint.endpoint}: {version}",
            firmware_version=version,
        )
        _confirm_if_ambiguous(fw_update.execute_operation)
        _mark_succeeded(fw_update, source="firmware_version_match")
    else:
        upd_log.error(
            "fota.version_mismatch",
            f"FOTA Failed (3/0/3 version mismatch) for {endpoint.endpoint}: "
            f"expected '{expected}', reported '{reported}'",
            expected_version=expected,
            reported_version=reported,
        )
        _mark_failed(
            fw_update,
            f"Version mismatch after reboot: expected '{expected}', got '{reported}'",
        )

    fw_update.save()
    return fw_update


def _reconcile_ambiguous_op(
    op: EndpointOperation | None,
    *,
    device_unchanged: bool,
    endpoint_id: str,
    max_retries_reason: str,
) -> None:
    if op is None or op.status != EndpointOperation.Status.AMBIGUOUS or not device_unchanged:
        return
    if op.transmit_counter >= MAX_WRITE_RETRIES:
        op.status = EndpointOperation.Status.FAILED
        op.save(update_fields=["status"])
        on_operation_failed(op, reason=max_retries_reason)
    else:
        op.status = EndpointOperation.Status.QUEUED
        op.save(update_fields=["status"])
        _schedule_dispatch(endpoint_id)


def reconcile_object5_from_read(
    endpoint: Endpoint, resources_by_id: dict[int, Any]
) -> FirmwareUpdate | None:
    """Reconcile an active FirmwareUpdate (and any AMBIGUOUS FOTA ops) from a GET /5 read."""
    fw_update = on_object5_report(endpoint, resources_by_id)
    if fw_update is None or not fw_update.is_active:
        return fw_update

    _reconcile_ambiguous_op(
        fw_update.send_uri_operation,
        device_unchanged=(
            3 in resources_by_id and fw_update.state == FirmwareUpdate.State.STATE_IDLE
        ),
        endpoint_id=endpoint.endpoint,
        max_retries_reason="Package URI write timed out and device remained IDLE after max retries",
    )
    _reconcile_ambiguous_op(
        fw_update.execute_operation,
        device_unchanged=(
            3 in resources_by_id
            and 5 in resources_by_id
            and fw_update.state == FirmwareUpdate.State.STATE_DOWNLOADED
            and fw_update.result == FirmwareUpdate.Result.RESULT_DEFAULT
        ),
        endpoint_id=endpoint.endpoint,
        max_retries_reason="Execute timed out and device remained DOWNLOADED after max retries",
    )
    return fw_update
