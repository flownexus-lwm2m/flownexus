#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Response and request shapes of /api/v1/; the service layer does the work."""

import functools
import hashlib
import os
from pathlib import Path

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from sensordata import services
from sensordata.models import Endpoint

VALUE_HELP = (
    "Value by resource type: number (integer, unsigned_integer, float, "
    "or time as epoch milliseconds), boolean, string (string, objlnk, corelink), "
    "or hex string (opaque); null for executable resources."
)


class TokenInfoSerializer(serializers.Serializer):
    site = serializers.CharField(source="site.name", help_text="Site the token is scoped to")
    scope = serializers.CharField(help_text="read, read+write, or read+write+firmware")
    name = serializers.CharField(help_text="Human-readable label of the token")
    prefix = serializers.CharField(help_text="Public token prefix used in lists and audit logs")
    expires_at = serializers.DateTimeField(
        allow_null=True, help_text="Expiry time in UTC, or null if non-expiring"
    )


class EndpointSerializer(serializers.Serializer):
    name = serializers.CharField(source="endpoint", help_text="LwM2M endpoint name")
    site = serializers.CharField(source="site.name", allow_null=True, default=None)
    registered = serializers.BooleanField()
    reachability = serializers.SerializerMethodField(
        help_text="online, sleeping (queue mode, not awake), or offline"
    )
    lifetime = serializers.IntegerField(allow_null=True, help_text="Registration lifetime (s)")
    binding_mode = serializers.CharField(help_text="LwM2M binding letters; Q = queue mode")
    last_registration_at = serializers.DateTimeField(
        source="effective_last_registered_at",
        allow_null=True,
        help_text="Time of the last registration or registration update (not overwritten by "
        "deregistration)",
    )
    last_unregistered_at = serializers.DateTimeField(
        allow_null=True,
        help_text="Time of the last deregistration or registration expiry, or null if never "
        "unregistered",
    )
    last_unregistered_expired = serializers.BooleanField(
        allow_null=True,
        help_text="True if the last unregistration was a lifetime expiry, false for explicit "
        "deregistration, or null if unknown",
    )
    last_seen_at = serializers.DateTimeField(
        allow_null=True,
        help_text=(
            "Time of the last registration, update, or data from the endpoint; "
            "throttled to at most once every 30 s for data (or one-fifth of the "
            "queue-mode awake window if shorter)"
        ),
    )
    firmware_version = serializers.CharField(
        help_text="Latest reported firmware version (3/0/3); empty if none"
    )
    transport_security = serializers.ChoiceField(
        choices=[("", "unknown"), *Endpoint.TransportSecurity.choices],
        read_only=True,
        help_text="dtls_x509 (DTLS with an X.509 client certificate), plaintext, or empty if "
        "unknown; once dtls_x509, plaintext traffic of the endpoint is rejected",
    )

    def get_reachability(self, endpoint) -> str:
        return services.reachability(endpoint, now=self.context.get("now")).value


class ResourceValueSerializer(serializers.Serializer):
    path = serializers.SerializerMethodField(help_text="LwM2M path, e.g. /3303/0/5700")
    name = serializers.CharField(source="resource_type.name")
    type = serializers.SerializerMethodField(
        help_text=(
            "float, integer, unsigned_integer, time, boolean, string, opaque, objlnk, or corelink"
        )
    )
    value = serializers.SerializerMethodField(help_text=VALUE_HELP)
    timestamp = serializers.DateTimeField(source="timestamp_created")

    def get_path(self, resource) -> str:
        return services.resource_path(resource)

    def get_type(self, resource) -> str:
        return resource.resource_type.data_type.lower()

    def get_value(self, resource) -> int | float | bool | str | None:
        return services.external_value(resource.resource_type.data_type, resource.get_value())


class EventSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    type = serializers.CharField(
        source="event_type",
        help_text="Object ID of the event (first object ID for multi-object Sends)",
    )
    time = serializers.DateTimeField()
    resources = ResourceValueSerializer(many=True)


class OperationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    endpoint = serializers.CharField(source="endpoint.endpoint")
    type = serializers.CharField(source="operation_type", help_text="write, execute, or read")
    path = serializers.SerializerMethodField(
        help_text="Resource path, or the object instance path of a read"
    )
    value = serializers.SerializerMethodField(
        help_text=f"Written value; null for execute and read. {VALUE_HELP}"
    )
    status = serializers.SerializerMethodField(
        help_text="queued, sending, confirmed, failed, ambiguous, or cancelled"
    )
    attempts = serializers.IntegerField(
        source="transmit_counter",
        help_text="Completed transmission attempts (1 on first-try confirmation; 0 while queued "
        "or deferred)",
    )
    failure_reason = serializers.CharField(
        help_text="Error reason when failed or ambiguous; empty otherwise"
    )
    coap_code = serializers.CharField(
        help_text="CoAP response code from the device (for example 2.04 or 4.05); empty if none"
    )
    duration_ms = serializers.FloatField(
        allow_null=True,
        help_text="Round-trip duration of the last transmission attempt in milliseconds",
    )
    created_at = serializers.DateTimeField(source="timestamp_created")
    last_attempt_at = serializers.DateTimeField(source="last_attempt", allow_null=True)
    confirmed_at = serializers.DateTimeField(source="timestamp_confirmed", allow_null=True)
    actor = serializers.SerializerMethodField(
        help_text="Who queued it: user:<name>, token:<prefix>, or system"
    )
    actor_role = serializers.SerializerMethodField(
        help_text="Role of the user at that time: viewer, operator, admin, or superuser"
    )

    def get_path(self, operation) -> str:
        return services.operation_path(operation)

    def get_value(self, operation) -> int | float | bool | str | None:
        if operation.resource_type is None:
            return None
        return services.external_value(operation.resource_type.data_type, operation.get_value())

    def get_status(self, operation) -> str:
        return operation.status.lower()

    def get_actor(self, operation) -> str:
        return operation.actor or "system"

    def get_actor_role(self, operation) -> str | None:
        return operation.created_by_role.lower() or None


class ObservationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    path = serializers.CharField()
    pmin = serializers.IntegerField(allow_null=True)
    pmax = serializers.IntegerField(allow_null=True)
    gt = serializers.FloatField(allow_null=True)
    lt = serializers.FloatField(allow_null=True)
    st = serializers.FloatField(allow_null=True)
    status = serializers.SerializerMethodField(help_text="pending, active, or failed")
    failure_reason = serializers.CharField()
    last_notification_at = serializers.DateTimeField(allow_null=True)
    created_at = serializers.DateTimeField(source="timestamp_created")

    def get_status(self, observation) -> str:
        return observation.status.lower()


class ObservationRequestSerializer(serializers.Serializer):
    path = serializers.CharField(
        help_text="Object instance /object/instance or resource /object/instance/resource"
    )
    pmin = serializers.IntegerField(
        required=False, allow_null=True, help_text="Minimum seconds between two notifications"
    )
    pmax = serializers.IntegerField(
        required=False, allow_null=True, help_text="Maximum seconds between two notifications"
    )
    gt = serializers.FloatField(
        required=False, allow_null=True, help_text="Notify when the value crosses this limit"
    )
    lt = serializers.FloatField(
        required=False, allow_null=True, help_text="Notify when the value crosses this limit"
    )
    st = serializers.FloatField(
        required=False, allow_null=True, help_text="Notify when the value changes by this step"
    )


class WriteRequestSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="Resource path /object/instance/resource")
    value = serializers.JSONField(help_text=VALUE_HELP)


class ExecuteRequestSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="Resource path /object/instance/resource")


class ReadRequestSerializer(serializers.Serializer):
    path = serializers.CharField(
        help_text="Object instance /object/instance or resource /object/instance/resource"
    )


