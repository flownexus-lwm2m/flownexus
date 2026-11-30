#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
import os
from datetime import timedelta
from urllib.parse import quote

import requests
from celery import shared_task
from django.db import transaction
from django.utils import timezone
from requests import RequestException

from .fota import (
    on_operation_confirmed,
    on_operation_failed,
    reconcile_object5_from_read,
)
from .models import Endpoint, EndpointOperation

# Check if we run in a container or locally
LESHAN_URI = os.getenv("LESHAN_URI", "http://0.0.0.0:8080") + "/api"


logger = logging.getLogger(__name__)


# Seconds the gateway waits for the device; HTTP waits a little longer
DEVICE_TIMEOUT = 5
STALE_SENDING_SECONDS = DEVICE_TIMEOUT + 30
MAX_ATTEMPTS = 3


def _client_url(endpoint_id: str, path: str) -> str:
    """Build a Leshan command API URL for an endpoint resource or object path.

    Preserve ':' (valid RFC 3986 pchar used in LwM2M URN endpoint names such as
    ``urn:imei:...``) while percent-encoding path separators and special chars.
    """
    return f"{LESHAN_URI}/clients/{quote(endpoint_id, safe=':')}/{path}"


def _device_rejection(response) -> str | None:
    """Return the CoAP error code if the device rejected the request.

    The gateway answers 502 with the CoAP code in the body for a device error
    (doc/source/architecture/gateway_contract.rst).
    """
    if response.status_code != 502:
        return None
    try:
        return response.json().get("code")
    except ValueError:
        return None


def _is_fota_package_uri_write(resource_type) -> bool:
    return resource_type.object_id == 5 and resource_type.resource_id == 1


@shared_task
def send_operation(endpointOperation_id: int) -> None:
    now = timezone.now()
    claimed = EndpointOperation.objects.filter(
        id=endpointOperation_id,
        status=EndpointOperation.Status.QUEUED,
    ).update(status=EndpointOperation.Status.SENDING, last_attempt=now)
    if not claimed:
        logger.debug(
            "Operation %s is not QUEUED (missing, already claimed, or finished); skipping.",
            endpointOperation_id,
        )
        return

    e_ops = EndpointOperation.objects.select_related(
        "resource__resource_type", "resource__endpoint"
    ).get(id=endpointOperation_id)

    resource = e_ops.resource
    resource_type = resource.resource_type
    ep = resource.endpoint.endpoint
    is_execute = resource_type.data_type == "NONE"
    logger.debug("Sending operation %s to endpoint %s", e_ops.id, ep)

    path = f"{resource_type.object_id}/{e_ops.instance_id}/{resource_type.resource_id}"
    url = _client_url(ep, path)
    params = {"timeout": DEVICE_TIMEOUT, "format": "CBOR"}
    headers = {"Content-Type": "application/json"}
    data = {
        "id": resource_type.resource_id,
        "kind": "singleResource",
        "value": resource.get_value(),
        "type": resource_type.data_type,
    }

    # NONE type means this resource is an execute command (POST without body).
    response = None
    timed_out = False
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
        logger.warning("Gateway request for operation %s timed out: %s", e_ops.id, e)
    except RequestException as e:
        logger.error("Gateway request for operation %s failed: %s", e_ops.id, e)

    status_code = response.status_code if response is not None else None
    failure_reason = ""
    should_reconcile_object5 = False

    if status_code is not None and 200 <= status_code < 300:
        logger.debug("Operation %s confirmed by %s", e_ops.id, ep)
        e_ops.status = e_ops.Status.CONFIRMED
    elif response is not None and (code := _device_rejection(response)):
        logger.error("Operation %s rejected by %s with CoAP %s", e_ops.id, ep, code)
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.FAILED
        failure_reason = f"Device rejected command with CoAP {code}"
    elif status_code == 400:
        logger.error("Gateway rejected operation %s as invalid: %s", e_ops.id, response.text)
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.FAILED
        failure_reason = f"Gateway rejected command (400): {response.text}"
    elif status_code in (404, 503):
        # Device is unregistered (404) or sleeping/offline (503). Keep QUEUED
        # without burning retry attempts; next registration/update will dispatch it.
        logger.info(
            "Operation %s deferred for %s (HTTP %s); keeping QUEUED without incrementing retries",
            e_ops.id,
            ep,
            status_code,
        )
        e_ops.status = e_ops.Status.QUEUED
    elif (status_code == 504 or timed_out) and (
        is_execute or _is_fota_package_uri_write(resource_type)
    ):
        # Ambiguous timeout: device may have already received/applied the command.
        # Never blindly retry Execute or FOTA 5/0/1; mark AMBIGUOUS and reconcile via /5.
        logger.warning(
            "Operation %s (%s) timed out (%s) for %s; marking AMBIGUOUS",
            e_ops.id,
            path,
            status_code or "client timeout",
            ep,
        )
        e_ops.transmit_counter += 1
        e_ops.status = e_ops.Status.AMBIGUOUS
        if resource_type.object_id == 5:
            should_reconcile_object5 = True
    else:
        logger.error("Operation %s not delivered: %s", e_ops.id, status_code)
        e_ops.transmit_counter += 1
        if e_ops.transmit_counter >= MAX_ATTEMPTS:
            e_ops.status = e_ops.Status.FAILED
            failure_reason = (
                f"Command failed after {e_ops.transmit_counter} attempts (last HTTP {status_code})"
            )
        else:
            e_ops.status = e_ops.Status.QUEUED

    with transaction.atomic():
        updated = EndpointOperation.objects.filter(
            id=e_ops.id, status=EndpointOperation.Status.SENDING
        ).update(status=e_ops.status, transmit_counter=e_ops.transmit_counter)
        if not updated:
            logger.info(
                "Operation %s status changed while in flight (e.g. cancelled); skipping update.",
                e_ops.id,
            )
            return
        if e_ops.status == EndpointOperation.Status.CONFIRMED:
            on_operation_confirmed(e_ops)
        elif e_ops.status == EndpointOperation.Status.FAILED:
            on_operation_failed(e_ops, reason=failure_reason)

    if should_reconcile_object5:
        read_firmware_object.delay(ep)


