#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import IntegrityError, transaction
from rest_framework import serializers

from core.logging import get_logger

from .. import latest
from ..live_events import publish_endpoint_change
from ..models import Endpoint, EndpointOperation, Resource, ResourceType, Site
from ..tasks import process_pending_operations, read_device_object

log = get_logger(__name__)

# Registration events are stored as resources of the internal object 10240
EVENT_RESOURCE_IDS = {"registered": 0, "unregistered": 1, "updated": 2}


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

    def create(self, validated_data):
        ep_name = validated_data["ep"]
        event = validated_data["event"]
        event_time = validated_data["time"]
        time_ms = int(event_time.timestamp() * 1000)

        with transaction.atomic():
            endpoint = Endpoint.objects.select_for_update().filter(endpoint=ep_name).first()
            if endpoint is None:
                try:
                    with transaction.atomic():
                        Endpoint.objects.create(endpoint=ep_name, site=Site.default())
                except IntegrityError:
                    pass
                endpoint = Endpoint.objects.select_for_update().get(endpoint=ep_name)

            ep_log = log.bind(device_id=endpoint.endpoint, registration_event=event)
            res_type = ResourceType.objects.get(
                object_id=10240, resource_id=EVENT_RESOURCE_IDS[event]
            )
            existing = Resource.objects.filter(
                endpoint=endpoint,
                resource_type=res_type,
                instance_id=0,
                resource_instance_id=-1,
                timestamp_created=event_time,
            ).exists()
            if existing:
                ep_log.debug(
                    "device.registration_duplicate",
                    f"Ignoring duplicate {event} of {endpoint.endpoint} at "
                    f"{event_time.isoformat()}",
                )
                return endpoint

            resource = Resource(
                endpoint=endpoint,
                resource_type=res_type,
                instance_id=0,
                resource_instance_id=-1,
                int_value=time_ms,
                timestamp_created=event_time,
            )
            Resource.objects.bulk_create([resource], ignore_conflicts=True)
            latest.record([resource])

            if (
                endpoint.last_registration_event_at is not None
                and event_time < endpoint.last_registration_event_at
            ):
                ep_log.warning(
                    "device.registration_stale",
                    f"Ignoring {event} of {endpoint.endpoint} older than its last event",
                )
                return endpoint

            endpoint.registered = event != "unregistered"
            endpoint.last_registration_event_at = event_time
            update_fields = ["registered", "last_registration_event_at"]
            if endpoint.registered:
                endpoint.last_seen_at = max(filter(None, (endpoint.last_seen_at, event_time)))
                update_fields.append("last_seen_at")
                for field in ("lifetime", "binding_mode"):
                    if field in validated_data:
                        setattr(endpoint, field, validated_data[field])
                        update_fields.append(field)
            endpoint.save(update_fields=update_fields)
            publish_endpoint_change("endpoints", endpoint)
            endpoint_id = endpoint.endpoint
            if event in ("registered", "unregistered"):
                ep_log.info(f"device.{event}", f"Device {endpoint_id} {event}")
            if event == "registered":
                transaction.on_commit(lambda: read_device_object.delay(endpoint_id))
            if endpoint.registered:
                has_pending = EndpointOperation.objects.filter(
                    endpoint=endpoint,
                    status__in=(
                        EndpointOperation.Status.QUEUED,
                        EndpointOperation.Status.SENDING,
                        EndpointOperation.Status.AMBIGUOUS,
                    ),
                ).exists()
                if has_pending:
                    transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))
            return endpoint
