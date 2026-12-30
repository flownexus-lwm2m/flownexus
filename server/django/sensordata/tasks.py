#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
import os
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

import requests
from celery import shared_task
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from requests import RequestException
from rest_framework.exceptions import ValidationError

from core.db import release_db_connections
from core.logging import get_logger, get_request_id, log_context

from .fota import (
    fail_timed_out_update,
    fota_deadline_seconds,
    is_abort_write,
    is_held_back,
    on_operation_confirmed,
    on_operation_failed,
    rebooted_since_execute,
    reconcile_object5_from_read,
)
from .live_events import publish_endpoint_change, publish_reachability_changes
from .models import (
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    FleetFirmwareSnapshot,
    FleetReachabilitySnapshot,
    Observation,
    Site,
)

# Check if we run in a container or locally
LESHAN_URI = os.getenv("LESHAN_URI", "http://0.0.0.0:8080") + "/api"


log = get_logger(__name__)


# Seconds Leshan waits for the device; HTTP waits a little longer
DEVICE_TIMEOUT = 5
STALE_SENDING_SECONDS = DEVICE_TIMEOUT + 30
MAX_ATTEMPTS = 3
FIRMWARE_INSTANCE = "/5/0"


def _client_url(endpoint_id: str, path: str) -> str:
    """Build a Leshan command API URL for an endpoint resource or object path.

    Preserve ':' (valid RFC 3986 pchar used in LwM2M URN endpoint names such as
    ``urn:imei:...``) while percent-encoding path separators and special chars.
    """
    return f"{LESHAN_URI}/clients/{quote(endpoint_id, safe=':')}/{path}"


def _transport_params(transport_security: str | None) -> dict[str, str]:
    """Make Leshan refuse the command if a DTLS endpoint is registered in plaintext."""
    if transport_security == Endpoint.TransportSecurity.DTLS_X509:
        return {"transport": transport_security}
    return {}


def _read_params(endpoint_id: str) -> dict[str, str | int]:
    transport = (
        Endpoint.objects.filter(endpoint=endpoint_id)
        .values_list("transport_security", flat=True)
        .first()
    )
    return {"timeout": DEVICE_TIMEOUT, **_transport_params(transport)}


def _response_coap_code(response) -> str | None:
    """Return the CoAP code string from a Leshan JSON body if present."""
    try:
        code = response.json().get("code")
    except AttributeError, ValueError:
        return None
    return code if isinstance(code, str) else None


def _device_rejection(response) -> str | None:
    """Return the CoAP error code if the device rejected the request.

    Leshan answers 502 with the CoAP code in the body for a device error
    (doc/source/reference/leshan_contract.rst).
    """
    if response.status_code != 502:
        return None
    return _response_coap_code(response)


def _is_fota_package_uri_write(resource_type) -> bool:
    return resource_type.object_id == 5 and resource_type.resource_id == 1


def _is_fota_execute(resource_type) -> bool:
    return resource_type.object_id == 5 and resource_type.resource_id == 2


def _leshan_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    request_id = get_request_id()
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


@shared_task
def send_operation(endpointOperation_id: int) -> None:
    if is_held_back(endpointOperation_id):
        log.debug(
            "command.held_back",
            f"Operation {endpointOperation_id} waits for an earlier 5/0/1 write",
            operation_id=endpointOperation_id,
        )
        return
    now = timezone.now()
    claimed = EndpointOperation.objects.filter(
        id=endpointOperation_id,
        status=EndpointOperation.Status.QUEUED,
    ).update(status=EndpointOperation.Status.SENDING, last_attempt=now)
    if not claimed:
        log.debug(
            "command.claim_skipped",
            f"Operation {endpointOperation_id} is not QUEUED; skipping",
            operation_id=endpointOperation_id,
        )
        return

    e_ops = EndpointOperation.objects.select_related("resource_type", "endpoint").get(
        id=endpointOperation_id
    )
    publish_endpoint_change("operations", e_ops.endpoint)

    resource_type = e_ops.resource_type
    ep = e_ops.endpoint.endpoint
    with log_context(device_id=ep):
        _execute_claimed_operation(e_ops, resource_type, ep)


