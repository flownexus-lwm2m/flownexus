#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""LwM2M ingest: normalize Leshan payloads into readings, store them, run post-ingest hooks."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from core.logging import get_logger

from . import latest
from .fota import (
    is_leftover_report,
    needs_version_check,
    on_device_firmware_version,
    on_object5_report,
)
from .live_events import publish_endpoint_change
from .models import (
    Endpoint,
    EndpointOperation,
    Event,
    FirmwareUpdate,
    Observation,
    Resource,
    ResourceType,
    Site,
)
from .services import queue_mode_awake
from .tasks import process_pending_operations, read_device_object, read_firmware_object

log = get_logger(__name__)

# Skip the last_seen_at write while the stored value is this fresh
LAST_SEEN_RESOLUTION = timedelta(seconds=5)
# Registration events are stored as resources of the internal object 10240
EVENT_RESOURCE_IDS = {"registered": 0, "unregistered": 1, "updated": 2}
MAX_INSTANCE_ID = 65534
# Operations that process_pending_operations can dispatch, recover, or reconcile.
_PENDING_OP_Q = Q(
    status__in=(EndpointOperation.Status.QUEUED, EndpointOperation.Status.SENDING)
) | Q(status=EndpointOperation.Status.AMBIGUOUS, resource_type__object_id=5)


class IngestError(ValueError):
    """A payload that passed wire validation but cannot be stored."""


class TransportDowngradeError(IngestError):
    """Plaintext traffic for an endpoint that has used DTLS (possible endpoint hijack)."""

    def __init__(self, ep: str, recorded: str):
        super().__init__(f"Endpoint {ep} uses DTLS; plaintext traffic is rejected.")
        self.ep = ep
        self.recorded = recorded


def check_transport(endpoint: Endpoint | None, transport_security: str | None) -> None:
    """Reject plaintext traffic once an endpoint has used DTLS; never downgrades the record."""
    if (
        endpoint is not None
        and transport_security == Endpoint.TransportSecurity.PLAINTEXT
        and endpoint.transport_security == Endpoint.TransportSecurity.DTLS_X509
    ):
        raise TransportDowngradeError(endpoint.endpoint, endpoint.transport_security)


class Source(StrEnum):
    DEVICE = "device"
    REGISTRATION_READ = "registration_read"
    FIRMWARE_READ = "firmware_read"
    OBSERVE = "observe"
    OBSERVE_READ = "observe_read"  # initial value in the answer to an Observe


OBSERVED_SOURCES = (Source.OBSERVE, Source.OBSERVE_READ)


@dataclass(frozen=True)
class Reading:
    """One resource node; values maps resource instance id (-1 for a single resource) to raw."""

    object_id: int
    instance_id: int
    resource_id: int
    kind: str
    data_type: str
    values: dict[int, str | None]
    timestamp: datetime

    @property
    def path(self) -> str:
        return f"{self.object_id}/{self.resource_id}"


@dataclass
class ReadingGroup:
    """Readings stored under one Event of event_type, or without an Event if it is None."""

    event_type: int | None
    readings: list[Reading] = field(default_factory=list)


PostIngestHook = Callable[[Endpoint, list[Reading], Source], None]


def reading(
    node: dict[str, Any],
    object_id: int,
    timestamp: datetime,
    *,
    instance_id: int = 0,
    resource_id: int | None = None,
    resource_instance_id: int | None = None,
) -> Reading:
    """Normalize a node; a resourceInstance node needs resource_id and resource_instance_id."""
    if not 0 <= instance_id <= MAX_INSTANCE_ID:
        raise IngestError(f"Object instance_id {instance_id} out of range [0, 65534].")
    kind = node["kind"]
    if kind == "resourceInstance":
        if resource_id is None or resource_instance_id is None:
            raise IngestError("A resourceInstance needs a path /object/instance/resource/instance.")
        values = {resource_instance_id: node.get("value")}
    elif kind == "multiResource":
        resource_id = node["id"]
        values = {}
        for key, value in (node.get("values") or {}).items():
            try:
                values[int(key)] = value
            except ValueError as exc:
                raise IngestError(f"Invalid resource instance id '{key}'.") from exc
    else:
        resource_id = node["id"]
        values = {-1: node.get("value")}
    if any(
        not -1 <= ri <= MAX_INSTANCE_ID or (ri < 0 and kind != "singleResource") for ri in values
    ):
        raise IngestError("Resource instance id out of range [0, 65534].")
    return Reading(object_id, instance_id, resource_id, kind, node["type"], values, timestamp)