@functools.lru_cache(maxsize=256)
def _cached_file_sha256(path: str, size: int, mtime_ns: int) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _binary_sha256(binary) -> str | None:
    if not binary or not getattr(binary, "name", None):
        return None
    try:
        path = binary.path
    except NotImplementedError:
        path = None
    except ValueError:
        return None
    if path is not None:
        try:
            st = os.stat(path)
            return _cached_file_sha256(path, st.st_size, st.st_mtime_ns)
        except OSError:
            return None
    try:
        hasher = hashlib.sha256()
        with binary.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError, ValueError:
        return None


@extend_schema_field(OpenApiTypes.BINARY)
class BinaryFileField(serializers.FileField):
    pass


class FirmwareSerializer(serializers.Serializer):
    version = serializers.CharField(help_text="Firmware version reported in 3/0/3")
    filename = serializers.SerializerMethodField(help_text="Stored binary file name")
    size_bytes = serializers.SerializerMethodField(help_text="Binary size in bytes")
    sha256 = serializers.SerializerMethodField(help_text="SHA-256 hex digest of the binary")
    package_uri = serializers.SerializerMethodField(help_text="LwM2M 5/0/1 Package URI")
    created_at = serializers.DateTimeField()

    def get_filename(self, firmware) -> str:
        binary = firmware.binary
        return Path(binary.name).name if binary and binary.name else ""

    def get_size_bytes(self, firmware) -> int | None:
        binary = firmware.binary
        if not binary or not binary.name:
            return None
        try:
            return binary.size
        except OSError, ValueError:
            return None

    def get_sha256(self, firmware) -> str | None:
        return _binary_sha256(firmware.binary)

    def get_package_uri(self, firmware) -> str:
        return firmware.get_package_uri() if firmware.binary and firmware.binary.name else ""


class FirmwareUploadRequestSerializer(serializers.Serializer):
    version = serializers.CharField(help_text="Firmware version matching the device's 3/0/3")
    file = BinaryFileField(allow_empty_file=True, help_text="Firmware binary (at most 1 MB)")


class FirmwareUpdateSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    endpoint = serializers.CharField(source="endpoint.endpoint")
    version = serializers.CharField(source="firmware.version", help_text="Target firmware version")
    from_version = serializers.SerializerMethodField(
        help_text="Latest 3/0/3 reported before the update started; empty if none"
    )
    status = serializers.SerializerMethodField(
        help_text=(
            "pending, uri_sent, downloading, downloaded, updating, verifying, "
            "succeeded, failed, or cancelled"
        )
    )
    state = serializers.IntegerField(
        help_text="Device LwM2M 5/0/3 state: 0=idle, 1=downloading, 2=downloaded, 3=updating"
    )
    state_label = serializers.SerializerMethodField(help_text="Human-readable 5/0/3 state")
    result = serializers.IntegerField(
        help_text="Device LwM2M 5/0/5 result: 0=default, 1=success, 2..9=error"
    )
    result_label = serializers.SerializerMethodField(help_text="Human-readable 5/0/5 result")
    failure_reason = serializers.CharField()
    send_uri_operation_id = serializers.IntegerField(allow_null=True)
    execute_operation_id = serializers.IntegerField(allow_null=True)
    created_at = serializers.DateTimeField(source="timestamp_created")
    updated_at = serializers.DateTimeField(
        source="timestamp_updated",
        help_text="Last change to status, state, result, or execute operation; unchanged by "
        "repeated identical Object 5 reports",
    )
    completed_at = serializers.DateTimeField(allow_null=True)
    actor = serializers.SerializerMethodField(
        help_text="Who started the update: user:<name>, token:<prefix>, or system"
    )

    def get_from_version(self, update) -> str:
        return getattr(update, "from_version", None) or ""

    def get_status(self, update) -> str:
        return update.status.lower()

    def get_state_label(self, update) -> str:
        return update.get_state_display().lower()

    def get_result_label(self, update) -> str:
        return update.get_result_display().lower()

    def get_actor(self, update) -> str:
        if update.send_uri_operation and update.send_uri_operation.actor:
            return update.send_uri_operation.actor
        if update.created_by:
            return f"user:{update.created_by.username}"
        return "system"


class StartUpdateRequestSerializer(serializers.Serializer):
    version = serializers.CharField(help_text="Version of an uploaded firmware image")
