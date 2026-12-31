#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""LwM2M ingest: normalize Leshan payloads into readings, store them, run post-ingest hooks."""

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from time import monotonic
from typing import Any

from django.db import IntegrityError, connection, transaction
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
from .live_events import publish_data_changes, publish_endpoint_change
from .models import (
    Endpoint,
    EndpointOperation,
    Event,
    FirmwareUpdate,
    Observation,
    ResourceType,
    Site,
)
from .services import queue_mode_awake
from .tasks import process_pending_operations, read_device_object, read_firmware_object

log = get_logger(__name__)

# Skip the last_seen_at write while the stored value is this fresh
LAST_SEEN_RESOLUTION = timedelta(seconds=30)
RESOURCE_TYPE_TTL_SECONDS = 60.0
# Registration events are stored as resources of the internal object 10240
EVENT_RESOURCE_IDS = {"registered": 0, "unregistered": 1, "updated": 2}
MAX_INSTANCE_ID = 65534
_INT64 = range(-(2**63), 2**63)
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
    REBOOT_READ = "reboot_read"  # registration read after the reboot of a firmware update
    FIRMWARE_READ = "firmware_read"
    OBSERVE = "observe"
    OBSERVE_READ = "observe_read"  # initial value in the answer to an Observe
    OPERATOR_READ = "operator_read"  # answer to a Read operation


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
    ep: str,
    objects: dict[str, dict],
    *,
    source: Source = Source.DEVICE,
    timestamp: datetime | None = None,
) -> Endpoint:
    """Store path-keyed objects; each object gets its own Event."""
    now = timestamp or timezone.now()
    groups = []
    for obj in objects.values():
        group = ReadingGroup(obj["id"])
        for instance in obj.get("instances", []):
            for node in instance["resources"]:
                group.readings.append(reading(node, obj["id"], now, instance_id=instance["id"]))
        groups.append(group)
    return ingest(ep, groups, source=source)


@dataclass(frozen=True)
class TimestampedPayload:
    """A validated Send or notification; transport_security None skips the downgrade check."""

    ep: str
    val: list[dict]
    source: Source = Source.DEVICE
    transport_security: str | None = None


@dataclass
class _Prepared:
    """Validated rows of one payload, without endpoint and event ID."""

    groups: list[tuple[int | None, list[tuple]]] = field(default_factory=list)
    prunes: list[tuple[ResourceType, Reading]] = field(default_factory=list)
    known: list[Reading] = field(default_factory=list)


def ingest_timestamped(
    ep: str,
    val: list[dict],
    *,
    source: Source = Source.DEVICE,
    transport_security: str | None = None,
) -> None:
    """Store timestamped nodes; nodes of a multi-node or multi-entry payload share one Event."""
    errors = ingest_timestamped_batch([TimestampedPayload(ep, val, source, transport_security)])
    if errors:
        raise errors[0]


def ingest_timestamped_batch(payloads: Sequence[TimestampedPayload]) -> dict[int, IngestError]:
    """Store all valid payloads and return the errors of the others by index.

    Call inside a transaction. A rejected payload writes nothing.
    """
    errors: dict[int, IngestError] = {}
    endpoints = {
        e.endpoint: e for e in Endpoint.objects.filter(endpoint__in={p.ep for p in payloads})
    }
    parsed: list[tuple[int, TimestampedPayload, list[ReadingGroup]]] = []
    for index, payload in enumerate(payloads):
        try:
            if (endpoint := endpoints.get(payload.ep)) is not None:
                check_transport(endpoint, payload.transport_security)
            parsed.append((index, payload, _timestamped_groups(payload.val)))
        except IngestError as exc:
            errors[index] = exc

    types = _resource_types(
        (r.object_id, r.resource_id) for _, _, groups in parsed for g in groups for r in g.readings
    )
    items: list[tuple[Endpoint, _Prepared, Source]] = []
    for index, payload, groups in parsed:
        try:
            prepared = _prepare(payload.ep, groups, types)
            items.append((_sending_endpoint(payload, endpoints), prepared, payload.source))
        except IngestError as exc:
            errors[index] = exc
    _store(items)
    return errors


