#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from core.logging import get_actor, get_logger, get_request_id, log_audit, log_context

from .actors import Actor
from .live_events import publish_endpoint_change
from .models import (
    Endpoint,
    EndpointOperation,
    Firmware,
    FirmwareUpdate,
    LatestResource,
    Resource,
    ResourceType,
)
from .versions import normalize_version

log = get_logger(__name__)

MAX_PACKAGE_URI_LENGTH = 255
MAX_WRITE_RETRIES = 3
DEFAULT_QUEUE_MODE_LIFETIME_SECONDS = 3600

_VALID_STATES = {choice.value for choice in FirmwareUpdate.State}
_VALID_RESULTS = {choice.value for choice in FirmwareUpdate.Result}
_CANCELLABLE_OP_STATUSES = (
    EndpointOperation.Status.QUEUED,
    EndpointOperation.Status.SENDING,
    EndpointOperation.Status.AMBIGUOUS,
)
# The request of a Package URI write cancelled in SENDING has ended after this time
URI_WRITE_MAX_SECONDS = 12
_TERMINAL_UPDATE_FIELDS = ["status", "failure_reason", "completed_at", "timestamp_updated"]


def _schedule_dispatch(endpoint_id: str) -> None:
    from .tasks import process_pending_operations

    transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))


def _schedule_reconcile(endpoint_id: str) -> None:
    from .tasks import reconcile_observations

    transaction.on_commit(lambda: reconcile_observations.delay(endpoint_id))


def _schedule_reads(endpoint_pk: int) -> None:
    from .tasks import dispatch_reads

    transaction.on_commit(lambda: dispatch_reads(endpoint_pk))


def _schedule_device_read(endpoint_id: str) -> None:
    from .tasks import read_device_object

    transaction.on_commit(lambda: read_device_object.delay(endpoint_id))


def _schedule_operation(operation_id: int, delay: float) -> None:
    from .tasks import send_operation

    transaction.on_commit(lambda: send_operation.apply_async((operation_id,), countdown=delay))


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
    """Cancel any non-terminal operations and the observation of a finished FirmwareUpdate."""
    _schedule_reconcile(fw_update.endpoint.endpoint)
    cancelled = False
    for op in (fw_update.send_uri_operation, fw_update.execute_operation):
        if op is not None:
            updated = EndpointOperation.objects.filter(
                id=op.id, status__in=_CANCELLABLE_OP_STATUSES
            ).update(status=EndpointOperation.Status.CANCELLED)
            if updated:
                op.status = EndpointOperation.Status.CANCELLED
                publish_endpoint_change("operations", fw_update.endpoint)
                cancelled = True
    if cancelled and fw_update.endpoint.registered:
        _schedule_reads(fw_update.endpoint_id)


def is_abort_write(op: EndpointOperation) -> bool:
    """Return True for the empty 5/0/1 write that aborts the download of a cancelled update."""
    rt = op.resource_type
    return rt is not None and rt.object_id == 5 and rt.resource_id == 1 and op.str_value == ""


def _package_uri_writes(endpoint_id: int):
    return EndpointOperation.objects.filter(
        endpoint=endpoint_id, resource_type__object_id=5, resource_type__resource_id=1
    ).exclude(operation_type=EndpointOperation.READ)


def _open_abort_writes(endpoint_id: int):
    return _package_uri_writes(endpoint_id).filter(
        str_value="", status__in=_CANCELLABLE_OP_STATUSES
    )


def is_held_back(operation_id: int) -> bool:
    """Return True if a 5/0/1 write must wait, so that the device gets these writes in order."""
    op = (
        EndpointOperation.objects.select_related("resource_type")
        .filter(pk=operation_id, resource_type__object_id=5, resource_type__resource_id=1)
        .exclude(operation_type=EndpointOperation.READ)
        .first()
    )
    if op is None:
        return False
    if not is_abort_write(op):
        return _open_abort_writes(op.endpoint_id).filter(pk__lt=op.pk).exists()
    return (
        _package_uri_writes(op.endpoint_id)
        .filter(
            pk__lt=op.pk,
            status=EndpointOperation.Status.CANCELLED,
            last_attempt__gt=timezone.now() - timedelta(seconds=URI_WRITE_MAX_SECONDS),
        )
        .exists()
    )


