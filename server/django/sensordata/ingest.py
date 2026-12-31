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
from functools import partial
from time import monotonic
from typing import Any
from zlib import crc32

from django.db import connection, transaction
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
from .live_events import publish_data_changes, publish_endpoint_changes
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
from .tasks import (
    DEVICE_TIMEOUT,
    process_pending_operations,
    read_device_object,
    read_firmware_object,
)

log = get_logger(__name__)

# Skip the last_seen_at write while the stored value is this fresh
LAST_SEEN_RESOLUTION = timedelta(seconds=30)
RESOURCE_TYPE_TTL_SECONDS = 60.0
DEVICE_READ_MAX_AGE = timedelta(hours=24)
# Updates read up to this much later, so a fleet that registered at once does not read at once
DEVICE_READ_SPREAD = timedelta(hours=6)
# After a failed read, only a new registration repeats it earlier
DEVICE_READ_RETRY_INTERVAL = timedelta(hours=1)
# An attempt this recent can still wait for its answer (HTTP timeout plus a margin)
DEVICE_READ_RUNNING = timedelta(seconds=DEVICE_TIMEOUT + 10)
# A read_device_object task lost before its start blocks the next read for this time
DEVICE_READ_QUEUED_EXPIRY = timedelta(minutes=5)
# Stop enqueuing the tasks of a request after failed attempts took this long
ENQUEUE_FAILURE_SECONDS = 2.0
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

    # Before a new endpoint is created or a transport is recorded
    if any(
        (endpoint := endpoints.get(p.ep)) is None
        or p.transport_security not in (None, endpoint.transport_security)
        for _, p, _ in parsed
    ):
        endpoints |= lock_endpoints(endpoints)
    types = _resource_types(
        (r.object_id, r.resource_id) for _, _, groups in parsed for g in groups for r in g.readings
    )
    items: list[tuple[Endpoint, _Prepared, Source]] = []
    # By name, so that concurrent batches create new endpoints in the same order
    for index, payload, groups in sorted(parsed, key=lambda item: item[1].ep):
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
    endpoint, _ = Endpoint.objects.select_for_update(no_key=True).get_or_create(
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
    # First, so that all endpoint rows are locked in ID order
    _mark_seen(items)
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
    _record_notifications(items)
    for endpoint, p, source in sorted(items, key=lambda item: item[0].pk):
        for hook in POST_INGEST_HOOKS:
            hook(endpoint, p.known, source)
    _dispatch_awake(
        {e.pk: e for e, _, source in items if source in (Source.DEVICE, Source.OBSERVE)}
    )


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


def _mark_seen(items: list[tuple[Endpoint, _Prepared, Source]]) -> None:
    """Update last_seen_at if it is old or if the endpoint row is written later on."""
    endpoints = {e.pk: e for e, _, _ in items}
    if not endpoints:
        return
    written = {
        e.pk
        for e, p, _ in items
        if e.device_object_read_owed or any(r.path == "3/3" for r in p.known)
    }
    now = timezone.now()
    queue_mode_resolution = min(LAST_SEEN_RESOLUTION, queue_mode_awake() / 5)
    stale = [
        pk
        for pk, e in endpoints.items()
        if pk in written
        or e.last_seen_at is None
        or e.last_seen_at
        < now - (queue_mode_resolution if e.uses_queue_mode else LAST_SEEN_RESOLUTION)
    ]
    if stale:
        with connection.cursor() as cursor:
            cursor.execute(_MARK_SEEN, {"now": now, "ids": stale})
    publish_data_changes(endpoints.values())


# Locks the rows in the same order as _reset_observations.
_RECORD_NOTIFICATIONS = """
    UPDATE sensordata_observation AS observation SET last_notification_at = %s
    FROM (
        SELECT o.id FROM sensordata_observation AS o
        JOIN unnest(%s::bigint[], %s::text[]) AS seen (endpoint_id, path)
            ON o.endpoint_id = seen.endpoint_id AND o.path = seen.path
        ORDER BY o.endpoint_id, o.id FOR UPDATE OF o
    ) AS locked
    WHERE observation.id = locked.id
"""


def _record_notifications(items: list[tuple[Endpoint, _Prepared, Source]]) -> None:
    seen: set[tuple[int, str]] = set()
    for endpoint, p, source in items:
        if source in OBSERVED_SOURCES:
            for r in p.known:
                instance = f"/{r.object_id}/{r.instance_id}"
                seen |= {(endpoint.pk, instance), (endpoint.pk, f"{instance}/{r.resource_id}")}
    if seen:
        endpoint_ids, paths = map(list, zip(*seen, strict=True))
        with connection.cursor() as cursor:
            cursor.execute(_RECORD_NOTIFICATIONS, [timezone.now(), endpoint_ids, paths])


def _reset_observations(endpoint_ids: list[int]) -> None:
    rows = Observation.objects.filter(endpoint__in=endpoint_ids)
    locked = rows.select_for_update().order_by("endpoint_id", "pk").values("pk")
    Observation.objects.filter(pk__in=locked).update(
        status=Observation.Status.PENDING, failure_reason=""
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


def _dispatch_awake(endpoints: dict[int, Endpoint]) -> None:
    """Dispatch the work that waited for the Queue Mode devices that report data."""
    awake = {pk: e for pk, e in endpoints.items() if e.registered and e.uses_queue_mode}
    if not awake:
        return
    tasks: list[tuple[Any, str]] = []
    now = timezone.now()
    for _, endpoint in sorted(awake.items()):
        if endpoint.device_object_read_owed and _claim_owed_read(endpoint, now):
            tasks.append((read_device_object, endpoint.endpoint))
    pending = set(
        EndpointOperation.objects.filter(_PENDING_OP_Q, endpoint__in=awake).values_list(
            "endpoint_id", flat=True
        )
    ) | set(
        Observation.objects.filter(
            endpoint__in=awake, status=Observation.Status.PENDING
        ).values_list("endpoint_id", flat=True)
    )
    tasks += [(process_pending_operations, awake[pk].endpoint) for pk in sorted(pending)]
    if tasks:
        transaction.on_commit(partial(_enqueue, tasks))


def _claim_owed_read(endpoint: Endpoint, now: datetime) -> bool:
    """Mark the read as queued; False if it is no longer owed, already queued, or running."""
    return bool(
        Endpoint.objects.filter(
            Q(device_object_read_queued_at=None)
            | Q(device_object_read_queued_at__lte=now - DEVICE_READ_QUEUED_EXPIRY),
            Q(device_object_read_attempted_at=None)
            | Q(device_object_read_attempted_at__lte=now - DEVICE_READ_RUNNING),
            pk=endpoint.pk,
            device_object_read_owed=True,
        ).update(device_object_read_queued_at=now)
    )


def _enqueue(tasks: list[tuple[Any, str]]) -> None:
    """Enqueue after the commit; a later event of the device repeats what the broker refused."""
    failed_seconds = 0.0
    lost: list[tuple[Any, str]] = []
    skipped = 0
    for task, endpoint_id in tasks:
        if failed_seconds >= ENQUEUE_FAILURE_SECONDS:
            lost.append((task, endpoint_id))
            skipped += 1
            continue
        started = monotonic()
        try:
            task.delay(endpoint_id)
        except Exception as exc:
            failed_seconds += monotonic() - started
            lost.append((task, endpoint_id))
            log.error(
                "ingest.enqueue_failed",
                f"Enqueuing a task for {endpoint_id} failed: {exc}",
                device_id=endpoint_id,
                task_name=task.name,
            )
    if skipped:
        log.error(
            "ingest.enqueue_skipped",
            f"Skipped {skipped} tasks because the broker does not answer",
            count=skipped,
        )
    if reads := [endpoint_id for task, endpoint_id in lost if task is read_device_object]:
        with transaction.atomic():
            locked = lock_endpoints(reads)
            Endpoint.objects.filter(pk__in=[e.pk for e in locked.values()]).update(
                device_object_read_queued_at=None
            )


POST_INGEST_HOOKS: tuple[PostIngestHook, ...] = (_fota_hook,)


@dataclass(frozen=True)
class RegistrationPayload:
    """A validated registration event; transport_security None skips the downgrade check."""

    ep: str
    event: str
    time: datetime
    lifetime: int | None = None
    binding_mode: str | None = None
    transport_security: str | None = None
    expired: bool | None = None

    @property
    def type_key(self) -> tuple[int, int]:
        return (10240, EVENT_RESOURCE_IDS[self.event])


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
    payload = RegistrationPayload(
        ep, event, time, lifetime, binding_mode, transport_security, expired
    )
    endpoints, errors = _record_registrations([payload])
    if errors:
        raise errors[0]
    return endpoints[ep]


def record_registration_batch(payloads: Sequence[RegistrationPayload]) -> dict[int, IngestError]:
    """Store the events in order and return the errors of the rejected ones by index.

    A rejected event writes nothing. An unexpected error leaves no partial state.
    """
    return _record_registrations(payloads)[1]


def lock_endpoints(names: Iterable[str]) -> dict[str, Endpoint]:
    """Lock the known endpoints in ID order, so that concurrent batches cannot deadlock."""
    # A foreign key check of concurrent telemetry must not wait, hence no_key.
    rows = Endpoint.objects.select_for_update(no_key=True).filter(endpoint__in=set(names))
    return {e.endpoint: e for e in rows.order_by("pk")}


def _lock_or_create_endpoints(names: set[str]) -> dict[str, Endpoint]:
    endpoints = lock_endpoints(names)
    if missing := sorted(names - endpoints.keys()):
        site = Site.default()
        Endpoint.objects.bulk_create(
            [Endpoint(endpoint=name, site=site) for name in missing], ignore_conflicts=True
        )
        endpoints |= lock_endpoints(missing)
    return endpoints


def _record_registrations(
    payloads: Sequence[RegistrationPayload],
) -> tuple[dict[str, Endpoint], dict[int, IngestError]]:
    errors: dict[int, IngestError] = {}
    logs: list[Callable[[], None]] = []
    rows: list[tuple] = []
    applied: dict[int, tuple[Endpoint, set[str]]] = {}
    with transaction.atomic():
        types = _resource_types(p.type_key for p in payloads)
        for p in payloads:
            if p.type_key not in types:
                raise ResourceType.DoesNotExist(f"No ResourceType {p.type_key[0]}/{p.type_key[1]}")
        endpoints = _lock_or_create_endpoints({p.ep for p in payloads})
        stored = _stored_registrations(payloads, endpoints, types)
        for index, p in enumerate(payloads):
            endpoint = endpoints[p.ep]
            try:
                check_transport(endpoint, p.transport_security)
            except TransportDowngradeError as exc:
                errors[index] = exc
                continue
            ep_log = log.bind(device_id=p.ep, registration_event=p.event)
            type_pk = types[p.type_key].pk
            key = (endpoint.pk, type_pk, p.time)
            if key in stored:
                logs.append(
                    partial(
                        ep_log.debug,
                        "device.registration_duplicate",
                        f"Ignoring duplicate {p.event} of {p.ep} at {p.time.isoformat()}",
                    )
                )
                continue
            stored.add(key)
            time_ms = int(p.time.timestamp() * 1000)
            rows.append((endpoint.pk, type_pk, 0, -1, time_ms, None, None, None, p.time))
            last_event_at = endpoint.last_registration_event_at
            if last_event_at is not None and p.time < last_event_at:
                logs.append(
                    partial(
                        ep_log.warning,
                        "device.registration_stale",
                        f"Ignoring {p.event} of {p.ep} older than its last event",
                    )
                )
                continue
            _apply_registration(endpoint, p)
            applied.setdefault(endpoint.pk, (endpoint, set()))[1].add(p.event)
            if p.event == "registered":
                logs.append(partial(ep_log.info, "device.registered", f"Device {p.ep} registered"))
            elif p.event == "unregistered":
                logs.append(
                    partial(
                        ep_log.info,
                        "device.unregistered",
                        f"Device {p.ep} unregistered",
                        expired=p.expired,
                    )
                )
        if rows:
            _insert_resources([(*row, None) for row in rows])
            latest.record_rows(rows)
        if applied:
            _finish_registrations(list(applied.values()))
        for write_log in logs:
            write_log()
    return endpoints, errors


def _stored_registrations(
    payloads: Sequence[RegistrationPayload],
    endpoints: dict[str, Endpoint],
    types: dict[tuple[int, int], ResourceType],
) -> set[tuple[int, int, datetime]]:
    """Return the keys of the events stored before; one newer than the last event is new."""
    keys = {
        (endpoint.pk, types[p.type_key].pk, p.time)
        for p in payloads
        if (last_event_at := (endpoint := endpoints[p.ep]).last_registration_event_at) is None
        or p.time <= last_event_at
    }
    if not keys:
        return set()
    endpoint_ids, type_ids, times = map(set, zip(*keys, strict=True))
    return keys & set(
        Resource.objects.filter(
            endpoint__in=endpoint_ids,
            resource_type__in=type_ids,
            instance_id=0,
            resource_instance_id=-1,
            timestamp_created__in=times,
            timestamp_created__range=(min(times), max(times)),
        ).values_list("endpoint_id", "resource_type_id", "timestamp_created")
    )


def _apply_registration(endpoint: Endpoint, p: RegistrationPayload) -> None:
    was_registered = endpoint.registered
    previous_event_at = endpoint.last_registration_event_at
    endpoint.registered = p.event != "unregistered"
    endpoint.last_registration_event_at = p.time
    if endpoint.registered:
        endpoint.last_registered_at = p.time
        endpoint.last_seen_at = max(filter(None, (endpoint.last_seen_at, p.time)))
        for name in ("lifetime", "binding_mode", "transport_security"):
            if (value := getattr(p, name)) is not None:
                setattr(endpoint, name, value)
    else:
        if endpoint.last_registered_at is None and was_registered and previous_event_at is not None:
            endpoint.last_registered_at = previous_event_at
        endpoint.last_unregistered_at = p.time
        endpoint.last_unregistered_expired = p.expired


_REGISTRATION_COLUMNS = {
    "id": "bigint",
    "registered": "boolean",
    "last_registration_event_at": "timestamptz",
    "last_registered_at": "timestamptz",
    "last_seen_at": "timestamptz",
    "lifetime": "integer",
    "binding_mode": "text",
    "transport_security": "text",
    "last_unregistered_at": "timestamptz",
    "last_unregistered_expired": "boolean",
    "device_object_read_queued_at": "timestamptz",
}
_UPDATE_REGISTRATIONS = """
    UPDATE sensordata_endpoint AS endpoint SET {updates}
    FROM unnest({arrays}) AS new ({columns})
    WHERE endpoint.id = new.id
""".format(
    updates=", ".join(f"{col} = new.{col}" for col in _REGISTRATION_COLUMNS if col != "id"),
    arrays=", ".join(f"%s::{sql_type}[]" for sql_type in _REGISTRATION_COLUMNS.values()),
    columns=", ".join(_REGISTRATION_COLUMNS),
)


def _finish_registrations(applied: list[tuple[Endpoint, set[str]]]) -> None:
    """Save the endpoints, publish the change, and schedule each task once per endpoint."""
    # Leshan drops the observations of the previous registration
    if reset := [e.pk for e, events in applied if events & {"registered", "unregistered"}]:
        _reset_observations(reset)
    registered = [e.pk for e, _ in applied if e.registered]
    updates: dict[int, FirmwareUpdate] = {}
    pending: dict[int, set[str]] = {}
    observed: set[int] = set()
    if registered:
        for update in FirmwareUpdate.objects.select_related("execute_operation").filter(
            endpoint__in=registered, status__in=FirmwareUpdate.ACTIVE_STATUSES
        ):
            updates.setdefault(update.endpoint_id, update)
        for pk, op_status in EndpointOperation.objects.filter(
            _PENDING_OP_Q, endpoint__in=registered
        ).values_list("endpoint_id", "status"):
            pending.setdefault(pk, set()).add(op_status)
        observed = set(
            Observation.objects.filter(endpoint__in=registered)
            .order_by()
            .values_list("endpoint_id", flat=True)
            .distinct()
        )

    now = timezone.now()
    tasks: list[tuple[Any, str]] = []
    for endpoint, events in applied:
        if not endpoint.registered:
            continue
        update = updates.get(endpoint.pk)
        pending_statuses = pending.get(endpoint.pk, set())
        if _device_read_due(endpoint, "registered" in events, update, now):
            endpoint.device_object_read_queued_at = now
            tasks.append((read_device_object, endpoint.endpoint))
        if (
            update is not None
            and update.status != FirmwareUpdate.Status.PENDING
            and EndpointOperation.Status.AMBIGUOUS not in pending_statuses
        ):
            tasks.append((read_firmware_object, endpoint.endpoint))
        if pending_statuses or update is not None or endpoint.pk in observed:
            tasks.append((process_pending_operations, endpoint.endpoint))

    endpoints = [endpoint for endpoint, _ in applied]
    with connection.cursor() as cursor:
        cursor.execute(
            _UPDATE_REGISTRATIONS,
            [[getattr(e, col) for e in endpoints] for col in _REGISTRATION_COLUMNS],
        )
    publish_endpoint_changes("endpoints", endpoints)
    if tasks:
        transaction.on_commit(partial(_enqueue, tasks))


def _device_read_due(
    endpoint: Endpoint, new_registration: bool, update: FirmwareUpdate | None, now: datetime
) -> bool:
    """Return True if /3 must be read after a registration event."""
    if update is not None and (
        needs_version_check(update) or (new_registration and _execute_in_flight(update))
    ):
        return True
    queued_at = endpoint.device_object_read_queued_at
    if queued_at is not None and now - queued_at < DEVICE_READ_QUEUED_EXPIRY:
        return False
    read_at, attempted_at = endpoint.device_object_read_at, endpoint.device_object_read_attempted_at
    if endpoint.device_object_read_owed:
        return new_registration or attempted_at is None or now - attempted_at >= DEVICE_READ_RUNNING
    max_age = DEVICE_READ_MAX_AGE
    if not new_registration:
        max_age += DEVICE_READ_SPREAD * (crc32(endpoint.endpoint.encode()) / 2**32)
    if read_at is not None and now - read_at <= max_age:
        return False
    return (
        new_registration or attempted_at is None or now - attempted_at >= DEVICE_READ_RETRY_INTERVAL
    )


def _execute_in_flight(update: FirmwareUpdate) -> bool:
    """Return True if the device may have rebooted before it answered the execute."""
    return (
        update.status == FirmwareUpdate.Status.DOWNLOADED
        and update.execute_operation is not None
        and update.execute_operation.status == EndpointOperation.Status.SENDING
    )
