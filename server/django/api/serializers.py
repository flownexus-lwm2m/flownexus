#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Response and request shapes of /api/v1/; the service layer does the work."""

from rest_framework import serializers

from sensordata import services

VALUE_HELP = (
    "Value by resource type: number (integer, unsigned_integer, float, "
    "or time as epoch milliseconds), boolean, string (string, objlnk, corelink), "
    "or hex string (opaque); null for executable resources."
)


class TokenInfoSerializer(serializers.Serializer):
    site = serializers.CharField(source="site.name", help_text="Site the token is scoped to")
    scope = serializers.CharField(help_text="read or read+write")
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
        source="last_registration_event_at",
        allow_null=True,
        help_text="Time of the last registration, registration update, or deregistration event",
    )
    last_seen_at = serializers.DateTimeField(allow_null=True)
    firmware_version = serializers.CharField(
        help_text="Latest reported firmware version (3/0/3); empty if none"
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
    type = serializers.CharField(source="operation_type", help_text="write or execute")
    path = serializers.SerializerMethodField()
    value = serializers.SerializerMethodField(help_text=VALUE_HELP)
    status = serializers.SerializerMethodField(
        help_text="queued, sending, confirmed, failed, ambiguous, or cancelled"
    )
    attempts = serializers.IntegerField(source="transmit_counter")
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
        return services.external_value(operation.resource_type.data_type, operation.get_value())

    def get_status(self, operation) -> str:
        return operation.status.lower()

    def get_actor(self, operation) -> str:
        return operation.actor or "system"

    def get_actor_role(self, operation) -> str | None:
        return operation.created_by_role.lower() or None


class WriteRequestSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="Resource path /object/instance/resource")
    value = serializers.JSONField(help_text=VALUE_HELP)


class ExecuteRequestSerializer(serializers.Serializer):
    path = serializers.CharField(help_text="Resource path /object/instance/resource")
