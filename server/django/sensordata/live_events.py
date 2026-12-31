#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from collections.abc import Iterable, Mapping

from django.db.models.signals import post_save

from core import events

from .models import Endpoint, EndpointOperation, FirmwareUpdate


def publish_summary(site_id: int) -> None:
    """Notify the Overview of a site; Subscription coalesces summary per EVENTS_SUMMARY_SECONDS."""
    events.publish(events.site_topic(site_id, "summary"), [])


def publish_endpoint_change(kind: str, endpoint: Endpoint) -> None:
    """Publish a change event of the endpoint's site after the transaction commits."""
    events.publish(events.site_topic(endpoint.site_id, kind), [endpoint.pk])
    publish_summary(endpoint.site_id)


def publish_endpoint_changes(kind: str, endpoints: Iterable[Endpoint]) -> None:
    """Publish one change event per site for all given endpoints."""
    by_site: dict[int, list[int]] = {}
    for endpoint in endpoints:
        by_site.setdefault(endpoint.site_id, []).append(endpoint.pk)
    for site_id, endpoint_ids in by_site.items():
        events.publish(events.site_topic(site_id, kind), endpoint_ids)
        publish_summary(site_id)


def publish_data_changes(endpoints: Iterable[Endpoint]) -> None:
    """Publish one data event per site for all given endpoints."""
    publish_endpoint_changes("data", endpoints)


def publish_site_transfer(endpoint_ids: list[int], old_site_id: int, new_site_id: int) -> None:
    """Publish an endpoints event to the old and the new site of moved endpoints."""
    if not endpoint_ids:
        return
    for site_id in {old_site_id, new_site_id}:
        events.publish(events.site_topic(site_id, "endpoints"), endpoint_ids)
        publish_summary(site_id)


def publish_reachability_changes(changes: Mapping[int, list[int]]) -> int:
    """Publish endpoints events for endpoints whose derived reachability changed."""
    count = 0
    for site_id, endpoint_ids in changes.items():
        if not endpoint_ids:
            continue
        events.publish(events.site_topic(site_id, "endpoints"), endpoint_ids)
        publish_summary(site_id)
        count += len(endpoint_ids)
    return count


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