def _sending_endpoint(payload: TimestampedPayload, endpoints: dict[str, Endpoint]) -> Endpoint:
    """Return the endpoint; lock its row only to create it or to record another transport."""
    transport = payload.transport_security
    endpoint = endpoints.get(payload.ep)
    if endpoint is not None and transport in (None, endpoint.transport_security):
        return endpoint
    # Lock a row even on first contact, so a concurrent registration cannot slip in.
    endpoint, _ = Endpoint.objects.select_for_update().get_or_create(
        endpoint=payload.ep,
        defaults={"site": Site.default, "transport_security": transport or ""},
    )
    if transport is not None:
        check_transport(endpoint, transport)
        if endpoint.transport_security != transport:
            endpoint.transport_security = transport
            endpoint.save(update_fields=["transport_security"])
    endpoints[payload.ep] = endpoint
    return endpoint


def _timestamped_groups(val: list[dict]) -> list[ReadingGroup]:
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
    return [g for g in (loose, shared) if g is not None]


def ingest(ep: str, groups: list[ReadingGroup], *, source: Source = Source.DEVICE) -> Endpoint:
    """Validate and store readings, then run the post-ingest hooks; call inside a transaction."""
    types = _resource_types((r.object_id, r.resource_id) for g in groups for r in g.readings)
    prepared = _prepare(ep, groups, types)
    endpoint, _ = Endpoint.objects.get_or_create(endpoint=ep, defaults={"site": Site.default})
    _store([(endpoint, prepared, source)])
    return endpoint


_resource_type_cache: dict[tuple[int, int], tuple[float, ResourceType]] = {}


def clear_resource_type_cache() -> None:
    _resource_type_cache.clear()


def _resource_types(keys: Iterable[tuple[int, int]]) -> dict[tuple[int, int], ResourceType]:
    """Return the known types; unknown ones are looked up again on every call."""
    now = monotonic()
    types: dict[tuple[int, int], ResourceType] = {}
    query = Q()
    for key in set(keys):
        expires, res_type = _resource_type_cache.get(key, (0.0, None))
        if res_type is not None and now < expires:
            types[key] = res_type
        else:
            query |= Q(object_id=key[0], resource_id=key[1])
    if query:
        for res_type in ResourceType.objects.filter(query):
            key = (res_type.object_id, res_type.resource_id)
            types[key] = res_type
            _resource_type_cache[key] = (now + RESOURCE_TYPE_TTL_SECONDS, res_type)
    return types


def _prepare(
    ep: str, groups: list[ReadingGroup], types: dict[tuple[int, int], ResourceType]
) -> _Prepared:
    prepared = _Prepared()
    for group in groups:
        rows: list[tuple] = []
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
            rows += _rows(ep, r, res_type, group.event_type)
            if r.kind == "multiResource":
                prepared.prunes.append((res_type, r))
            prepared.known.append(r)
        if rows:
            prepared.groups.append((group.event_type, rows))
    return prepared


def _rows(ep: str, r: Reading, res_type: ResourceType, event_type: int | None) -> list[tuple]:
    """Return the latest.COLUMNS values after endpoint_id of each resource instance."""
    value_field = ResourceType.VALUE_FIELDS.get(r.data_type)
    if not value_field:
        err = f"Unsupported data type '{r.data_type}', skipping..."
        log.warning(
            "ingest.unsupported_data_type",
            err,
            device_id=ep,
            resource_path=r.path,
            data_type=r.data_type,
        )
        raise IngestError(err)
    if value_field != res_type.get_value_field():
        raise IngestError(
            f"Mismatch between ResourceType.data_type '{res_type.get_value_field()}' "
            f"and Resource value type '{value_field}'"
        )

    rows = []
    for ri, raw in sorted(r.values.items()):
        value = _convert(value_field, raw, r)
        rows.append(
            (
                res_type.pk,
                r.instance_id,
                ri,
                value if value_field == "int_value" else None,
                value if value_field == "float_value" else None,
                value if value_field == "str_value" else None,
                value if value_field == "binary_value" else None,
                r.timestamp,
            )
        )
    if log.is_enabled_for(logging.DEBUG):
        log.debug(
            "ingest.resource_stored",
            f"Stored {r.path} ({res_type.name}) for {ep}",
            device_id=ep,
            resource_path=r.path,
            instance_id=r.instance_id,
            resource_kind=r.kind,
            resource_instances=len(r.values) if r.kind != "singleResource" else None,
            resource_name=res_type.name,
            data_type=res_type.data_type,
            size_bytes=sum(len(row[6]) for row in rows) if value_field == "binary_value" else None,
            event_type=event_type,
            resource_ts=r.timestamp.isoformat(),
        )
    return rows