def _execute_claimed_operation(e_ops: EndpointOperation, resource_type, ep: str) -> None:
    is_execute = resource_type.data_type == "NONE"
    path = f"{resource_type.object_id}/{e_ops.instance_id}/{resource_type.resource_id}"
    op_log = log.bind(
        device_id=ep,
        operation_id=e_ops.id,
        resource_path=path,
        actor=e_ops.actor or None,
    )
    op_log.debug("command.sending", f"Sending operation {e_ops.id} to endpoint {ep}")
    url = _client_url(ep, path)
    params = {
        "timeout": DEVICE_TIMEOUT,
        "format": "CBOR",
        **_transport_params(e_ops.endpoint.transport_security),
    }
    headers = _leshan_headers({"Content-Type": "application/json"})
    value = e_ops.get_value()
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).hex()
    data = {
        "id": resource_type.resource_id,
        "kind": "singleResource",
        "value": value,
        "type": resource_type.data_type,
    }

    if _is_fota_execute(resource_type):
        fota_id = (
            FirmwareUpdate.objects.filter(execute_operation=e_ops)
            .values_list("id", flat=True)
            .first()
        )
        op_log.audit(
            "fota.execute_sent",
            f"Sending FOTA execute (operation {e_ops.id}) to {ep}",
            fota_id=fota_id,
        )

    # Return the DB connection to the pool before blocking on the Leshan HTTP call.
    release_db_connections()

    # NONE type means this resource is an execute command (POST without body).
    response = None
    timed_out = False
    start_time = time.monotonic()
    try:
        if is_execute:
            response = requests.post(
                url, params=params, headers=headers, timeout=DEVICE_TIMEOUT + 5
            )
        else:
            response = requests.put(
                url, params=params, headers=headers, json=data, timeout=DEVICE_TIMEOUT + 5
            )
    except requests.Timeout as e:
        timed_out = True
        op_log.warning(
            "command.leshan_timeout",
            f"Leshan request for operation {e_ops.id} timed out: {e}",
        )
    except RequestException as e:
        op_log.error(
            "command.leshan_error",
            f"Leshan request for operation {e_ops.id} failed: {e}",
        )
    duration_ms = (time.monotonic() - start_time) * 1000.0

    status_code = response.status_code if response is not None else None
    rounded_duration_ms = round(duration_ms, 2)
    failure_reason = ""
    coap_code = None
    deferred = False
    should_reconcile_object5 = False
    res_log = op_log.bind(status_code=status_code, duration_ms=duration_ms)

    if status_code is not None and 200 <= status_code < 300:
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.CONFIRMED
        coap_code = _response_coap_code(response)
    elif response is not None and (code := _device_rejection(response)):
        coap_code = code
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.FAILED
        failure_reason = f"Device rejected command with CoAP {code}"
    elif status_code == 400:
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.FAILED
        failure_reason = f"Leshan rejected command (400): {response.text}"
    elif status_code in (404, 503):
        # Device is unregistered (404) or sleeping/offline (503). Keep QUEUED
        # without burning retry attempts; next registration/update will dispatch it.
        deferred = True
        res_log.info(
            "command.deferred",
            f"Operation {e_ops.id} ({path}) deferred for {ep} (HTTP {status_code})",
        )
        e_ops.status = e_ops.Status.QUEUED
    elif (status_code == 504 or timed_out) and (
        is_execute or (_is_fota_package_uri_write(resource_type) and not is_abort_write(e_ops))
    ):
        # Ambiguous timeout: device may have already received/applied the command.
        # Never blindly retry Execute or FOTA 5/0/1; mark AMBIGUOUS and reconcile via /5.
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.AMBIGUOUS
        failure_reason = (
            "Leshan request timed out"
            if timed_out
            else "Device did not respond within timeout (HTTP 504)"
        )
        if resource_type.object_id == 5:
            should_reconcile_object5 = True
    else:
        e_ops.transmit_counter += 1
        if e_ops.transmit_counter >= MAX_ATTEMPTS:
            e_ops.status = e_ops.Status.FAILED
            if timed_out:
                failure_reason = (
                    f"Command timed out after {e_ops.transmit_counter} attempts (request timed out)"
                )
            elif status_code == 504:
                failure_reason = (
                    f"Command timed out after {e_ops.transmit_counter} attempts (last HTTP 504)"
                )
            else:
                failure_reason = (
                    f"Command failed after {e_ops.transmit_counter} attempts "
                    f"(last HTTP {status_code})"
                )
        else:
            res_log.warning(
                "command.retry_scheduled",
                f"Operation {e_ops.id} ({path}) not delivered to {ep} (HTTP {status_code}); "
                f"retrying ({e_ops.transmit_counter}/{MAX_ATTEMPTS})",
            )
            e_ops.status = e_ops.Status.QUEUED

    with transaction.atomic():
        fields = {
            "status": e_ops.status,
            "transmit_counter": e_ops.transmit_counter,
        }
        if not deferred:
            e_ops.failure_reason = fields["failure_reason"] = failure_reason
            e_ops.coap_code = fields["coap_code"] = coap_code or ""
            e_ops.duration_ms = fields["duration_ms"] = rounded_duration_ms
        if e_ops.status == EndpointOperation.Status.CONFIRMED:
            e_ops.timestamp_confirmed = fields["timestamp_confirmed"] = timezone.now()
        updated = EndpointOperation.objects.filter(
            id=e_ops.id, status=EndpointOperation.Status.SENDING
        ).update(**fields)
        if not updated:
            op_log.info(
                "command.in_flight_changed",
                f"Operation {e_ops.id} status changed while in flight; skipping update",
            )
            return
        publish_endpoint_change("operations", e_ops.endpoint)
        if e_ops.status == EndpointOperation.Status.CONFIRMED:
            on_operation_confirmed(e_ops)
        elif e_ops.status == EndpointOperation.Status.FAILED:
            on_operation_failed(e_ops, reason=failure_reason)

    audit_log = res_log.bind(operation_type=e_ops.operation_type)
    if e_ops.status == EndpointOperation.Status.CONFIRMED:
        audit_log.audit(
            "command.confirmed",
            f"Command {e_ops.operation_type} {path} confirmed by {ep}",
        )
    elif e_ops.status == EndpointOperation.Status.AMBIGUOUS:
        audit_log.audit(
            "command.ambiguous",
            f"Command {e_ops.operation_type} {path} timed out for {ep}; marked AMBIGUOUS",
            outcome="failure",
        )
    elif e_ops.status == EndpointOperation.Status.FAILED:
        audit_event = (
            "command.rejected"
            if (coap_code is not None or status_code == 400)
            else "command.failed"
        )
        audit_log.audit(
            audit_event,
            f"Command {e_ops.operation_type} {path} failed for {ep}: {failure_reason}",
            outcome="failure",
            coap_code=coap_code,
            reason=failure_reason,
        )

    if should_reconcile_object5:
        read_firmware_object.delay(ep)
    if is_abort_write(e_ops) and e_ops.status != EndpointOperation.Status.QUEUED:
        reconcile_observations.delay(ep)  # sends the Package URI of a new update