def parse_path(path: str) -> tuple[int, int, int, int | None]:
    """Return object, instance, resource and resource instance (None) of a node path."""
    parts = path.strip("/").split("/")
    if len(parts) not in (3, 4):
        raise IngestError(f"Invalid LwM2M resource path '{path}'.")
    try:
        ids = [int(part) for part in parts]
    except ValueError as exc:
        raise IngestError(f"Invalid LwM2M resource path '{path}'.") from exc
    obj_id, instance_id, resource_id = ids[:3]
    if not 0 <= instance_id <= MAX_INSTANCE_ID:
        raise IngestError(
            f"Object instance_id {instance_id} in path '{path}' out of range [0, 65534]."
        )
    return obj_id, instance_id, resource_id, ids[3] if len(ids) == 4 else None


def _parse_timestamp(ts: str, server_time: datetime) -> datetime:
    if ts == "null":
        return server_time
    try:
        timestamp = datetime.fromisoformat(ts)
    except ValueError as exc:
        raise IngestError(f"Invalid ISO timestamp '{ts}'.") from exc
    return timestamp.replace(tzinfo=UTC) if timezone.is_naive(timestamp) else timestamp


def ingest_single(
    ep: str, obj_id: int, node: dict, *, instance_id: int = 0, source: Source = Source.DEVICE
) -> Endpoint:
    group = ReadingGroup(None, [reading(node, obj_id, timezone.now(), instance_id=instance_id)])
    return ingest(ep, [group], source=source)


def ingest_composite(
    ep: str, objects: dict[str, dict], *, source: Source = Source.DEVICE
) -> Endpoint:
    """Store path-keyed objects; each object gets its own Event."""
    now = timezone.now()
    groups = []
    for obj in objects.values():
        group = ReadingGroup(obj["id"])
        for instance in obj.get("instances", []):
            for node in instance["resources"]:
                group.readings.append(reading(node, obj["id"], now, instance_id=instance["id"]))
        groups.append(group)
    return ingest(ep, groups, source=source)


def ingest_timestamped(
    ep: str,
    val: list[dict],
    *,
    source: Source = Source.DEVICE,
    transport_security: str | None = None,
) -> Endpoint:
    """Store timestamped nodes; nodes of a multi-node or multi-entry payload share one Event."""
    endpoint = None
    if transport_security is not None:
        # Lock a row even on first contact, so a concurrent registration cannot slip in.
        endpoint, _ = Endpoint.objects.select_for_update().get_or_create(
            endpoint=ep,
            defaults={"site": Site.default, "transport_security": transport_security},
        )
        check_transport(endpoint, transport_security)
        if endpoint.transport_security != transport_security:
            endpoint.transport_security = transport_security
            endpoint.save(update_fields=["transport_security"])
    now = timezone.now()
    loose = ReadingGroup(None)
    shared: ReadingGroup | None = None
    for item in val:
        for ts, data in item.items():
            nodes = data.get("nodes", {})
            for path, node in nodes.items():
                obj_id, instance_id, resource_id, resource_instance_id = parse_path(path)
                if (resource_instance_id is None) != (node["kind"] != "resourceInstance"):
                    raise IngestError(f"Path '{path}' does not match node kind '{node['kind']}'.")
                if resource_instance_id is not None and node["id"] != resource_instance_id:
                    raise IngestError(f"Path '{path}' does not match node id {node['id']}.")
                if len(nodes) > 1 or len(val) > 1:
                    shared = shared or ReadingGroup(obj_id)
                    group = shared
                else:
                    group = loose
                group.readings.append(
                    reading(
                        node,
                        obj_id,
                        _parse_timestamp(ts, now),
                        instance_id=instance_id,
                        resource_id=resource_id,
                        resource_instance_id=resource_instance_id,
                    )
                )
    groups = [g for g in (loose, shared) if g is not None]
    return ingest(ep, groups, source=source, endpoint=endpoint)