def _convert(value_field: str, raw: str | None, r: Reading) -> int | float | str | bytes:
    if raw is None:
        raise IngestError(f"Missing value for {r.path}.")
    if value_field == "str_value":
        return raw
    try:
        if value_field == "float_value":
            return float(raw)
        if value_field == "binary_value":
            return bytes.fromhex(raw)
        number = int(raw)
    except ValueError as exc:
        kind = "hex" if value_field == "binary_value" else r.data_type
        raise IngestError(f"Invalid {kind} value for {r.path}.") from exc
    if number not in _INT64:
        raise IngestError(f"Value for {r.path} exceeds 64 bits.")
    return number


_INSERT_RESOURCES = """
    INSERT INTO sensordata_resource ({columns}, event_id) VALUES {rows}
    ON CONFLICT DO NOTHING RETURNING event_id
"""


def _insert_resources(rows: list[tuple]) -> list[int | None]:
    """Insert (*latest.COLUMNS, event_id) rows; return the event ID of each row not a duplicate."""
    placeholder = "(" + ", ".join(["%s"] * (len(latest.COLUMNS) + 1)) + ")"
    sql = _INSERT_RESOURCES.format(
        columns=", ".join(latest.COLUMNS), rows=", ".join([placeholder] * len(rows))
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, [value for row in rows for value in row])
        return [event_id for (event_id,) in cursor.fetchall()]


def _reserve_event_ids(count: int) -> list[int]:
    if not count:
        return []
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT nextval(pg_get_serial_sequence('sensordata_event', 'id'))"
            " FROM generate_series(1, %s)",
            [count],
        )
        return [event_id for (event_id,) in cursor.fetchall()]


def _store(items: list[tuple[Endpoint, _Prepared, Source]]) -> None:
    """Store idempotently, without an Event for all-duplicate resources; then run the hooks."""
    groups = [(endpoint, *group) for endpoint, p, _ in items for group in p.groups]
    event_ids = iter(_reserve_event_ids(sum(et is not None for _, et, _ in groups)))
    events: list[Event] = []
    rows: list[tuple] = []
    for endpoint, event_type, group_rows in groups:
        event_id = None
        if event_type is not None:
            event_id = next(event_ids)
            events.append(Event(pk=event_id, endpoint=endpoint, event_type=event_type))
        rows += [(endpoint.pk, *row, event_id) for row in group_rows]
    if rows:
        # The foreign key to Event is deferred, so events can follow their resources.
        stored = set(_insert_resources(rows))
        Event.objects.bulk_create([event for event in events if event.pk in stored])
        latest.record_rows(row[:-1] for row in rows if row[-1] is None or row[-1] in stored)
    for endpoint, p, _ in items:
        for res_type, r in p.prunes:
            latest.prune_instances(endpoint, res_type, r.instance_id, set(r.values), r.timestamp)
    _mark_seen({e.pk: e for e, p, _ in items if p.groups or p.prunes})
    for endpoint, p, source in items:
        for hook in POST_INGEST_HOOKS:
            hook(endpoint, p.known, source)


# Locks the rows in ID order, so that concurrent batches cannot deadlock.
_MARK_SEEN = """
    UPDATE sensordata_endpoint AS endpoint SET last_seen_at = %(now)s
    FROM (
        SELECT id FROM sensordata_endpoint WHERE id = ANY(%(ids)s)
        ORDER BY id FOR NO KEY UPDATE
    ) AS locked
    WHERE endpoint.id = locked.id
        AND (endpoint.last_seen_at IS NULL OR endpoint.last_seen_at < %(now)s)
"""


