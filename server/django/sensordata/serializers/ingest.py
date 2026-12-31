#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Leshan ingest wire shapes: validation and OpenAPI only; persistence is in sensordata.ingest."""

from rest_framework import serializers

from ..ingest import EVENT_RESOURCE_IDS, Source
from ..models import Endpoint, ResourceType

MAX_BATCH_ITEMS = 500
TRANSPORT_HELP = (
    "dtls_x509: DTLS with an X.509 client certificate (5684/udp); plaintext: CoAP (5683/udp)"
)


class ResourceDataSerializer(serializers.Serializer):
    KIND_CHOICES = [
        "singleResource",
        "multiResource",
        "resourceInstance",
    ]
    kind = serializers.ChoiceField(choices=KIND_CHOICES)
    id = serializers.IntegerField(help_text="Resource ID")
    type = serializers.ChoiceField(choices=ResourceType.TYPE_CHOICES)
    value = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="The value associated with the resource,\
                                             type-dependent. Provide either the field\
                                             value or values",
    )
    values = serializers.DictField(
        child=serializers.CharField(),
        required=False,
        allow_empty=True,
        help_text="The list of values associated with the resource.\
                                              Provide either the field value or values.",
    )


class RegistrationEventSerializer(serializers.Serializer):
    ep = serializers.CharField(max_length=255, help_text="Unique LwM2M Endpoint")
    event = serializers.ChoiceField(choices=list(EVENT_RESOURCE_IDS))
    time = serializers.DateTimeField(help_text="Time Leshan saw the event")
    lifetime = serializers.IntegerField(
        required=False, min_value=1, max_value=2**31 - 1, help_text="Registration lifetime (s)"
    )
    binding_mode = serializers.RegexField(
        r"^[UTSNQ]{1,8}$",
        required=False,
        help_text="LwM2M binding letters; Q marks queue mode, also for LwM2M 1.1 clients",
    )
    transport_security = serializers.ChoiceField(
        choices=Endpoint.TransportSecurity.choices, help_text=TRANSPORT_HELP
    )
    expired = serializers.BooleanField(
        required=False,
        allow_null=True,
        default=None,
        help_text="True on lifetime expiry, false on explicit deregistration (unregistered only)",
    )


class SingleResourceSerializer(serializers.Serializer):
    ep = serializers.CharField(max_length=255, help_text="Unique LwM2M Endpoint")
    obj_id = serializers.IntegerField(help_text="Object ID")
    instance_id = serializers.IntegerField(
        default=0, min_value=0, max_value=65534, help_text="Object Instance ID"
    )
    val = ResourceDataSerializer()


class InstanceSerializer(serializers.Serializer):
    resources = ResourceDataSerializer(many=True)
    KIND_CHOICES = [
        "instance",
    ]
    kind = serializers.ChoiceField(choices=KIND_CHOICES)
    id = serializers.IntegerField(min_value=0, max_value=65534, help_text="Instance Counter")


class ObjectSerializer(serializers.Serializer):
    instances = InstanceSerializer(many=True, required=False)
    KIND_CHOICES = [
        "obj",
    ]
    kind = serializers.ChoiceField(choices=KIND_CHOICES)
    id = serializers.IntegerField(help_text="Object ID")


class ValueSerializer(serializers.Serializer):
    # Path-keyed objects, e.g. {"/3": {...}}; `objects` only documents the value shape
    objects = serializers.ListField(child=ObjectSerializer(), help_text="List of LwM2M objects")

    def to_representation(self, instance):
        return {key: ObjectSerializer(value).data for key, value in instance.items()}

    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError("Expected an object keyed by LwM2M path.")
        return {key: ObjectSerializer().run_validation(value) for key, value in data.items()}


class CompositeResourceSerializer(serializers.Serializer):
    ep = serializers.CharField(max_length=255, help_text="Unique LwM2M Endpoint")
    val = ValueSerializer()