def ingest(
    ep: str,
    groups: list[ReadingGroup],
    *,
    source: Source = Source.DEVICE,
    endpoint: Endpoint | None = None,
) -> Endpoint:
    """Validate and store readings, then run the post-ingest hooks; call inside a transaction."""
    if endpoint is None:
        endpoint, _ = Endpoint.objects.get_or_create(endpoint=ep, defaults={"site": Site.default})
    types = _resource_types(r for g in groups for r in g.readings)
    batches: list[tuple[Event | None, list[Resource]]] = []
    prunes: list[tuple[ResourceType, Reading]] = []
    known: list[Reading] = []
    for group in groups:
        resources: list[Resource] = []
        for r in group.readings:
            res_type = types.get((r.object_id, r.resource_id))
            if res_type is None:
                log.warning(
                    "ingest.unknown_resource_type",
                    f"Skipping {ep}: no ResourceType {r.path}",
                    device_id=ep,
                    resource_path=r.path,
                )
                continue
            resources += _resources(endpoint, r, res_type, group.event_type)
            if r.kind == "multiResource":
                prunes.append((res_type, r))
            known.append(r)
        event = None
        if group.event_type is not None:
            event = Event(endpoint=endpoint, event_type=group.event_type)
        batches.append((event, resources))

    _store(endpoint, batches, prunes)
    for hook in POST_INGEST_HOOKS:
        hook(endpoint, known, source)
    return endpoint


def _resource_types(readings: Iterable[Reading]) -> dict[tuple[int, int], ResourceType]:
    keys = {(r.object_id, r.resource_id) for r in readings}
    if not keys:
        return {}
    query = Q()
    for object_id, resource_id in keys:
        query |= Q(object_id=object_id, resource_id=resource_id)
    return {(t.object_id, t.resource_id): t for t in ResourceType.objects.filter(query)}


def _resources(
    endpoint: Endpoint, r: Reading, res_type: ResourceType, event_type: int | None
) -> list[Resource]:
    res_log = log.bind(device_id=endpoint.endpoint, resource_path=r.path)
    value_field = ResourceType.VALUE_FIELDS.get(r.data_type)
    if not value_field:
        err = f"Unsupported data type '{r.data_type}', skipping..."
        res_log.warning("ingest.unsupported_data_type", err, data_type=r.data_type)
        raise IngestError(err)
    if value_field != res_type.get_value_field():
        raise IngestError(
            f"Mismatch between ResourceType.data_type '{res_type.get_value_field()}' "
            f"and Resource value type '{value_field}'"
        )

    resources = []
    size_bytes = None
    for ri, raw in sorted(r.values.items()):
        if raw is None:
            raise IngestError(f"Missing value for {r.path}.")
        if res_type.data_type == ResourceType.OPAQUE:
            try:
                binary_value = bytes.fromhex(raw)
            except ValueError as exc:
                raise IngestError(f"Invalid hex value for {r.path}.") from exc
            size_bytes = (size_bytes or 0) + len(binary_value)
            value_kwargs: dict[str, Any] = {"binary_value": binary_value}
        else:
            value_kwargs = {value_field: raw}
        resources.append(
            Resource(
                endpoint=endpoint,
                resource_type=res_type,
                instance_id=r.instance_id,
                resource_instance_id=ri,
                timestamp_created=r.timestamp,
                **value_kwargs,
            )
        )
    res_log.debug(
        "ingest.resource_stored",
        f"Stored {r.path} ({res_type.name}) for {endpoint.endpoint}",
        instance_id=r.instance_id,
        resource_kind=r.kind,
        resource_instances=len(r.values) if r.kind != "singleResource" else None,
        resource_name=res_type.name,
        data_type=res_type.data_type,
        size_bytes=size_bytes,
        event_type=event_type,
        resource_ts=r.timestamp.isoformat(),
    )
    return resources


