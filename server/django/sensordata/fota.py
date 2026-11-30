#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
from typing import Any

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Endpoint, EndpointOperation, Firmware, FirmwareUpdate, Resource, ResourceType

logger = logging.getLogger(__name__)

MAX_PACKAGE_URI_LENGTH = 255
MAX_WRITE_RETRIES = 3


def normalize_version(version: str) -> str:
    """Normalize firmware version string for comparison.

    Zephyr firmware may report versions with underscores where the server
    stores them with hyphens (e.g. 'v0.9.13_dev1' vs 'v0.9.13-dev1').
    """
    return version.strip().replace("_", "-").lower()


def get_active_update(endpoint: Endpoint) -> FirmwareUpdate | None:
    """Return the active FirmwareUpdate for an endpoint, if any."""
    qs = FirmwareUpdate.objects.select_related(
        "firmware", "send_uri_operation", "execute_operation"
    ).filter(endpoint=endpoint, status__in=FirmwareUpdate.ACTIVE_STATUSES)
    if transaction.get_connection().in_atomic_block:
        qs = qs.select_for_update()
    return qs.first()


def abort_pending_operations(fw_update: FirmwareUpdate) -> None:
    """Cancel any non-terminal operations owned by a FirmwareUpdate."""
    cancellable = (
        EndpointOperation.Status.QUEUED,
        EndpointOperation.Status.SENDING,
        EndpointOperation.Status.AMBIGUOUS,
    )
    for op in (fw_update.send_uri_operation, fw_update.execute_operation):
        if op is not None and op.status in cancellable:
            op.status = EndpointOperation.Status.CANCELLED
            op.save(update_fields=["status"])


def start_firmware_update(endpoint: Endpoint, firmware: Firmware) -> FirmwareUpdate:
    """Atomically create an active FirmwareUpdate and schedule Package URI dispatch."""
    from .tasks import process_pending_operations

    if firmware.is_deleted:
        raise ValidationError("Cannot start an update with a deleted firmware.")

    package_uri = firmware.get_package_uri()
    if len(package_uri) > MAX_PACKAGE_URI_LENGTH:
        raise ValidationError(
            f"Package URI length ({len(package_uri)}) exceeds LwM2M 5/0/1 limit "
            f"of {MAX_PACKAGE_URI_LENGTH} characters."
        )

    try:
        with transaction.atomic():
            if FirmwareUpdate.objects.filter(
                endpoint=endpoint, status__in=FirmwareUpdate.ACTIVE_STATUSES
            ).exists():
                raise ValidationError("An active update with this endpoint already exists.")

            uri_rt = ResourceType.objects.get(object_id=5, resource_id=1)
            send_resource = Resource.objects.create(
                endpoint=endpoint,
                resource_type=uri_rt,
                str_value=package_uri,
            )
            send_op = EndpointOperation.objects.create(
                resource=send_resource,
                operation_type="write",
            )
            fw_update = FirmwareUpdate.objects.create(
                endpoint=endpoint,
                firmware=firmware,
                status=FirmwareUpdate.Status.PENDING,
                send_uri_operation=send_op,
            )
            endpoint_id = endpoint.endpoint
            transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))
    except IntegrityError as exc:
        raise ValidationError("An active update with this endpoint already exists.") from exc

    return fw_update


def cancel_firmware_update(
    fw_update: FirmwareUpdate, reason: str = "Cancelled by user"
) -> FirmwareUpdate:
    """Cancel an active FirmwareUpdate server-side and abort pending operations."""
    with transaction.atomic():
        fw_update = FirmwareUpdate.objects.select_related(
            "send_uri_operation", "execute_operation"
        ).get(pk=fw_update.pk)
        if not fw_update.is_active:
            return fw_update

        fw_update.status = FirmwareUpdate.Status.CANCELLED
        fw_update.failure_reason = reason
        fw_update.completed_at = timezone.now()
        fw_update.save(
            update_fields=["status", "failure_reason", "completed_at", "timestamp_updated"]
        )
        abort_pending_operations(fw_update)

    return fw_update


def _find_active_update_for_operation(op: EndpointOperation) -> FirmwareUpdate | None:
    return (
        FirmwareUpdate.objects.select_related("send_uri_operation", "execute_operation")
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .filter(send_uri_operation=op)
        .first()
        or FirmwareUpdate.objects.select_related("send_uri_operation", "execute_operation")
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .filter(execute_operation=op)
        .first()
    )


