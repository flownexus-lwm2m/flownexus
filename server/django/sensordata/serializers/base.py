#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from typing import Any

from rest_framework import serializers

from core.logging import get_logger

from ..fota import on_device_firmware_version, on_object5_report
from ..models import Event, EventResource, Resource, ResourceType

log = get_logger(__name__)


class ResourceDataSerializer(serializers.Serializer):
    KIND_CHOICES = [
        "singleResource",
        "multiResource",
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


class HandleResourceMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.event = None
        self._pending_object5: dict[int, Any] = {}
        self._pending_fw_version: str | None = None

    def create_event(self, ep, event_type):
        """
        Create an Event instance for the given endpoint and event type. If no event
        is created, the resource data won't be associated with any event.
        """
        event_data = {
            "endpoint": ep,
            "event_type": event_type,
        }
        self.event = Event.objects.create(**event_data)

    def handle_resource(self, ep, obj_id, res, ts=None):
        ep_log = log.bind(device_id=ep.endpoint)
        # Some LwM2M Resources are currently unsupported, we can skip them for now.
        if res["kind"] == "multiResource":
            ep_log.warning(
                "ingest.unsupported_kind",
                f"Skipping unsupported multiResource for {ep.endpoint} on object {obj_id}",
                object_id=obj_id,
                resource_kind=res["kind"],
            )
            return

        res_id = res["id"]
        resource_path = f"{obj_id}/{res_id}"
        res_log = ep_log.bind(resource_path=resource_path)
        res_type = ResourceType.objects.filter(object_id=obj_id, resource_id=res_id).first()
        if res_type is None:
            res_log.warning(
                "ingest.unknown_resource_type",
                f"Skipping {ep.endpoint}: no ResourceType {resource_path}",
            )
            return

        # Validate that datatype is matching the resource type
        data_type = dict(ResourceType.TYPE_CHOICES).get(res["type"])
        res_data_type = dict(ResourceType.TYPE_CHOICES).get(res_type.data_type)
        if not data_type:
            err = f"Unsupported data type '{res['type']}', skipping..."
            res_log.warning(
                "ingest.unsupported_data_type",
                err,
                data_type=res["type"],
            )
            raise serializers.ValidationError(err)
        if data_type != res_data_type:
            err = (
                f"Mismatch between ResourceType.data_type '{res_data_type}' "
                f"and Resource value type '{data_type}'"
            )
            raise serializers.ValidationError(err)

        # Create the Resource instance based on value type
        size_bytes = None
        if res_type.data_type == ResourceType.OPAQUE:
            binary_value = bytes.fromhex(res["value"])
            size_bytes = len(binary_value)
            resource_data = {
                "endpoint": ep,
                "resource_type": res_type,
                "binary_value": binary_value,
                **({"timestamp_created": ts} if ts is not None else {}),
            }
        else:
            resource_data = {
                "endpoint": ep,
                "resource_type": res_type,
                data_type: res["value"],
                **({"timestamp_created": ts} if ts is not None else {}),
            }
        created_res = Resource.objects.create(**resource_data)

        # Create EventResource linking the event and the resource
        event_type = None
        if self.event is not None:
            EventResource.objects.create(event=self.event, resource=created_res)
            event_type = self.event.event_type

        res_log.debug(
            "ingest.resource_stored",
            f"Stored {resource_path} ({res_type.name}) for {ep.endpoint}",
            resource_name=res_type.name,
            data_type=res_type.data_type,
            size_bytes=size_bytes,
            event_type=event_type,
            resource_ts=ts.isoformat() if ts is not None else None,
        )

        # Buffer Object 5 and 3/0/3 updates so an entire ingest payload is processed
        # as one order-independent batch via flush_fota().
        if res_type.object_id == 5:
            self._pending_object5[res_type.resource_id] = res["value"]
        elif res_type.object_id == 3 and res_type.resource_id == 3:
            self._pending_fw_version = res["value"]

    def flush_fota(self, ep, *, from_registration_read: bool = False):
        """Process buffered Object 5 and 3/0/3 resources for this ingest batch."""
        object5_batch = self._pending_object5
        fw_version = self._pending_fw_version
        self._pending_object5 = {}
        self._pending_fw_version = None

        if object5_batch:
            on_object5_report(ep, object5_batch)
        if fw_version is not None:
            on_device_firmware_version(
                ep, fw_version, from_registration_read=from_registration_read
            )
