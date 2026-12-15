#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.utils import timezone
from rest_framework import serializers

from ..models import Endpoint, Site
from .base import HandleResourceMixin, ResourceDataSerializer


class SingleResourceSerializer(HandleResourceMixin, serializers.Serializer):
    ep = serializers.CharField(max_length=255, help_text="Unique LwM2M Endpoint")
    obj_id = serializers.IntegerField(help_text="Object ID")
    instance_id = serializers.IntegerField(
        default=0, min_value=0, max_value=65534, help_text="Object Instance ID"
    )
    val = ResourceDataSerializer()

    def create(self, validated_data):
        ep = validated_data["ep"]
        obj_id = validated_data["obj_id"]
        instance_id = validated_data["instance_id"]
        val = validated_data["val"]

        endpoint, _ = Endpoint.objects.get_or_create(endpoint=ep, defaults={"site": Site.default})
        self.handle_resource(endpoint, obj_id, val, ts=timezone.now(), instance_id=instance_id)
        self.flush_resources()
        self.flush_fota(endpoint, from_registration_read=False)
        return endpoint