def _mark_seen(endpoints: dict[int, Endpoint]) -> None:
    if not endpoints:
        return
    now = timezone.now()
    queue_mode_resolution = min(LAST_SEEN_RESOLUTION, queue_mode_awake() / 5)
    stale = [
        pk
        for pk, e in endpoints.items()
        if e.last_seen_at is None
        or e.last_seen_at
        < now - (queue_mode_resolution if e.uses_queue_mode else LAST_SEEN_RESOLUTION)
    ]
    if stale:
        with connection.cursor() as cursor:
            cursor.execute(_MARK_SEEN, {"now": now, "ids": stale})
    publish_data_changes(endpoints.values())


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
    # read_firmware_object reconciles Object 5 itself; a Read operation never drives an update
    if source in (Source.FIRMWARE_READ, Source.OPERATOR_READ):
        return
    object5: dict[int, Any] = {}
    object5_at = None
    fw_version = None
    for r in readings:
        if r.kind != "singleResource" or r.instance_id != 0:
            continue
        if r.object_id == 5:
            object5[r.resource_id] = r.values[-1]
            object5_at = r.timestamp if object5_at is None else max(object5_at, r.timestamp)
        elif r.object_id == 3 and r.resource_id == 3:
            fw_version = r.values[-1]
    if object5 and not (
        source in OBSERVED_SOURCES and is_leftover_report(endpoint, object5, object5_at)
    ):
        on_object5_report(endpoint, object5)
    if fw_version is not None:
        on_device_firmware_version(
            endpoint,
            fw_version,
            from_registration_read=source in (Source.REGISTRATION_READ, Source.REBOOT_READ),
            rebooted=source is Source.REBOOT_READ,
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
    expired: bool | None = None,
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
        type_key = (10240, EVENT_RESOURCE_IDS[event])
        res_type = _resource_types([type_key]).get(type_key)
        if res_type is None:
            raise ResourceType.DoesNotExist(f"No ResourceType {type_key[0]}/{type_key[1]}")
        time_ms = int(time.timestamp() * 1000)
        row = (endpoint.pk, res_type.pk, 0, -1, time_ms, None, None, None, time)
        if not _insert_resources([(*row, None)]):
            ep_log.debug(
                "device.registration_duplicate",
                f"Ignoring duplicate {event} of {endpoint.endpoint} at {time.isoformat()}",
            )
            return endpoint
        latest.record_rows([row])

        if (
            endpoint.last_registration_event_at is not None
            and time < endpoint.last_registration_event_at
        ):
            ep_log.warning(
                "device.registration_stale",
                f"Ignoring {event} of {endpoint.endpoint} older than its last event",
            )
            return endpoint

        was_registered = endpoint.registered
        previous_event_at = endpoint.last_registration_event_at
        endpoint.registered = event != "unregistered"
        endpoint.last_registration_event_at = time
        update_fields = ["registered", "last_registration_event_at"]
        if endpoint.registered:
            endpoint.last_registered_at = time
            endpoint.last_seen_at = max(filter(None, (endpoint.last_seen_at, time)))
            update_fields.extend(["last_registered_at", "last_seen_at"])
            for name, value in (
                ("lifetime", lifetime),
                ("binding_mode", binding_mode),
                ("transport_security", transport_security),
            ):
                if value is not None:
                    setattr(endpoint, name, value)
                    update_fields.append(name)
        else:
            if (
                endpoint.last_registered_at is None
                and was_registered
                and previous_event_at is not None
            ):
                endpoint.last_registered_at = previous_event_at
                update_fields.append("last_registered_at")
            endpoint.last_unregistered_at = time
            endpoint.last_unregistered_expired = expired
            update_fields.extend(["last_unregistered_at", "last_unregistered_expired"])
        endpoint.save(update_fields=update_fields)
        publish_endpoint_change("endpoints", endpoint)
        endpoint_id = endpoint.endpoint
        if event == "registered":
            ep_log.info("device.registered", f"Device {endpoint_id} registered")
            # Leshan drops the observations of the previous registration
            endpoint.observations.update(status=Observation.Status.PENDING, failure_reason="")
        elif event == "unregistered":
            ep_log.info(
                "device.unregistered",
                f"Device {endpoint_id} unregistered",
                expired=expired,
            )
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