REACHABILITY_SWEEP_OVERLAP_SECONDS = 5.0


def publish_reachability_transitions(*, now=None) -> int:
    """Publish the endpoints whose derived state changed in the last sweep interval."""
    from .services import reachability_transitions

    now = now or timezone.now()
    window = timedelta(
        seconds=float(settings.REACHABILITY_SWEEP_SECONDS) + REACHABILITY_SWEEP_OVERLAP_SECONDS
    )
    return publish_reachability_changes(reachability_transitions(now=now, window=window))


@shared_task
def sweep_reachability_changes() -> int:
    """Periodic Celery beat task for online -> sleeping/offline transitions."""
    return publish_reachability_transitions()


@shared_task
def sweep_fota_deadlines(*, now=None) -> int:
    """Periodic Celery beat task: reconcile and fail active updates past their deadline."""
    now = now or timezone.now()
    active_updates = list(
        FirmwareUpdate.objects.select_related("endpoint", "firmware")
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .exclude(status=FirmwareUpdate.Status.PENDING)
    )
    failed = 0
    for fw_update in active_updates:
        timeout_seconds = fota_deadline_seconds(fw_update)
        if timeout_seconds is None:
            continue
        if now - fw_update.timestamp_updated < timedelta(seconds=timeout_seconds):
            continue

        endpoint_id = fw_update.endpoint.endpoint
        orig_status = fw_update.status
        if orig_status in (
            FirmwareUpdate.Status.URI_SENT,
            FirmwareUpdate.Status.DOWNLOADING,
            FirmwareUpdate.Status.DOWNLOADED,
        ):
            read_firmware_object(endpoint_id, requeue_ambiguous=False)
        elif orig_status == FirmwareUpdate.Status.UPDATING:
            if (
                read_device_object(endpoint_id)
                and FirmwareUpdate.objects.filter(pk=fw_update.pk, status=orig_status).exists()
            ):
                read_firmware_object(endpoint_id, requeue_ambiguous=False)
        elif orig_status == FirmwareUpdate.Status.VERIFYING:
            if (
                read_firmware_object(endpoint_id, requeue_ambiguous=False)
                and FirmwareUpdate.objects.filter(pk=fw_update.pk, status=orig_status).exists()
            ):
                read_device_object(endpoint_id)

        if fail_timed_out_update(
            fw_update.pk,
            expected_status=orig_status,
            timeout_seconds=timeout_seconds,
            now=now,
        ):
            failed += 1
    return failed