def on_operation_confirmed(op: EndpointOperation) -> None:
    """Advance FirmwareUpdate status when a FOTA command is confirmed by the device."""
    fw_update = _find_active_update_for_operation(op)
    if fw_update is None:
        return

    if (
        fw_update.send_uri_operation_id == op.id
        and fw_update.status == FirmwareUpdate.Status.PENDING
    ):
        fw_update.status = FirmwareUpdate.Status.URI_SENT
        fw_update.save(update_fields=["status", "timestamp_updated"])
    elif (
        fw_update.execute_operation_id == op.id
        and fw_update.status == FirmwareUpdate.Status.DOWNLOADED
    ):
        fw_update.status = FirmwareUpdate.Status.UPDATING
        fw_update.save(update_fields=["status", "timestamp_updated"])


def on_operation_failed(op: EndpointOperation, reason: str = "") -> None:
    """Mark an active FirmwareUpdate as FAILED when one of its operations fails."""
    fw_update = _find_active_update_for_operation(op)
    if fw_update is None:
        return

    logger.warning(
        "Operation %s failed -- marking FirmwareUpdate %s as FAILED.", op.id, fw_update.id
    )
    fw_update.status = FirmwareUpdate.Status.FAILED
    fw_update.failure_reason = reason or f"Operation {op.id} failed"
    fw_update.completed_at = timezone.now()
    fw_update.save(update_fields=["status", "failure_reason", "completed_at", "timestamp_updated"])
    abort_pending_operations(fw_update)


def _parse_int(value: Any, valid_values: set[int], label: str, endpoint: Endpoint) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except TypeError, ValueError:
        logger.warning("Ignoring non-integer %s value %r from %s", label, value, endpoint)
        return None
    if parsed not in valid_values:
        logger.warning("Ignoring out-of-range %s value %s from %s", label, parsed, endpoint)
        return None
    return parsed


def _confirm_if_ambiguous(op: EndpointOperation | None) -> None:
    if op is not None and op.status == EndpointOperation.Status.AMBIGUOUS:
        op.status = EndpointOperation.Status.CONFIRMED
        op.save(update_fields=["status"])


