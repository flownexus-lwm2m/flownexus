#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from rest_framework import serializers

from ..models import Endpoint, EndpointOperation, Firmware, FirmwareUpdate, ResourceType
from ..services import InvalidRequest, parse_operation_value


class EndpointSerializer(serializers.ModelSerializer):
    class Meta:
        model = Endpoint
        fields = ["endpoint", "registered"]


class FirmwareSerializer(serializers.ModelSerializer):
    class Meta:
        model = Firmware
        fields = ["id", "version", "created_at", "binary"]


class EndpointOperationSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    endpoint = serializers.CharField(read_only=True)
    object_id = serializers.IntegerField(min_value=0, max_value=65535)
    resource_id = serializers.IntegerField(min_value=0, max_value=65535)
    instance_id = serializers.IntegerField(default=0, min_value=0, max_value=65534)
    operation_type = serializers.CharField(max_length=100)
    value = serializers.JSONField(required=False, allow_null=True, default=None)
    status = serializers.CharField(read_only=True)
    transmit_counter = serializers.IntegerField(read_only=True)
    timestamp_created = serializers.DateTimeField(read_only=True)
    last_attempt = serializers.DateTimeField(read_only=True, allow_null=True)

    def to_representation(self, instance):
        rt = instance.resource_type
        val = instance.get_value()
        if isinstance(val, (bytes, bytearray, memoryview)):
            val = bytes(val).hex()
        dt_field = serializers.DateTimeField()
        return {
            "id": instance.id,
            "endpoint": instance.endpoint.endpoint,
            "object_id": rt.object_id if rt else instance.object_id,
            "resource_id": rt.resource_id if rt else None,
            "instance_id": instance.instance_id,
            "operation_type": instance.operation_type,
            "value": val,
            "status": instance.status,
            "transmit_counter": instance.transmit_counter,
            "timestamp_created": dt_field.to_representation(instance.timestamp_created),
            "last_attempt": (
                dt_field.to_representation(instance.last_attempt)
                if instance.last_attempt is not None
                else None
            ),
        }

    def validate_operation_type(self, value):
        if value == EndpointOperation.READ:
            raise serializers.ValidationError("Use POST /api/v1/endpoints/{name}/read/.")
        return value

    def validate(self, attrs):
        object_id = attrs.pop("object_id")
        resource_id = attrs.pop("resource_id")
        resource_type = ResourceType.objects.filter(
            object_id=object_id, resource_id=resource_id
        ).first()
        if resource_type is None:
            raise serializers.ValidationError(
                {"resource_id": f"Unknown resource type {object_id}/{resource_id}."}
            )

        try:
            value_kwargs = parse_operation_value(resource_type, attrs.pop("value", None))
        except InvalidRequest as exc:
            raise serializers.ValidationError(exc.errors) from exc

        attrs["resource_type"] = resource_type
        attrs["value_kwargs"] = value_kwargs
        return attrs

    def create(self, validated_data):
        value_kwargs = validated_data.pop("value_kwargs")
        return EndpointOperation.objects.create(**validated_data, **value_kwargs)


class FirmwareUpdateSerializer(serializers.ModelSerializer):
    endpoint = serializers.SlugRelatedField(slug_field="endpoint", read_only=True)
    firmware = FirmwareSerializer(read_only=True)

    class Meta:
        model = FirmwareUpdate
        fields = [
            "id",
            "endpoint",
            "firmware",
            "status",
            "state",
            "result",
            "failure_reason",
            "completed_at",
            "send_uri_operation",
            "execute_operation",
            "timestamp_created",
            "timestamp_updated",
        ]