SNAPSHOT_COUNTS = ("total", "online", "sleeping", "offline", "never", "anomalies")


@shared_task
def snapshot_fleet_state() -> int:
    """Periodic Celery beat task: store the fleet state and firmware versions per active site."""
    from .services import site_firmware_counts, site_fleet_counts

    now = timezone.now()
    counts = site_fleet_counts(now=now)
    firmware = site_firmware_counts()
    site_ids = list(Site.objects.filter(is_active=True).values_list("pk", flat=True))
    reachability = []
    versions = []
    for site_id in site_ids:
        row = counts.get(site_id, {})
        reachability.append(
            FleetReachabilitySnapshot(
                site_id=site_id,
                captured_at=now,
                **{name: row.get(name, 0) for name in SNAPSHOT_COUNTS},
            )
        )
        versions.extend(
            FleetFirmwareSnapshot(
                site_id=site_id, captured_at=now, firmware_version=version, endpoint_count=n
            )
            for version, n in firmware.get(site_id, {}).items()
        )
    with transaction.atomic():
        FleetReachabilitySnapshot.objects.bulk_create(reachability)
        FleetFirmwareSnapshot.objects.bulk_create(versions)
    return len(reachability)


@shared_task
def read_device_object(endpoint_id: str) -> bool:
    """Read the Device object (3) after a registration and store it."""

    from .ingest import IngestError, Source, ingest_composite
    from .serializers.ingest import CompositeResourceSerializer

    with log_context(device_id=endpoint_id):
        params = _read_params(endpoint_id)
        source = (
            Source.REBOOT_READ if rebooted_since_execute(endpoint_id) else Source.REGISTRATION_READ
        )
        release_db_connections()
        url = _client_url(endpoint_id, "3")
        headers = _leshan_headers()
        try:
            response = requests.get(url, params=params, headers=headers, timeout=DEVICE_TIMEOUT + 5)
        except RequestException as e:
            log.error("device.read_object3_failed", f"Reading /3 from {endpoint_id} failed: {e}")
            return False
        if response.status_code != 200:
            log.error(
                "device.read_object3_failed",
                f"Reading /3 from {endpoint_id} failed: {response.status_code} {response.text}",
                status_code=response.status_code,
            )
            return False

        body = response.json()
        serializer = CompositeResourceSerializer(
            data={"ep": endpoint_id, "val": {"/3": body["content"]}}
        )
        if not serializer.is_valid():
            log.error(
                "device.read_object3_invalid",
                f"Invalid /3 content from {endpoint_id}",
                errors=serializer.errors,
            )
            return False
        try:
            with transaction.atomic():
                ingest_composite(
                    endpoint_id,
                    serializer.validated_data["val"],
                    source=source,
                    timestamp=_parse_received_at(body),
                )
        except IngestError as exc:
            log.error(
                "device.read_object3_invalid",
                f"Invalid /3 content from {endpoint_id}",
                errors=str(exc),
            )
            return False
        return True