def _store(
    endpoint: Endpoint,
    batches: list[tuple[Event | None, list[Resource]]],
    prunes: list[tuple[ResourceType, Reading]],
) -> None:
    """Store idempotently; an Event whose resources were all duplicates is rolled back."""
    touched = bool(prunes)
    for event, resources in batches:
        if not resources:
            continue
        touched = True
        if event is None:
            Resource.objects.bulk_create(resources, ignore_conflicts=True)
            latest.record(resources)
            continue
        with transaction.atomic():
            event.save()
            for res in resources:
                res.event = event
            Resource.objects.bulk_create(resources, ignore_conflicts=True)
            inserted = Resource.objects.filter(
                endpoint_id=endpoint.pk,
                event=event,
                timestamp_created__in={res.timestamp_created for res in resources},
            ).exists()
            if inserted:
                latest.record(resources)
            else:
                transaction.set_rollback(True)
    for res_type, r in prunes:
        latest.prune_instances(endpoint, res_type, r.instance_id, set(r.values), r.timestamp)
    if not touched:
        return
    now = timezone.now()
    resolution = (
        min(LAST_SEEN_RESOLUTION, queue_mode_awake() / 5)
        if endpoint.uses_queue_mode
        else LAST_SEEN_RESOLUTION
    )
    Endpoint.objects.filter(pk=endpoint.pk).filter(
        Q(last_seen_at__isnull=True) | Q(last_seen_at__lt=now - resolution)
    ).update(last_seen_at=now)
    publish_endpoint_change("data", endpoint)


def _observation_hook(endpoint: Endpoint, readings: list[Reading], source: Source) -> None:
    if source not in OBSERVED_SOURCES:
        return
    paths = set()
    for r in readings:
        instance = f"/{r.object_id}/{r.instance_id}"
        paths |= {instance, f"{instance}/{r.resource_id}"}
    Observation.objects.filter(endpoint=endpoint, path__in=paths).update(
        last_notification_at=timezone.now()
    )


def _fota_hook(endpoint: Endpoint, readings: list[Reading], source: Source) -> None:
    if source is Source.FIRMWARE_READ:
        return  # read_firmware_object reconciles Object 5 itself
    object5: dict[int, Any] = {}
    fw_version = None
    for r in readings:
        if r.kind != "singleResource" or r.instance_id != 0:
            continue
        if r.object_id == 5:
            object5[r.resource_id] = r.values[-1]
        elif r.object_id == 3 and r.resource_id == 3:
            fw_version = r.values[-1]
    if object5 and not (source in OBSERVED_SOURCES and is_leftover_report(endpoint, object5)):
        on_object5_report(endpoint, object5)
    if fw_version is not None:
        on_device_firmware_version(
            endpoint, fw_version, from_registration_read=source is Source.REGISTRATION_READ
        )


def _schedule_pending_dispatch(endpoint: Endpoint) -> None:
    if (
        EndpointOperation.objects.filter(_PENDING_OP_Q, endpoint=endpoint).exists()
        or endpoint.observations.filter(status=Observation.Status.PENDING).exists()
    ):
        endpoint_id = endpoint.endpoint
        transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))


def _queue_mode_dispatch_hook(endpoint: Endpoint, readings: list[Reading], source: Source) -> None:
    """Dispatch queued operations when a Queue Mode device wakes to report data."""
    if source not in (Source.DEVICE, Source.OBSERVE):
        return
    if not endpoint.registered or not endpoint.uses_queue_mode:
        return
    _schedule_pending_dispatch(endpoint)


POST_INGEST_HOOKS: tuple[PostIngestHook, ...] = (
    _observation_hook,
    _fota_hook,
    _queue_mode_dispatch_hook,
)