def on_object5_report(endpoint: Endpoint, resources_by_id: dict[int, Any]) -> FirmwareUpdate | None:
    """Process all Object 5 resources from a single ingest message as one batch."""
    from .tasks import process_pending_operations

    fw_update = get_active_update(endpoint)
    if fw_update is None:
        return None

    valid_states = {choice.value for choice in FirmwareUpdate.State}
    valid_results = {choice.value for choice in FirmwareUpdate.Result}

    state_val = _parse_int(resources_by_id.get(3), valid_states, "5/0/3", endpoint)
    result_val = _parse_int(resources_by_id.get(5), valid_results, "5/0/5", endpoint)

    if state_val is None and result_val is None:
        return fw_update

    if state_val is not None:
        fw_update.state = state_val
    if result_val is not None:
        fw_update.result = result_val

    should_dispatch_execute = False

    # 1. Process Update Result (5/0/5) first so co-reported 5/0/3 + 5/0/5 is order-independent.
    if result_val is not None and result_val != FirmwareUpdate.Result.RESULT_DEFAULT:
        if fw_update.status == FirmwareUpdate.Status.PENDING:
            logger.debug(
                "Ignoring stale 5/0/5=%s for %s while FirmwareUpdate %s is still PENDING",
                result_val,
                endpoint,
                fw_update.id,
            )
        elif result_val == FirmwareUpdate.Result.RESULT_SUCCESS:
            logger.info("FOTA Success (5/0/5=1) for %s (update %s)", endpoint, fw_update.id)
            _confirm_if_ambiguous(fw_update.send_uri_operation)
            _confirm_if_ambiguous(fw_update.execute_operation)
            fw_update.status = FirmwareUpdate.Status.SUCCEEDED
            fw_update.completed_at = timezone.now()
            abort_pending_operations(fw_update)
        else:
            label = FirmwareUpdate.Result(result_val).label
            logger.error(
                "FOTA Failed (5/0/5=%s %s) for %s (update %s)",
                result_val,
                label,
                endpoint,
                fw_update.id,
            )
            fw_update.status = FirmwareUpdate.Status.FAILED
            fw_update.failure_reason = f"Device reported update result {result_val} ({label})"
            fw_update.completed_at = timezone.now()
            abort_pending_operations(fw_update)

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
                exec_res = Resource.objects.create(endpoint=endpoint, resource_type=exec_rt)
                exec_op = EndpointOperation.objects.create(
                    resource=exec_res,
                    operation_type="execute",
                )
                fw_update.execute_operation = exec_op
                should_dispatch_execute = True
        elif state_val == FirmwareUpdate.State.STATE_UPDATING:
            _confirm_if_ambiguous(fw_update.send_uri_operation)
            _confirm_if_ambiguous(fw_update.execute_operation)
            fw_update.status = FirmwareUpdate.Status.UPDATING
        elif state_val == FirmwareUpdate.State.STATE_IDLE:
            # IDLE in PENDING/URI_SENT is normal before download starts.
            # IDLE in DOWNLOADING/DOWNLOADED/UPDATING without a 5/0/5 code is logged
            # and left for subsequent 5/0/5 or registration /3 read to resolve.
            if fw_update.status in (
                FirmwareUpdate.Status.DOWNLOADING,
                FirmwareUpdate.Status.DOWNLOADED,
                FirmwareUpdate.Status.UPDATING,
            ):
                logger.info(
                    "Endpoint %s reported 5/0/3=IDLE while FirmwareUpdate %s is %s",
                    endpoint,
                    fw_update.id,
                    fw_update.status,
                )

    fw_update.save()

    if should_dispatch_execute:
        endpoint_id = endpoint.endpoint
        transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))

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
    if expected == reported:
        logger.info("FOTA Success (3/0/3 version match) for %s: %s", endpoint, version)
        _confirm_if_ambiguous(fw_update.execute_operation)
        fw_update.status = FirmwareUpdate.Status.SUCCEEDED
        fw_update.completed_at = timezone.now()
        abort_pending_operations(fw_update)
    else:
        logger.error(
            "FOTA Failed (3/0/3 version mismatch) for %s: expected '%s', reported '%s'",
            endpoint,
            expected,
            reported,
        )
        fw_update.status = FirmwareUpdate.Status.FAILED
        fw_update.failure_reason = (
            f"Version mismatch after reboot: expected '{expected}', got '{reported}'"
        )
        fw_update.completed_at = timezone.now()
        abort_pending_operations(fw_update)

    fw_update.save()
    return fw_update


def _reconcile_ambiguous_op(
    op: EndpointOperation | None,
    *,
    device_unchanged: bool,
    endpoint_id: str,
    max_retries_reason: str,
) -> None:
    from .tasks import process_pending_operations

    if op is None or op.status != EndpointOperation.Status.AMBIGUOUS or not device_unchanged:
        return
    if op.transmit_counter >= MAX_WRITE_RETRIES:
        op.status = EndpointOperation.Status.FAILED
        op.save(update_fields=["status"])
        on_operation_failed(op, reason=max_retries_reason)
    else:
        op.status = EndpointOperation.Status.QUEUED
        op.save(update_fields=["status"])
        transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))


def reconcile_object5_from_read(
    endpoint: Endpoint, resources_by_id: dict[int, Any]
) -> FirmwareUpdate | None:
    """Reconcile an active FirmwareUpdate (and any AMBIGUOUS FOTA ops) from a GET /5 read."""
    fw_update = on_object5_report(endpoint, resources_by_id)
    if fw_update is None or not fw_update.is_active:
        return fw_update

    _reconcile_ambiguous_op(
        fw_update.send_uri_operation,
        device_unchanged=(fw_update.state == FirmwareUpdate.State.STATE_IDLE),
        endpoint_id=endpoint.endpoint,
        max_retries_reason="Package URI write timed out and device remained IDLE after max retries",
    )
    _reconcile_ambiguous_op(
        fw_update.execute_operation,
        device_unchanged=(
            fw_update.state == FirmwareUpdate.State.STATE_DOWNLOADED
            and fw_update.result == FirmwareUpdate.Result.RESULT_DEFAULT
        ),
        endpoint_id=endpoint.endpoint,
        max_retries_reason="Execute timed out and device remained DOWNLOADED after max retries",
    )
    return fw_update
