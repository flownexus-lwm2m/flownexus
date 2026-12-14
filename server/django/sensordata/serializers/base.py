#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers

from core.logging import get_logger

from .. import latest
from ..fota import on_device_firmware_version, on_object5_report
from ..live_events import publish_endpoint_change
from ..models import Endpoint, Event, Resource, ResourceType

log = get_logger(__name__)

# Skip the last_seen_at write while the stored value is this fresh
LAST_SEEN_RESOLUTION = timedelta(seconds=5)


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
        self._pending_events: list[tuple[Event, list[Resource]]] = []
        self._unattached_resources: list[Resource] = []
        self._pending_object5: dict[int, Any] = {}
        self._pending_fw_version: str | None = None

    def create_event(self, ep, event_type):
        """
        Prepare an Event instance for the given endpoint and event type. The
        event is persisted in flush_resources() only if at least one resource
        is stored.
        """
        self.event = Event(endpoint=ep, event_type=event_type)
        self._pending_events.append((self.event, []))

    def handle_resource(self, ep, obj_id, res, ts=None, *, instance_id: int = 0):
        ep_log = log.bind(device_id=ep.endpoint)
        if not 0 <= instance_id <= 65534:
            raise serializers.ValidationError(
                f"Object instance_id {instance_id} out of range [0, 65534]."
            )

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

        resource_ts = ts if ts is not None else timezone.now()
        size_bytes = None
        if res_type.data_type == ResourceType.OPAQUE:
            binary_value = bytes.fromhex(res["value"])
            size_bytes = len(binary_value)
            value_kwargs: dict[str, Any] = {"binary_value": binary_value}
        else:
            value_kwargs = {data_type: res["value"]}

        is_pending_event = (
            self.event is not None
            and bool(self._pending_events)
            and self._pending_events[-1][0] is self.event
        )
        resource = Resource(
            endpoint=ep,
            resource_type=res_type,
            instance_id=instance_id,
            resource_instance_id=-1,
            event=None if is_pending_event else self.event,
            timestamp_created=resource_ts,
            **value_kwargs,
        )
        if is_pending_event:
            self._pending_events[-1][1].append(resource)
        else:
            self._unattached_resources.append(resource)

        event_type = self.event.event_type if self.event is not None else None
        res_log.debug(
            "ingest.resource_stored",
            f"Stored {resource_path} ({res_type.name}) for {ep.endpoint}",
            instance_id=instance_id,
            resource_name=res_type.name,
            data_type=res_type.data_type,
            size_bytes=size_bytes,
            event_type=event_type,
            resource_ts=ts.isoformat() if ts is not None else None,
        )

        if res_type.object_id == 5 and instance_id == 0:
            self._pending_object5[res_type.resource_id] = res["value"]
        elif res_type.object_id == 3 and instance_id == 0 and res_type.resource_id == 3:
            self._pending_fw_version = res["value"]

    def flush_resources(self):
        """Persist buffered resources idempotently without keeping empty events."""
        endpoints = {res.endpoint.pk: res.endpoint for res in self._unattached_resources}
        endpoints |= {ev.endpoint.pk: ev.endpoint for ev, res in self._pending_events if res}
        if self._unattached_resources:
            unattached = self._unattached_resources
            self._unattached_resources = []
            Resource.objects.bulk_create(unattached, ignore_conflicts=True)
            latest.record(unattached)

        pending_events = self._pending_events
        self._pending_events = []
        for ev, resources in pending_events:
            if not resources:
                if self.event is ev:
                    self.event = None
                continue
            ev_timestamps = {res.timestamp_created for res in resources}
            with transaction.atomic():
                ev.save()
                for res in resources:
                    res.event = ev
                Resource.objects.bulk_create(resources, ignore_conflicts=True)
                inserted = Resource.objects.filter(
                    endpoint_id=ev.endpoint_id,
                    event=ev,
                    timestamp_created__in=ev_timestamps,
                ).exists()
                if not inserted:
                    transaction.set_rollback(True)
                    ev.pk = None
                    if self.event is ev:
                        self.event = None
                else:
                    latest.record(resources)
        if endpoints:
            now = timezone.now()
            Endpoint.objects.filter(pk__in=endpoints).filter(
                Q(last_seen_at__isnull=True) | Q(last_seen_at__lt=now - LAST_SEEN_RESOLUTION)
            ).update(last_seen_at=now)
        for endpoint in endpoints.values():
            publish_endpoint_change("data", endpoint)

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