@shared_task
def read_firmware_object(endpoint_id: str, *, requeue_ambiguous: bool = True) -> bool:
    """Read the Firmware Update object (5) to reconcile FOTA state."""

    from .ingest import IngestError, Source, ingest_composite
    from .serializers.ingest import CompositeResourceSerializer

    with log_context(device_id=endpoint_id):
        params = _read_params(endpoint_id)
        release_db_connections()
        url = _client_url(endpoint_id, "5")
        headers = _leshan_headers()
        try:
            response = requests.get(url, params=params, headers=headers, timeout=DEVICE_TIMEOUT + 5)
        except RequestException as e:
            log.error("device.read_object5_failed", f"Reading /5 from {endpoint_id} failed: {e}")
            return False
        if response.status_code != 200:
            log.info(
                "device.read_object5_deferred",
                f"Reading /5 from {endpoint_id} did not succeed: "
                f"{response.status_code} {response.text}",
                status_code=response.status_code,
            )
            return False

        body = response.json()
        content = body.get("content")
        if not isinstance(content, dict):
            log.error(
                "device.read_object5_invalid",
                f"Invalid /5 response from {endpoint_id}: missing content",
            )
            return False

        serializer = CompositeResourceSerializer(data={"ep": endpoint_id, "val": {"/5": content}})
        if not serializer.is_valid():
            log.error(
                "device.read_object5_invalid",
                f"Invalid /5 content from {endpoint_id}",
                errors=serializer.errors,
            )
            return False

        resources_by_id = {}
        for instance in content.get("instances", []):
            if instance.get("id") == 0:
                for res in instance.get("resources", []):
                    if res.get("kind") == "singleResource" and "id" in res and "value" in res:
                        resources_by_id[res["id"]] = res["value"]

        try:
            with transaction.atomic():
                endpoint = ingest_composite(
                    endpoint_id,
                    serializer.validated_data["val"],
                    source=Source.FIRMWARE_READ,
                    timestamp=_parse_received_at(body),
                )
                reconcile_object5_from_read(
                    endpoint, resources_by_id, requeue_ambiguous=requeue_ambiguous
                )
        except IngestError as exc:
            log.error(
                "device.read_object5_invalid",
                f"Invalid /5 content from {endpoint_id}",
                errors=str(exc),
            )
            return False
        return True


def _recover_stale_sending_operations(endpoint: Endpoint) -> None:
    """Recover operations stuck in SENDING after a worker crash."""
    cutoff = timezone.now() - timedelta(seconds=STALE_SENDING_SECONDS)
    stale_ops = EndpointOperation.objects.select_related("resource_type").filter(
        endpoint=endpoint,
        status=EndpointOperation.Status.SENDING,
        last_attempt__lt=cutoff,
    )
    for op in stale_ops:
        rt = op.resource_type
        new_counter = op.transmit_counter + 1
        resource_path = f"{rt.object_id}/{op.instance_id}/{rt.resource_id}"
        if rt.data_type == "NONE" or (_is_fota_package_uri_write(rt) and not is_abort_write(op)):
            new_status = EndpointOperation.Status.AMBIGUOUS
            stale_reason = "Recovered stale SENDING operation as AMBIGUOUS"
        elif new_counter >= MAX_ATTEMPTS:
            new_status = EndpointOperation.Status.FAILED
            stale_reason = "Stale SENDING operation failed after max attempts"
        else:
            new_status = EndpointOperation.Status.QUEUED
            stale_reason = ""
        updated = EndpointOperation.objects.filter(
            id=op.id, status=EndpointOperation.Status.SENDING
        ).update(
            status=new_status,
            transmit_counter=new_counter,
            failure_reason=stale_reason,
            coap_code="",
            duration_ms=None,
        )
        if updated:
            publish_endpoint_change("operations", endpoint)
        if not updated or new_status == EndpointOperation.Status.QUEUED:
            continue
        op_log = log.bind(
            device_id=endpoint.endpoint,
            operation_id=op.id,
            resource_path=resource_path,
            actor=op.actor or None,
        )
        op_log.warning(
            "command.stale_recovered",
            f"Recovering stale SENDING operation {op.id} ({resource_path}) as {new_status}",
            new_status=new_status,
        )
        is_ambiguous = new_status == EndpointOperation.Status.AMBIGUOUS
        op_log.audit(
            "command.ambiguous" if is_ambiguous else "command.failed",
            (
                f"Recovered stale SENDING command {op.operation_type} {resource_path} as AMBIGUOUS"
                if is_ambiguous
                else f"Stale SENDING command {op.operation_type} {resource_path} "
                "failed after max attempts"
            ),
            outcome="failure",
            operation_type=op.operation_type,
            reason="stale_sending_recovered" if is_ambiguous else "stale_sending_max_attempts",
        )