@shared_task
def read_device_object(endpoint_id: str) -> None:
    """Read the Device object (3) after a registration and store it."""

    from .serializers.composite_resource_serializer import CompositeResourceSerializer

    url = _client_url(endpoint_id, "3")
    try:
        response = requests.get(url, params={"timeout": DEVICE_TIMEOUT}, timeout=DEVICE_TIMEOUT + 5)
    except RequestException as e:
        logger.error("Reading /3 from %s failed: %s", endpoint_id, e)
        return
    if response.status_code != 200:
        logger.error(
            "Reading /3 from %s failed: %s %s", endpoint_id, response.status_code, response.text
        )
        return

    serializer = CompositeResourceSerializer(
        data={"ep": endpoint_id, "val": {"/3": response.json()["content"]}},
        context={"from_registration_read": True},
    )
    if not serializer.is_valid():
        logger.error("Invalid /3 content from %s: %s", endpoint_id, serializer.errors)
        return
    with transaction.atomic():
        serializer.save()


@shared_task
def read_firmware_object(endpoint_id: str) -> None:
    """Read the Firmware Update object (5) to reconcile ambiguous FOTA state."""

    from .serializers.composite_resource_serializer import CompositeResourceSerializer

    url = _client_url(endpoint_id, "5")
    try:
        response = requests.get(url, params={"timeout": DEVICE_TIMEOUT}, timeout=DEVICE_TIMEOUT + 5)
    except RequestException as e:
        logger.error("Reading /5 from %s failed: %s", endpoint_id, e)
        return
    if response.status_code != 200:
        logger.info(
            "Reading /5 from %s did not succeed: %s %s",
            endpoint_id,
            response.status_code,
            response.text,
        )
        return

    content = response.json().get("content")
    if not isinstance(content, dict):
        logger.error("Invalid /5 response from %s: missing content", endpoint_id)
        return

    serializer = CompositeResourceSerializer(
        data={"ep": endpoint_id, "val": {"/5": content}},
        context={"skip_fota": True},
    )
    if not serializer.is_valid():
        logger.error("Invalid /5 content from %s: %s", endpoint_id, serializer.errors)
        return

    resources_by_id = {}
    for instance in content.get("instances", []):
        if instance.get("id") == 0:
            for res in instance.get("resources", []):
                if res.get("kind") == "singleResource" and "id" in res and "value" in res:
                    resources_by_id[res["id"]] = res["value"]

    with transaction.atomic():
        endpoint = serializer.save()
        reconcile_object5_from_read(endpoint, resources_by_id)


def _recover_stale_sending_operations(endpoint: Endpoint) -> None:
    """Recover operations stuck in SENDING after a worker crash."""
    cutoff = timezone.now() - timedelta(seconds=STALE_SENDING_SECONDS)
    stale_ops = EndpointOperation.objects.select_related("resource__resource_type").filter(
        resource__endpoint=endpoint,
        status=EndpointOperation.Status.SENDING,
        last_attempt__lt=cutoff,
    )
    for op in stale_ops:
        rt = op.resource.resource_type
        new_counter = op.transmit_counter + 1
        if rt.data_type == "NONE" or _is_fota_package_uri_write(rt):
            logger.warning(
                "Recovering stale SENDING operation %s (%s/%s) as AMBIGUOUS",
                op.id,
                rt.object_id,
                rt.resource_id,
            )
            new_status = EndpointOperation.Status.AMBIGUOUS
        elif new_counter >= MAX_ATTEMPTS:
            new_status = EndpointOperation.Status.FAILED
        else:
            new_status = EndpointOperation.Status.QUEUED
        EndpointOperation.objects.filter(id=op.id, status=EndpointOperation.Status.SENDING).update(
            status=new_status, transmit_counter=new_counter
        )


@shared_task
def process_pending_operations(endpoint_id):
    try:
        endpoint = Endpoint.objects.get(endpoint=endpoint_id)
    except Endpoint.DoesNotExist:
        logger.error("Endpoint %s does not exist.", endpoint_id)
        return

    _recover_stale_sending_operations(endpoint)

    # Reconcile any AMBIGUOUS Object 5 operations when the device reconnects.
    has_ambiguous_fota = EndpointOperation.objects.filter(
        resource__endpoint=endpoint,
        resource__resource_type__object_id=5,
        status=EndpointOperation.Status.AMBIGUOUS,
    ).exists()
    if has_ambiguous_fota:
        read_firmware_object.delay(endpoint.endpoint)

    # Get all pending operations for the endpoint
    pending_operations = EndpointOperation.objects.filter(
        resource__endpoint=endpoint, status=EndpointOperation.Status.QUEUED
    )
    logger.info("Found %s pending operations for %s", pending_operations.count(), endpoint.endpoint)

    for operation in pending_operations:
        logger.debug("Processing operation %s", operation.id)
        send_operation.delay(operation.id)
