#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from rest_framework import serializers

from ..models import Endpoint, EndpointOperation, Firmware, FirmwareUpdate, ResourceType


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
        val = instance.get_value()
        if isinstance(val, (bytes, bytearray, memoryview)):
            val = bytes(val).hex()
        dt_field = serializers.DateTimeField()
        return {
            "id": instance.id,
            "endpoint": instance.endpoint.endpoint,
            "object_id": instance.resource_type.object_id,
            "resource_id": instance.resource_type.resource_id,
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

        raw_value = attrs.pop("value", None)
        value_kwargs = {}
        value_field = resource_type.get_value_field()
        if value_field is None:
            if raw_value is not None:
                raise serializers.ValidationError(
                    {"value": "Execute resource types do not accept a value."}
                )
        elif raw_value is None:
            raise serializers.ValidationError(
                {"value": "This field is required for write resource types."}
            )
        elif resource_type.data_type == ResourceType.BOOLEAN:
            if isinstance(raw_value, bool):
                value_kwargs[value_field] = int(raw_value)
            elif isinstance(raw_value, int) and raw_value in (0, 1):
                value_kwargs[value_field] = raw_value
            elif isinstance(raw_value, str) and raw_value.strip().lower() in (
                "true",
                "false",
                "1",
                "0",
            ):
                value_kwargs[value_field] = int(raw_value.strip().lower() in ("true", "1"))
            else:
                raise serializers.ValidationError({"value": "Invalid boolean value."})
        elif resource_type.data_type == ResourceType.OPAQUE:
            if not isinstance(raw_value, str):
                raise serializers.ValidationError({"value": "OPAQUE value must be a hex string."})
            try:
                value_kwargs[value_field] = bytes.fromhex(raw_value)
            except ValueError as exc:
                raise serializers.ValidationError(
                    {"value": "OPAQUE value must be valid hex."}
                ) from exc
        elif value_field == "int_value":
            if isinstance(raw_value, bool):
                raise serializers.ValidationError(
                    {"value": f"Invalid integer value for {resource_type.data_type}."}
                )
            try:
                value_kwargs[value_field] = int(raw_value)
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError(
                    {"value": f"Invalid integer value for {resource_type.data_type}."}
                ) from exc
        elif value_field == "float_value":
            if isinstance(raw_value, bool):
                raise serializers.ValidationError({"value": "Invalid float value."})
            try:
                value_kwargs[value_field] = float(raw_value)
            except (TypeError, ValueError) as exc:
                raise serializers.ValidationError({"value": "Invalid float value."}) from exc
        elif value_field == "str_value":
            value_kwargs[value_field] = str(raw_value)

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