def _active_update(endpoint_id: str) -> FirmwareUpdate | None:
    return (
        FirmwareUpdate.objects.select_related("send_uri_operation")
        .filter(endpoint__endpoint=endpoint_id, status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .first()
    )


def _observation_request(method: str, endpoint_id: str, path: str, json=None):
    """Return the answer of Leshan, or None if the request failed."""
    params = _read_params(endpoint_id)
    release_db_connections()
    try:
        response = requests.request(
            method,
            _client_url(endpoint_id, path.lstrip("/")),
            params=params,
            headers=_leshan_headers(),
            json=json,
            timeout=DEVICE_TIMEOUT + 5,
        )
    except RequestException as e:
        log.warning("observation.deferred", f"{method} {path} of {endpoint_id} failed: {e}")
        return None
    if response.status_code not in (200, 400, 502) and not (
        method == "DELETE" and response.status_code == 404
    ):
        log.info(
            "observation.deferred",
            f"{method} {path} of {endpoint_id} deferred (HTTP {response.status_code})",
            status_code=response.status_code,
        )
    return response


def _is_final(response) -> bool:
    """Return False if the request must be repeated at the next contact."""
    return response is not None and response.status_code in (200, 400, 502)


def _finish_observation(row: Observation, status: str, reason: str = "") -> None:
    if Observation.objects.filter(pk=row.pk).update(status=status, failure_reason=reason):
        publish_endpoint_change("operations", row.endpoint)
    elif status == Observation.Status.ACTIVE:
        reconcile_observations.delay(row.endpoint.endpoint)  # cancelled while the Observe ran


def _parse_received_at(body) -> datetime | None:
    """Parse Leshan's optional ISO-8601 received_at timestamp from a command response body."""
    if not isinstance(body, dict):
        return None
    raw = body.get("received_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return ts.replace(tzinfo=UTC) if timezone.is_naive(ts) else ts


def _ingest_initial_value(
    endpoint_id: str, path: str, content, source, *, received_at: str | None = None
) -> None:
    from .ingest import IngestError, ingest_timestamped
    from .serializers.ingest import NodeSerializer

    nodes = {path: content}
    if isinstance(content, dict) and content.get("kind") == "instance":
        nodes = {f"{path}/{node['id']}": node for node in content["resources"]}
    serializer = NodeSerializer(data={"nodes": nodes})
    ts_key = received_at if isinstance(received_at, str) and received_at else "null"
    try:
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            ingest_timestamped(endpoint_id, [{ts_key: serializer.validated_data}], source=source)
    except (ValidationError, IngestError) as exc:
        log.error(
            "observation.invalid_value",
            f"Invalid initial value of {path} from {endpoint_id}",
            errors=str(exc),
        )


def _observe(endpoint_id: str, path: str, row: Observation | None, source):
    """Observe one path and return the last answer of Leshan."""
    if row is not None:
        response = _observation_request("PUT", endpoint_id, f"{path}/attributes", row.attributes)
        if not _is_final(response):
            return response
        # Without attributes the request only clears old ones, so a rejection does no harm
        if response.status_code != 200 and any(v is not None for v in row.attributes.values()):
            _finish_observation(row, Observation.Status.FAILED, _rejection_reason(response))
            return response
    response = _observation_request("POST", endpoint_id, f"{path}/observe")
    if not _is_final(response):
        return response
    if response.status_code != 200:
        reason = _rejection_reason(response)
        log.warning("observation.rejected", f"Observe {path} of {endpoint_id}: {reason}")
        if row is not None:
            _finish_observation(row, Observation.Status.FAILED, reason)
        return response
    if row is not None:
        _finish_observation(row, Observation.Status.ACTIVE)
    body = response.json()
    _ingest_initial_value(
        endpoint_id,
        path,
        body.get("content"),
        source,
        received_at=body.get("received_at"),
    )
    return response


def _rejection_reason(response) -> str:
    code = _device_rejection(response)
    return f"Device rejected the request with CoAP {code}" if code else response.text


@shared_task
def reconcile_observations(endpoint_id: str) -> None:
    """Make Leshan observe the Observation rows, and /5/0 while a firmware update is active.

    Sends the Package URI (5/0/1) of the update after the Observe attempt on /5/0, unless the
    device sleeps or is not registered.
    """
    from .ingest import Source

    with log_context(device_id=endpoint_id):
        response = _observation_request("GET", endpoint_id, "observations")
        reachable = response is not None and response.status_code == 200
        active = set(response.json()["observations"]) if reachable else set()

        # Read after the list, so that a path observed in the meantime is not cancelled below
        update = _active_update(endpoint_id)
        rows = {
            row.path: row
            for row in Observation.objects.select_related("endpoint")
            .filter(endpoint__endpoint=endpoint_id)
            .order_by("id")
        }
        desired = set(rows)
        due = {
            path: row
            for path, row in rows.items()
            if row.status == Observation.Status.PENDING
            or (row.status == Observation.Status.ACTIVE and path not in active)
        }
        if update is not None:
            desired.add(FIRMWARE_INSTANCE)
            uri_operation = update.send_uri_operation
            uri_queued = (
                uri_operation is not None
                and uri_operation.status == EndpointOperation.Status.QUEUED
            )
            row = due.pop(FIRMWARE_INSTANCE, None)
            try:
                if reachable and (row is not None or FIRMWARE_INSTANCE not in active):
                    # Read before 5/0/1, so it must not count for the update even if another
                    # worker sends 5/0/1 in the meantime
                    source = Source.FIRMWARE_READ if uri_queued else Source.OBSERVE_READ
                    response = _observe(endpoint_id, FIRMWARE_INSTANCE, row, source)
                    reachable = _is_final(response)
            finally:
                if uri_queued and (response is None or response.status_code not in (404, 503)):
                    send_operation.delay(uri_operation.id)
        for path, row in due.items():
            if not reachable:
                break
            reachable = _is_final(_observe(endpoint_id, path, row, Source.OBSERVE_READ))
        for path in sorted(active - desired):
            _observation_request("DELETE", endpoint_id, f"{path}/observe")


@shared_task
def process_pending_operations(endpoint_id):
    with log_context(device_id=endpoint_id):
        try:
            endpoint = Endpoint.objects.get(endpoint=endpoint_id)
        except Endpoint.DoesNotExist:
            log.error("command.unknown_endpoint", f"Endpoint {endpoint_id} does not exist.")
            return

        _recover_stale_sending_operations(endpoint)

        # Reconcile any AMBIGUOUS Object 5 operations when the device reconnects.
        has_ambiguous_fota = EndpointOperation.objects.filter(
            endpoint=endpoint,
            resource_type__object_id=5,
            status=EndpointOperation.Status.AMBIGUOUS,
        ).exists()
        if has_ambiguous_fota:
            read_firmware_object.delay(endpoint.endpoint)

        # Get all pending operations for the endpoint
        pending_operations = EndpointOperation.objects.filter(
            endpoint=endpoint, status=EndpointOperation.Status.QUEUED
        )
        pending_count = pending_operations.count()
        log.log(
            logging.INFO if pending_count else logging.DEBUG,
            "command.pending_scan",
            f"Found {pending_count} pending operations for {endpoint.endpoint}",
            pending_count=pending_count,
        )

        update = _active_update(endpoint_id)
        for operation in pending_operations:
            if update is not None and operation.id == update.send_uri_operation_id:
                continue  # sent by reconcile_observations
            log.debug(
                "command.dispatching",
                f"Processing operation {operation.id}",
                operation_id=operation.id,
            )
            send_operation.delay(operation.id)
        if update is not None or endpoint.observations.exists():
            reconcile_observations.delay(endpoint.endpoint)
