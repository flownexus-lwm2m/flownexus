#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db.models.signals import post_save

from core import events

from .models import Endpoint, EndpointOperation, FirmwareUpdate


def publish_endpoint_change(kind: str, endpoint: Endpoint) -> None:
    """Publish a change event of the endpoint's site after the transaction commits."""
    events.publish(events.site_topic(endpoint.site_id, kind), [endpoint.pk])


def publish_site_transfer(
    endpoint_ids: list[int], old_site_id: int | None, new_site_id: int | None
) -> None:
    """Publish an endpoints event to the old and the new site of moved endpoints."""
    if not endpoint_ids:
        return
    for site_id in {old_site_id, new_site_id}:
        events.publish(events.site_topic(site_id, "endpoints"), endpoint_ids)


def _operation_saved(sender, instance: EndpointOperation, **kwargs) -> None:
    publish_endpoint_change("operations", instance.endpoint)


def _firmware_update_saved(sender, instance: FirmwareUpdate, **kwargs) -> None:
    publish_endpoint_change("firmware", instance.endpoint)


def connect_live_event_signals() -> None:
    post_save.connect(
        _operation_saved, sender=EndpointOperation, dispatch_uid="live_events_operation"
    )
    post_save.connect(
        _firmware_update_saved, sender=FirmwareUpdate, dispatch_uid="live_events_firmware"
    )
