#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Leshan ingest wire shapes: validation and OpenAPI only; persistence is in sensordata.ingest."""

from rest_framework import serializers

from ..ingest import EVENT_RESOURCE_IDS
from ..models import Endpoint, ResourceType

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
        choices=Endpoint.TransportSecurity.choices,
        required=False,
        help_text=f"{TRANSPORT_HELP}. Required for registered and updated.",
    )

    def validate(self, attrs):
        if attrs["event"] != "unregistered" and "transport_security" not in attrs:
            raise serializers.ValidationError(
                {"transport_security": "This field is required for registered and updated."}
            )
        return attrs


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
