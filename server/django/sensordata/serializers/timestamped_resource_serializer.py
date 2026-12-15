#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
from datetime import UTC, datetime

from django.utils import timezone
from rest_framework import serializers

from ..models import Endpoint, Site
from .base import HandleResourceMixin, ResourceDataSerializer

logger = logging.getLogger(__name__)


class NodeSerializer(serializers.Serializer):
    nodes = serializers.DictField(
        child=ResourceDataSerializer(),
        help_text="Dictionary of resource paths (e.g., '/3303/0/5700') to resource data",
    )


def _parse_lwm2m_path(path: str) -> tuple[int, int]:
    parts = path.strip("/").split("/")
    if len(parts) < 3:
        raise serializers.ValidationError(f"Invalid LwM2M resource path '{path}'.")
    try:
        obj_id = int(parts[0])
        instance_id = int(parts[1])
    except ValueError as exc:
        raise serializers.ValidationError(f"Invalid LwM2M resource path '{path}'.") from exc
    if not 0 <= instance_id <= 65534:
        raise serializers.ValidationError(
            f"Object instance_id {instance_id} in path '{path}' out of range [0, 65534]."
        )
    return obj_id, instance_id


class TimestampedResourceSerializer(HandleResourceMixin, serializers.Serializer):
    ep = serializers.CharField(max_length=255, help_text="Unique LwM2M Endpoint")
    val = serializers.ListField(
        child=serializers.DictField(
            child=NodeSerializer(),
        )
    )

    def create(self, validated_data):
        ep = validated_data["ep"]
        val = validated_data["val"]
        event_created = False
        endpoint, _ = Endpoint.objects.get_or_create(endpoint=ep, defaults={"site": Site.default})
        server_time = timezone.now()

        for item in val:
            for ts, data in item.items():
                nodes = data.get("nodes", {})

                for path, resource in nodes.items():
                    obj_id, instance_id = _parse_lwm2m_path(path)
                    if len(nodes) > 1 or len(val) > 1:
                        if not event_created:
                            self.create_event(endpoint, obj_id)
                            event_created = True

                    if ts == "null":
                        timestamp = server_time
                    else:
                        try:
                            timestamp = datetime.fromisoformat(ts)
                        except ValueError as exc:
                            raise serializers.ValidationError(
                                f"Invalid ISO timestamp '{ts}'."
                            ) from exc
                        if timezone.is_naive(timestamp):
                            timestamp = timestamp.replace(tzinfo=UTC)

                    self.handle_resource(
                        endpoint, obj_id, resource, ts=timestamp, instance_id=instance_id
                    )

        self.flush_resources()
        self.flush_fota(endpoint, from_registration_read=False)
        return endpoint