def _device_may_have_uri(fw_update: FirmwareUpdate) -> bool:
    """Return True if the device can hold the Package URI and 5/0/2 was not sent."""
    status = EndpointOperation.Status
    operations = EndpointOperation.objects.select_for_update().in_bulk(
        [
            pk
            for pk in (fw_update.send_uri_operation_id, fw_update.execute_operation_id)
            if pk is not None
        ]
    )
    if fw_update.status == FirmwareUpdate.Status.PENDING:
        write = operations.get(fw_update.send_uri_operation_id)
        return write is not None and (
            write.status in (status.SENDING, status.AMBIGUOUS)
            or (write.status == status.QUEUED and write.transmit_counter > 0)
        )
    if fw_update.status == FirmwareUpdate.Status.DOWNLOADED:
        execute = operations.get(fw_update.execute_operation_id)
        return execute is None or execute.status == status.QUEUED
    return fw_update.status in (
        FirmwareUpdate.Status.URI_SENT,
        FirmwareUpdate.Status.DOWNLOADING,
    )


def _queue_abort_write(fw_update: FirmwareUpdate, actor: Actor) -> None:
    endpoint = fw_update.endpoint
    op = EndpointOperation.objects.create(
        endpoint=endpoint,
        resource_type=ResourceType.objects.get(object_id=5, resource_id=1),
        str_value="",
        operation_type="write",
        **actor.operation_fields(),
    )
    if is_held_back(op.pk):
        _schedule_operation(op.pk, URI_WRITE_MAX_SECONDS)
    else:
        _schedule_dispatch(endpoint.endpoint)
    _audit_on_commit(
        "command.queued",
        f"Queued write 5/0/1 (operation {op.id}) to abort the download of {endpoint.endpoint}",
        device_id=endpoint.endpoint,
        fota_id=fw_update.id,
        operation_id=op.id,
        operation_type="write",
        resource_path="5/0/1",
    )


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
    fw_update: FirmwareUpdate,
    reason: str = "Cancelled by user",
    *,
    cancelled_by=None,
    actor: Actor | None = None,
) -> FirmwareUpdate:
    """Cancel an active FirmwareUpdate, its pending operations, and the download on the device."""
    with transaction.atomic():
        fw_update = (
            FirmwareUpdate.objects.select_for_update(of=("self",))
            .select_related("endpoint", "firmware", "send_uri_operation", "execute_operation")
            .get(pk=fw_update.pk)
        )
        if not fw_update.is_active:
            return fw_update

        abort_download = _device_may_have_uri(fw_update)
        fw_update.status = FirmwareUpdate.Status.CANCELLED
        fw_update.failure_reason = reason
        fw_update.completed_at = timezone.now()
        fw_update.cancelled_by = cancelled_by
        fw_update.save(update_fields=[*_TERMINAL_UPDATE_FIELDS, "cancelled_by"])
        abort_pending_operations(fw_update)
        if abort_download:
            _queue_abort_write(fw_update, actor or Actor())

    _audit_on_commit(
        "fota.cancelled",
        f"Cancelled FOTA update {fw_update.id} for {fw_update.endpoint.endpoint}: {reason}",
        reason=reason,
        **_fota_fields(fw_update),
    )
    return fw_update


def _find_active_update_for_operation(op: EndpointOperation) -> FirmwareUpdate | None:
    qs = (
        FirmwareUpdate.objects.select_related(
            "endpoint", "firmware", "send_uri_operation", "execute_operation"
        )
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .filter(Q(send_uri_operation=op) | Q(execute_operation=op))
    )
    if transaction.get_connection().in_atomic_block:
        qs = qs.select_for_update(of=("self",))
    return qs.first()


def needs_version_check(fw_update: FirmwareUpdate) -> bool:
    """Return True when 3/0/3 should be evaluated for this active update."""
    if fw_update.status in (FirmwareUpdate.Status.UPDATING, FirmwareUpdate.Status.VERIFYING):
        return True
    return (
        fw_update.status == FirmwareUpdate.Status.DOWNLOADED
        and fw_update.execute_operation is not None
        and fw_update.execute_operation.status == EndpointOperation.Status.AMBIGUOUS
    )