def record_registration_event(
    ep: str,
    event: str,
    time: datetime,
    *,
    lifetime: int | None = None,
    binding_mode: str | None = None,
    transport_security: str | None = None,
) -> Endpoint:
    """Store a registration, registration update or deregistration seen by Leshan."""
    with transaction.atomic():
        endpoint = Endpoint.objects.select_for_update().filter(endpoint=ep).first()
        if endpoint is None:
            try:
                with transaction.atomic():
                    Endpoint.objects.create(endpoint=ep, site=Site.default())
            except IntegrityError:
                pass
            endpoint = Endpoint.objects.select_for_update().get(endpoint=ep)
        check_transport(endpoint, transport_security)

        ep_log = log.bind(device_id=endpoint.endpoint, registration_event=event)
        res_type = ResourceType.objects.get(object_id=10240, resource_id=EVENT_RESOURCE_IDS[event])
        existing = Resource.objects.filter(
            endpoint=endpoint,
            resource_type=res_type,
            instance_id=0,
            resource_instance_id=-1,
            timestamp_created=time,
        ).exists()
        if existing:
            ep_log.debug(
                "device.registration_duplicate",
                f"Ignoring duplicate {event} of {endpoint.endpoint} at {time.isoformat()}",
            )
            return endpoint

        resource = Resource(
            endpoint=endpoint,
            resource_type=res_type,
            instance_id=0,
            resource_instance_id=-1,
            int_value=int(time.timestamp() * 1000),
            timestamp_created=time,
        )
        Resource.objects.bulk_create([resource], ignore_conflicts=True)
        latest.record([resource])

        if (
            endpoint.last_registration_event_at is not None
            and time < endpoint.last_registration_event_at
        ):
            ep_log.warning(
                "device.registration_stale",
                f"Ignoring {event} of {endpoint.endpoint} older than its last event",
            )
            return endpoint

        endpoint.registered = event != "unregistered"
        endpoint.last_registration_event_at = time
        update_fields = ["registered", "last_registration_event_at"]
        if endpoint.registered:
            endpoint.last_seen_at = max(filter(None, (endpoint.last_seen_at, time)))
            update_fields.append("last_seen_at")
            for name, value in (
                ("lifetime", lifetime),
                ("binding_mode", binding_mode),
                ("transport_security", transport_security),
            ):
                if value is not None:
                    setattr(endpoint, name, value)
                    update_fields.append(name)
        endpoint.save(update_fields=update_fields)
        publish_endpoint_change("endpoints", endpoint)
        endpoint_id = endpoint.endpoint
        if event in ("registered", "unregistered"):
            ep_log.info(f"device.{event}", f"Device {endpoint_id} {event}")
            # Leshan drops the observations of the previous registration
            endpoint.observations.update(status=Observation.Status.PENDING, failure_reason="")
        active_update = (
            FirmwareUpdate.objects.select_related("execute_operation")
            .filter(endpoint=endpoint, status__in=FirmwareUpdate.ACTIVE_STATUSES)
            .first()
            if endpoint.registered
            else None
        )
        should_read_device = event == "registered" or (
            active_update is not None and needs_version_check(active_update)
        )
        if should_read_device:
            transaction.on_commit(lambda: read_device_object.delay(endpoint_id))
        if endpoint.registered:
            pending_statuses = set(
                EndpointOperation.objects.filter(_PENDING_OP_Q, endpoint=endpoint).values_list(
                    "status", flat=True
                )
            )
            has_ambiguous_fota = EndpointOperation.Status.AMBIGUOUS in pending_statuses
            if (
                active_update is not None
                and active_update.status != FirmwareUpdate.Status.PENDING
                and not has_ambiguous_fota
            ):
                transaction.on_commit(lambda: read_firmware_object.delay(endpoint_id))
            if pending_statuses or active_update or endpoint.observations.exists():
                transaction.on_commit(lambda: process_pending_operations.delay(endpoint_id))
        return endpoint