class NodeSerializer(serializers.Serializer):
    nodes = serializers.DictField(
        child=ResourceDataSerializer(),
        help_text="Dictionary of resource paths (e.g., '/3303/0/5700') to resource data",
    )


class TimestampedResourceSerializer(serializers.Serializer):
    ep = serializers.CharField(max_length=255, help_text="Unique LwM2M Endpoint")
    transport_security = serializers.ChoiceField(
        choices=Endpoint.TransportSecurity.choices, help_text=TRANSPORT_HELP
    )
    val = serializers.ListField(
        child=serializers.DictField(
            child=NodeSerializer(),
        )
    )
    source = serializers.ChoiceField(
        choices=[Source.DEVICE.value, Source.OBSERVE.value],
        default=Source.DEVICE.value,
        help_text="device: LwM2M Send; observe: notification of an observation",
    )


class TimestampedBatchSerializer(serializers.Serializer):
    """OpenAPI only: the view validates each item on its own."""

    items = serializers.ListField(
        child=TimestampedResourceSerializer(), min_length=1, max_length=MAX_BATCH_ITEMS
    )


class RegistrationBatchSerializer(serializers.Serializer):
    """OpenAPI only: the view validates each item on its own."""

    items = serializers.ListField(
        child=RegistrationEventSerializer(), min_length=1, max_length=MAX_BATCH_ITEMS
    )


class RejectedItemSerializer(serializers.Serializer):
    index = serializers.IntegerField(help_text="Position in items")
    status = serializers.IntegerField(
        help_text="Status the single endpoint would answer; 500 asks for a retry of the item"
    )
    detail = serializers.JSONField()
    code = serializers.CharField(required=False)


class BatchResultSerializer(serializers.Serializer):
    accepted = serializers.IntegerField()
    rejected = RejectedItemSerializer(many=True)


_KINDS = frozenset(ResourceDataSerializer.KIND_CHOICES)
_TYPES = frozenset(ResourceType.VALUE_FIELDS)
_TRANSPORTS = frozenset(Endpoint.TransportSecurity.values)
_SOURCES = frozenset({Source.DEVICE.value, Source.OBSERVE.value})
_timestamped = TimestampedResourceSerializer()
_registration = RegistrationEventSerializer()


def validate_registration(data) -> dict:
    return _registration.run_validation(data)


def validate_timestamped(data) -> dict:
    """Validate like TimestampedResourceSerializer, without its cost for what Leshan sends."""
    return data if _is_plain_timestamped(data) else _timestamped.run_validation(data)


def _is_plain_timestamped(data) -> bool:
    """True if the serializer would accept data and leave the known fields unchanged."""
    if type(data) is not dict or not _is_plain_text(data.get("ep")) or len(data["ep"]) > 255:
        return False
    transport, source, val = data.get("transport_security"), data.get("source"), data.get("val")
    if type(transport) is not str or transport not in _TRANSPORTS:
        return False
    if "source" in data and (type(source) is not str or source not in _SOURCES):
        return False
    if type(val) is not list:
        return False
    for entry in val:
        if type(entry) is not dict:
            return False
        for item in entry.values():
            if type(item) is not dict or type(nodes := item.get("nodes")) is not dict:
                return False
            if not all(map(_is_plain_node, nodes.values())):
                return False
    return True


def _is_plain_node(node) -> bool:
    if type(node) is not dict or type(node.get("id")) is not int:
        return False
    kind, data_type = node.get("kind"), node.get("type")
    if type(kind) is not str or kind not in _KINDS:
        return False
    if type(data_type) is not str or data_type not in _TYPES:
        return False
    if "value" in node and node["value"] != "" and not _is_plain_text(node["value"]):
        return False
    if "values" in node:
        values = node["values"]
        return type(values) is dict and all(map(_is_plain_text, values.values()))
    return True


def _is_plain_text(value) -> bool:
    """True for text that CharField neither trims nor has to check for invalid characters."""
    return (
        type(value) is str
        and value.isascii()
        and "\0" not in value
        and value != ""
        and value == value.strip()
    )