def rebooted_since_execute(endpoint_id: str) -> bool:
    """Return True if the device has rebooted since 5/0/2 of its active update.

    Call it before GET /3, so that a reboot during the read does not count.
    """
    fw_update = (
        FirmwareUpdate.objects.select_related("execute_operation")
        .filter(endpoint__endpoint=endpoint_id, status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .first()
    )
    if fw_update is None or not needs_version_check(fw_update):
        return False
    if (
        fw_update.state == FirmwareUpdate.State.STATE_IDLE
        or fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS
    ):
        return True
    execute_op = fw_update.execute_operation
    if execute_op is None or execute_op.last_attempt is None:
        return False
    return LatestResource.objects.filter(
        endpoint=fw_update.endpoint_id,
        resource_type__object_id=10240,
        resource_type__resource_id=0,
        timestamp_created__gt=execute_op.last_attempt,
    ).exists()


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
        op.failure_reason = ""
        op.save(update_fields=["status", "timestamp_confirmed", "failure_reason"])


def is_leftover_report(
    endpoint: Endpoint, resources_by_id: dict[int, Any], reported_at: datetime
) -> bool:
    """Return True for observed state and result that belong to an earlier update.

    Writing 5/0/1 triggers a notification of /5/0, often before the device resets both values.
    """
    fw_update = get_active_update(endpoint)
    if fw_update is None or fw_update.status not in (
        FirmwareUpdate.Status.PENDING,
        FirmwareUpdate.Status.URI_SENT,
    ):
        return False
    uri_op = fw_update.send_uri_operation
    if uri_op is None or uri_op.status == EndpointOperation.Status.QUEUED:
        return True
    if uri_op.last_attempt is None:
        return False
    for resource_id in (3, 5):
        values = Resource.objects.filter(
            endpoint=endpoint,
            resource_type__object_id=5,
            resource_type__resource_id=resource_id,
            instance_id=0,
            resource_instance_id=-1,
        ).values_list("int_value", flat=True)
        before = (
            values.filter(timestamp_created__lte=uri_op.last_attempt)
            .order_by("-timestamp_created")
            .first()
        )
        if str(resources_by_id.get(resource_id, before)) != str(before):
            return False
        # A change from the write to this report shows that the device left the earlier update
        since = values.filter(
            timestamp_created__gt=uri_op.last_attempt, timestamp_created__lte=reported_at
        )
        if any(v != before for v in since):
            return False
    return True


def on_object5_report(endpoint: Endpoint, resources_by_id: dict[int, Any]) -> FirmwareUpdate | None:
    """Process all Object 5 resources from a single ingest message as one batch."""
    fw_update = get_active_update(endpoint)
    if fw_update is None:
        return None

    state_val = _parse_int(resources_by_id.get(3), _VALID_STATES, "5/0/3", endpoint)
    result_val = _parse_int(resources_by_id.get(5), _VALID_RESULTS, "5/0/5", endpoint)

    if state_val is None and result_val is None:
        return fw_update

    if (
        fw_update.status == FirmwareUpdate.Status.PENDING
        and _open_abort_writes(endpoint.pk).exists()
    ):
        log.debug(
            "fota.stale_report_ignored",
            f"Ignoring Object 5 report of {endpoint} until the previous download is aborted",
            device_id=endpoint.endpoint,
            fota_id=fw_update.id,
        )
        return fw_update

    before = (
        fw_update.status,
        fw_update.state,
        fw_update.result,
        fw_update.execute_operation_id,
        fw_update.failure_reason,
        fw_update.completed_at,
    )

    already_confirmed_result = fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS
    ignore_late_updating = (
        already_confirmed_result
        and state_val == FirmwareUpdate.State.STATE_UPDATING
        and result_val in (None, FirmwareUpdate.Result.RESULT_DEFAULT)
    )
    if state_val is not None and not ignore_late_updating:
        fw_update.state = state_val

    should_dispatch_execute = False
    should_read_device = False
    upd_log = log.bind(device_id=endpoint.endpoint, fota_id=fw_update.id)

    # 1. Process Update Result (5/0/5) first so co-reported 5/0/3 + 5/0/5 is order-independent.
    if result_val is not None and result_val == FirmwareUpdate.Result.RESULT_DEFAULT:
        if not already_confirmed_result:
            fw_update.result = result_val
    elif result_val is not None:
        # While PENDING, ignore 5/0/5 if 5/0/1 was never confirmed/sent (QUEUED or
        # AMBIGUOUS after a 504 timeout), because GET /5 reconciliation can read a
        # stale result code from a previous update. Fast failures reported while
        # 5/0/1 is actively SENDING are still accepted.
        uri_not_delivered = (
            fw_update.send_uri_operation is None
            or fw_update.send_uri_operation.status
            in (EndpointOperation.Status.QUEUED, EndpointOperation.Status.AMBIGUOUS)
        )
        execute_dispatched = (
            fw_update.execute_operation is not None
            and fw_update.execute_operation.status
            in (
                EndpointOperation.Status.SENDING,
                EndpointOperation.Status.AMBIGUOUS,
                EndpointOperation.Status.CONFIRMED,
            )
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
            in_download_state = state_val in (
                FirmwareUpdate.State.STATE_DOWNLOADING,
                FirmwareUpdate.State.STATE_DOWNLOADED,
            )
            if fw_update.status == FirmwareUpdate.Status.VERIFYING and not in_download_state:
                fw_update.result = result_val
                upd_log.info(
                    "fota.state_succeeded",
                    f"FOTA Success (5/0/5=1 after version verify) for {endpoint.endpoint} "
                    f"(update {fw_update.id})",
                )
                _confirm_if_ambiguous(fw_update.send_uri_operation)
                _confirm_if_ambiguous(fw_update.execute_operation)
                _mark_succeeded(fw_update, source="object5_result")
            elif (
                fw_update.status == FirmwareUpdate.Status.UPDATING
                or (fw_update.status == FirmwareUpdate.Status.DOWNLOADED and execute_dispatched)
            ) and not in_download_state:
                # 5/0/5=1 arrived before 3/0/3 was verified (for example a race
                # with post-reboot GET /3 or an in-place update without reboot).
                # Store result=1 and read /3 to verify 3/0/3 before SUCCEEDED.
                fw_update.result = result_val
                fw_update.status = FirmwareUpdate.Status.UPDATING
                _confirm_if_ambiguous(fw_update.send_uri_operation)
                _confirm_if_ambiguous(fw_update.execute_operation)
                should_read_device = True
                upd_log.info(
                    "fota.result_pending_version",
                    f"FOTA 5/0/5=1 received for {endpoint.endpoint} (update {fw_update.id}); "
                    "reading /3 to verify version",
                )
            else:
                upd_log.debug(
                    "fota.result_ignored",
                    f"Ignoring stale 5/0/5=1 for {endpoint} while {fw_update.status}",
                    status=fw_update.status,
                )
        else:
            fw_update.result = result_val
            label = FirmwareUpdate.Result(result_val).label
            if fw_update.status == FirmwareUpdate.Status.VERIFYING:
                expected = normalize_version(fw_update.firmware.version)
                prior_raw = _pre_update_version(endpoint, fw_update)
                prior = normalize_version(prior_raw) if prior_raw else ""
                if prior and prior != expected:
                    reason = (
                        f"Firmware rollback from '{expected}' (previous version '{prior}') "
                        f"during verification: device reported update result {result_val} "
                        f"({label})"
                    )
                else:
                    reason = (
                        f"Firmware rollback from '{expected}' during verification: "
                        f"device reported update result {result_val} ({label})"
                    )
            else:
                reason = f"Device reported update result {result_val} ({label})"
            upd_log.error(
                "fota.device_result_error",
                f"FOTA Failed (5/0/5={result_val} {label}) for {endpoint.endpoint} "
                f"(update {fw_update.id})",
                result_code=result_val,
            )
            _mark_failed(fw_update, reason, result_code=result_val)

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
            if fw_update.status != FirmwareUpdate.Status.VERIFYING:
                fw_update.status = FirmwareUpdate.Status.UPDATING
        elif state_val == FirmwareUpdate.State.STATE_IDLE:
            # IDLE in PENDING/URI_SENT is normal before download starts.
            # IDLE in DOWNLOADING, or in DOWNLOADED before 5/0/2 has ever been
            # sent (execute_operation is None or QUEUED), without a non-zero
            # 5/0/5 code indicates an unexpected abort (e.g. mid-download
            # reboot or power-cut). Once 5/0/2 is SENDING/AMBIGUOUS/CONFIRMED,
            # IDLE/0 may come from a successful MCUboot reboot before /3 is read
            # or while VERIFYING awaits 5/0/5=1 confirmation.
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
                FirmwareUpdate.Status.VERIFYING,
            ):
                upd_log.info(
                    "fota.idle_reported",
                    f"Endpoint {endpoint} reported 5/0/3=IDLE while {fw_update.status}",
                    status=fw_update.status,
                )

    after = (
        fw_update.status,
        fw_update.state,
        fw_update.result,
        fw_update.execute_operation_id,
        fw_update.failure_reason,
        fw_update.completed_at,
    )
    if after != before:
        fw_update.save()

    if should_dispatch_execute:
        _schedule_dispatch(endpoint.endpoint)
    if should_read_device:
        _schedule_device_read(endpoint.endpoint)

    return fw_update


def _pre_update_version(endpoint: Endpoint, fw_update: FirmwareUpdate) -> str | None:
    """Return the latest 3/0/3 reported at or before the update started, if any."""
    return (
        Resource.objects.filter(
            endpoint=endpoint,
            resource_type__object_id=3,
            resource_type__resource_id=3,
            instance_id=0,
            resource_instance_id=-1,
            timestamp_created__lte=fw_update.timestamp_created,
        )
        .order_by("-timestamp_created")
        .values_list("str_value", flat=True)
        .first()
    )


def _check_post_success_revert(endpoint: Endpoint, version: str) -> None:
    """Warn when a device reports its pre-update version after a SUCCEEDED update."""
    latest_update = (
        FirmwareUpdate.objects.select_related("endpoint", "firmware")
        .filter(endpoint=endpoint)
        .order_by("-timestamp_created", "-id")
        .first()
    )
    if latest_update is None or latest_update.status != FirmwareUpdate.Status.SUCCEEDED:
        return

    expected = normalize_version(latest_update.firmware.version)
    reported = normalize_version(version)
    if reported == expected:
        return

    previous_version = _pre_update_version(endpoint, latest_update)
    if not previous_version or normalize_version(previous_version) != reported:
        return

    log.warning(
        "fota.reverted_after_success",
        f"Endpoint {endpoint.endpoint} reverted to '{reported}' after SUCCEEDED update "
        f"{latest_update.id} (expected '{expected}')",
        device_id=endpoint.endpoint,
        fota_id=latest_update.id,
        expected_version=expected,
        reported_version=reported,
    )
    _audit_on_commit(
        "fota.reverted_after_success",
        f"Endpoint {endpoint.endpoint} reverted to '{reported}' after SUCCEEDED update "
        f"{latest_update.id} (expected '{expected}')",
        outcome="failure",
        expected_version=expected,
        reported_version=reported,
        **_fota_fields(latest_update),
    )


def on_device_firmware_version(
    endpoint: Endpoint,
    version: str,
    *,
    from_registration_read: bool = False,
    rebooted: bool = False,
) -> FirmwareUpdate | None:
    """Evaluate 3/0/3 Firmware Version against an active FirmwareUpdate.

    Before the reboot (see rebooted_since_execute), a mismatch is the old version.
    """
    if not from_registration_read:
        return None

    fw_update = get_active_update(endpoint)
    if fw_update is None:
        _check_post_success_revert(endpoint, version)
        return None

    if not needs_version_check(fw_update):
        return fw_update

    expected = normalize_version(fw_update.firmware.version)
    reported = normalize_version(version)
    upd_log = log.bind(device_id=endpoint.endpoint, fota_id=fw_update.id)
    if expected == reported:
        _confirm_if_ambiguous(fw_update.execute_operation)
        if fw_update.result == FirmwareUpdate.Result.RESULT_SUCCESS:
            upd_log.info(
                "fota.version_matched",
                f"FOTA Success (3/0/3 verified with 5/0/5=1) for {endpoint.endpoint}: {version}",
                firmware_version=version,
            )
            _mark_succeeded(fw_update, source="object5_and_version")
            fw_update.save()
        elif fw_update.status != FirmwareUpdate.Status.VERIFYING:
            fw_update.status = FirmwareUpdate.Status.VERIFYING
            upd_log.info(
                "fota.verifying",
                f"FOTA update {fw_update.id} booted '{version}' on {endpoint.endpoint}; "
                "awaiting confirmation (5/0/5=1)",
                firmware_version=version,
            )
            _audit_on_commit(
                "fota.verifying",
                f"FOTA update {fw_update.id} booted target version '{version}' on "
                f"{endpoint.endpoint}; awaiting confirmation (5/0/5=1)",
                **_fota_fields(fw_update),
            )
            fw_update.save()
    else:
        if fw_update.status == FirmwareUpdate.Status.VERIFYING:
            upd_log.error(
                "fota.reverted",
                f"FOTA Failed (reverted before confirmation) for {endpoint.endpoint}: "
                f"expected '{expected}', reported '{reported}'",
                expected_version=expected,
                reported_version=reported,
            )
            reason = (
                f"Firmware rollback: device booted '{expected}' and reverted to "
                f"'{reported}' before confirmation"
            )
            if fw_update.result not in (
                FirmwareUpdate.Result.RESULT_DEFAULT,
                FirmwareUpdate.Result.RESULT_SUCCESS,
            ):
                label = fw_update.get_result_display()
                reason = f"{reason} (update result {fw_update.result} {label})"
            _mark_failed(fw_update, reason)
        elif not rebooted:
            upd_log.info(
                "fota.version_before_reboot",
                f"Ignoring 3/0/3 '{reported}' of {endpoint.endpoint} before its reboot",
                reported_version=reported,
            )
            return fw_update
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


def fota_deadline_seconds(fw_update: FirmwareUpdate) -> int | None:
    """Return the inactivity deadline in seconds for an active update, or None for PENDING."""
    base_by_status = {
        FirmwareUpdate.Status.URI_SENT: settings.FOTA_TIMEOUT_URI_SENT_SECONDS,
        FirmwareUpdate.Status.DOWNLOADING: settings.FOTA_TIMEOUT_DOWNLOADING_SECONDS,
        FirmwareUpdate.Status.DOWNLOADED: settings.FOTA_TIMEOUT_DOWNLOADED_SECONDS,
        FirmwareUpdate.Status.UPDATING: settings.FOTA_TIMEOUT_UPDATING_SECONDS,
        FirmwareUpdate.Status.VERIFYING: settings.FOTA_TIMEOUT_VERIFYING_SECONDS,
    }
    base = base_by_status.get(fw_update.status)
    if base is None:
        return None
    if fw_update.endpoint.uses_queue_mode:
        lifetime = fw_update.endpoint.lifetime or DEFAULT_QUEUE_MODE_LIFETIME_SECONDS
        return max(base, 2 * lifetime)
    return base


def fail_timed_out_update(
    update_id: int,
    *,
    expected_status: str,
    timeout_seconds: int,
    now=None,
) -> bool:
    """Fail an active update if it is still stuck in expected_status past its deadline."""
    now = now or timezone.now()
    with transaction.atomic():
        fw_update = (
            FirmwareUpdate.objects.select_for_update(of=("self",))
            .select_related("endpoint", "firmware", "send_uri_operation", "execute_operation")
            .filter(pk=update_id, status=expected_status)
            .first()
        )
        if fw_update is None or not fw_update.is_active:
            return False
        if now - fw_update.timestamp_updated < timedelta(seconds=timeout_seconds):
            return False
        reason = f"Update timed out in {fw_update.status} after {timeout_seconds}s without progress"
        log.warning(
            "fota.deadline_expired",
            f"FOTA update {fw_update.id} timed out for {fw_update.endpoint.endpoint}: {reason}",
            device_id=fw_update.endpoint.endpoint,
            fota_id=fw_update.id,
            status=fw_update.status,
            timeout_seconds=timeout_seconds,
        )
        _mark_failed(fw_update, reason, save=True)
        return True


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
        op.failure_reason = max_retries_reason
        op.save(update_fields=["status", "failure_reason"])
        on_operation_failed(op, reason=max_retries_reason)
    else:
        op.status = EndpointOperation.Status.QUEUED
        op.failure_reason = ""
        op.coap_code = ""
        op.save(update_fields=["status", "failure_reason", "coap_code"])
        _schedule_dispatch(endpoint_id)


def reconcile_object5_from_read(
    endpoint: Endpoint,
    resources_by_id: dict[int, Any],
    *,
    requeue_ambiguous: bool = True,
) -> FirmwareUpdate | None:
    """Reconcile an active FirmwareUpdate (and any AMBIGUOUS FOTA ops) from a GET /5 read."""
    fw_update = on_object5_report(endpoint, resources_by_id)
    if fw_update is None or not fw_update.is_active or not requeue_ambiguous:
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
