#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Service layer shared by the public API and the UI views.

Every function takes a Principal and checks its capabilities, so permission
logic exists once. Callers address endpoints by name and resources by LwM2M
path, never by row ID.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    DateTimeField,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Collate, Greatest
from django.db.models.lookups import GreaterThanOrEqual, LessThan
from django.utils import timezone
from django.utils.translation import gettext as _

from core import audit
from core.logging import actor_from_user, log_context

from .actors import Actor
from .errors import ImageInUse, InvalidRequest, NotFound, PermissionDenied, ServiceError
from .fota import cancel_firmware_update, start_firmware_update
from .models import (
    Endpoint,
    EndpointOperation,
    Event,
    Firmware,
    FirmwareUpdate,
    LatestResource,
    Observation,
    Resource,
    ResourceType,
    SiteMembership,
)
from .pagination import Listing, Ordering, SortKey
from .versions import version_key

__all__ = ["ImageInUse", "InvalidRequest", "NotFound", "PermissionDenied", "ServiceError"]

# Leshan removes an expired registration shortly after its lifetime.
REGISTRATION_GRACE = timedelta(seconds=60)
BIGINT_MAX = (1 << 63) - 1


def queue_mode_awake() -> timedelta:
    """Return the configured Queue Mode awake window."""
    return timedelta(seconds=settings.QUEUE_MODE_AWAKE_SECONDS)


def _valid_pk(value: int | str) -> int | None:
    try:
        parsed = int(value)
    except TypeError, ValueError:
        return None
    return parsed if 0 < parsed <= BIGINT_MAX else None


class Capability(StrEnum):
    READ = "read"
    OPERATE = "operate"
    ADMIN = "admin"
    MANAGE_FIRMWARE = "manage_firmware"


class Reachability(StrEnum):
    ONLINE = "online"
    SLEEPING = "sleeping"
    OFFLINE = "offline"


_MEMBERSHIP_CAPABILITY = {
    Capability.READ: Q(role__in=SiteMembership.roles_at_least(SiteMembership.Role.VIEWER)),
    Capability.OPERATE: Q(role__in=SiteMembership.roles_at_least(SiteMembership.Role.OPERATOR)),
    Capability.ADMIN: Q(role=SiteMembership.Role.ADMIN),
}


@dataclass(frozen=True)
class Principal:
    """A user or a site API token, with the capabilities it holds per site."""

    actor: str
    user: Any = None
    site_id: int | None = None
    capabilities: frozenset[Capability] = frozenset()
    api_token_id: int | None = None

    @classmethod
    def for_user(cls, user) -> Principal:
        return cls(actor=actor_from_user(user), user=user)

    @classmethod
    def for_site_token(
        cls,
        *,
        site_id: int,
        capabilities: frozenset[Capability],
        actor: str,
        api_token_id: int,
    ) -> Principal:
        return cls(
            actor=actor, site_id=site_id, capabilities=capabilities, api_token_id=api_token_id
        )

    def actor_for(self, endpoint: Endpoint) -> Actor:
        """Return who acts on the endpoint, with the role held in its site now."""
        if self.user is not None:
            return Actor.for_user(self.user, endpoint.site_id)
        return Actor(api_token_id=self.api_token_id, label=self.actor)

    def endpoints(self, capability: Capability) -> QuerySet[Endpoint]:
        """Return the endpoints on which the principal holds the capability."""
        if self.user is not None:
            if self.user.is_superuser:
                return Endpoint.objects.all()
            memberships = SiteMembership.objects.filter(
                _MEMBERSHIP_CAPABILITY[capability], user=self.user, site__is_active=True
            )
            return Endpoint.objects.filter(site_id__in=memberships.values("site_id"))
        if capability not in self.capabilities:
            return Endpoint.objects.none()
        return Endpoint.objects.filter(site_id=self.site_id, site__is_active=True)


@dataclass(frozen=True)
class LwM2MPath:
    object_id: int
    instance_id: int | None = None
    resource_id: int | None = None
    resource_instance_id: int | None = None

    _LIMITS = (65535, 65534, 65535, 65534)

    @classmethod
    def parse(cls, raw: str, *, levels: tuple[int, ...] = (1, 2, 3, 4)) -> LwM2MPath:
        parts = str(raw).strip().strip("/").split("/")
        if len(parts) not in levels:
            expected = " or ".join(str(n) for n in levels)
            raise InvalidRequest({"path": f"Expected an LwM2M path with {expected} levels."})
        ids = []
        for part, limit in zip(parts, cls._LIMITS, strict=False):
            if not (part.isascii() and part.isdigit()) or int(part) > limit:
                raise InvalidRequest({"path": f"Invalid LwM2M path {raw!r}."})
            ids.append(int(part))
        return cls(*ids)

    def __str__(self) -> str:
        ids = (self.object_id, self.instance_id, self.resource_id, self.resource_instance_id)
        return "/" + "/".join(str(i) for i in ids if i is not None)

    def resource_filter(self, prefix: str = "") -> Q:
        query = Q(**{f"{prefix}resource_type__object_id": self.object_id})
        if self.instance_id is not None:
            query &= Q(**{f"{prefix}instance_id": self.instance_id})
        if self.resource_id is not None:
            query &= Q(**{f"{prefix}resource_type__resource_id": self.resource_id})
        if self.resource_instance_id is not None:
            query &= Q(**{f"{prefix}resource_instance_id": self.resource_instance_id})
        return query


def resource_path(resource: Resource) -> str:
    rt = resource.resource_type
    ri = resource.resource_instance_id if resource.resource_instance_id >= 0 else None
    return str(LwM2MPath(rt.object_id, resource.instance_id, rt.resource_id, ri))


def operation_path(operation: EndpointOperation) -> str:
    return f"/{operation.target_path}"


def external_value(data_type: str, value: Any) -> Any:
    """Return a stored value as a JSON value: OPAQUE as hex, BOOLEAN as bool."""
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if data_type == ResourceType.BOOLEAN:
        return bool(value)
    return value


# --- Endpoints ---


def list_endpoints(principal: Principal) -> QuerySet[Endpoint]:
    return principal.endpoints(Capability.READ).select_related("site").order_by("endpoint")


def get_endpoint(
    principal: Principal, name: str, capability: Capability = Capability.READ
) -> Endpoint:
    """Return a readable endpoint; NotFound hides endpoints the principal cannot read."""
    endpoint = list_endpoints(principal).filter(endpoint=name).first()
    if endpoint is None:
        raise NotFound(f"Endpoint {name} not found.")
    if capability != Capability.READ and not (
        principal.endpoints(capability).filter(pk=endpoint.pk).exists()
    ):
        raise PermissionDenied(f"Missing capability {capability} for endpoint {name}.")
    return endpoint


def lifetime_expires(endpoint: Endpoint) -> datetime | None:
    """Deadline of the current registration; the endpoint goes offline after REGISTRATION_GRACE."""
    if not endpoint.lifetime or endpoint.last_registration_event_at is None:
        return None
    return endpoint.last_registration_event_at + timedelta(seconds=endpoint.lifetime)


def reachability(endpoint: Endpoint, *, now: datetime | None = None) -> Reachability:
    """Derive online/sleeping/offline from registration, lifetime, and queue mode.

    Without lifetime and binding mode (older Leshan) only online/offline is known.
    """
    if not endpoint.registered:
        return Reachability.OFFLINE
    now = now or timezone.now()
    registered_at = endpoint.last_registration_event_at
    expires = lifetime_expires(endpoint)
    if expires is not None and now > expires + REGISTRATION_GRACE:
        return Reachability.OFFLINE
    if endpoint.uses_queue_mode:
        seen = [t for t in (endpoint.last_seen_at, registered_at) if t is not None]
        if seen and now - max(seen) <= queue_mode_awake():
            return Reachability.ONLINE
        return Reachability.SLEEPING
    return Reachability.ONLINE


# --- Fleet endpoint queries ---

NOT_REPORTED = "__none"
NEVER_REGISTERED = "never"
ANOMALIES = "anomalies"
# Display order of the fleet states; the status sort follows it.
FLEET_STATES = (*(r.value for r in Reachability), NEVER_REGISTERED)
STATE_FILTERS = (*FLEET_STATES, ANOMALIES)
ENDPOINT_SORTS = ("status", "name", "site", "fw", "last_seen")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _fleet_state_expression(now: datetime) -> Case:
    """reachability() in SQL, with "never" for endpoints never seen."""
    lifetime = ExpressionWrapper(
        F("lifetime") * Value(timedelta(seconds=1)), output_field=DurationField()
    )
    expires_at = ExpressionWrapper(
        F("last_registration_event_at") + lifetime + Value(REGISTRATION_GRACE),
        output_field=DateTimeField(),
    )
    last_contact = Greatest("last_seen_at", "last_registration_event_at")
    awake_since = Value(now - queue_mode_awake(), output_field=DateTimeField())
    queue_mode = Q(binding_mode__contains="Q")
    return Case(
        When(
            last_registration_event_at__isnull=True,
            last_seen_at__isnull=True,
            then=Value(NEVER_REGISTERED),
        ),
        When(registered=False, then=Value(Reachability.OFFLINE.value)),
        When(
            Q(lifetime__gt=0) & LessThan(expires_at, Value(now, output_field=DateTimeField())),
            then=Value(Reachability.OFFLINE.value),
        ),
        When(
            queue_mode & Q(GreaterThanOrEqual(last_contact, awake_since)),
            then=Value(Reachability.ONLINE.value),
        ),
        When(queue_mode, then=Value(Reachability.SLEEPING.value)),
        default=Value(Reachability.ONLINE.value),
    )


def _state_rank(state_field: str) -> Case:
    return Case(
        *(When(**{state_field: state}, then=Value(i)) for i, state in enumerate(FLEET_STATES)),
        output_field=IntegerField(),
    )


def newest_update(field: str) -> Subquery:
    """A field of the newest FirmwareUpdate of each endpoint, for annotations."""
    newest = FirmwareUpdate.objects.filter(endpoint=OuterRef("pk")).order_by(
        "-timestamp_created", "-id"
    )
    return Subquery(newest.values(field)[:1])


def _state_filter(state: str) -> Q:
    """The ?state= condition on fleet_endpoints(); shared by filters and counts."""
    if state == ANOMALIES:
        return Q(newest_update_status=FirmwareUpdate.Status.FAILED)
    return Q(fleet_state=state)


@dataclass(frozen=True)
class EndpointQuery:
    """The shared query contract of endpoint lists (HTML views, CSV, /api/v1/)."""

    q: str = ""
    state: str = ""
    fw: str = ""
    sort: str = "name"

    @classmethod
    def from_params(cls, params: Mapping[str, Any]) -> EndpointQuery:
        errors = {}
        state = (params.get("state") or "").strip()
        if state and state not in STATE_FILTERS:
            errors["state"] = f"Expected one of {', '.join(STATE_FILTERS)}."
        sort = (params.get("sort") or "").strip() or "name"
        if sort.removeprefix("-") not in ENDPOINT_SORTS:
            errors["sort"] = f"Expected one of {', '.join(ENDPOINT_SORTS)}, optionally with '-'."
        if errors:
            raise InvalidRequest(errors)
        return cls(
            q=(params.get("q") or "").strip(),
            state=state,
            fw=(params.get("fw") or "").strip(),
            sort=sort,
        )

    def filter(self, endpoints: QuerySet[Endpoint]) -> QuerySet[Endpoint]:
        if self.q:
            endpoints = endpoints.filter(endpoint__icontains=self.q)
        if self.fw:
            endpoints = endpoints.filter(
                firmware_version="" if self.fw == NOT_REPORTED else self.fw
            )
        if self.state:
            endpoints = endpoints.filter(_state_filter(self.state))
        return endpoints

    def ordering(self) -> Ordering:
        field = self.sort.removeprefix("-")
        primary = {
            "status": "state_rank",
            "name": None,
            "site": "site_sort",
            "fw": "fw_sort",
            "last_seen": "last_seen_sort",
        }[field]
        descending = self.sort.startswith("-")
        keys = (SortKey("endpoint", descending=descending and primary is None), SortKey("pk"))
        if primary is not None:
            keys = (SortKey(primary, descending=descending), *keys)
        return Ordering(f"endpoints:{self.sort}", keys)


def fleet_endpoints(
    principal: Principal,
    *,
    scope: QuerySet[Endpoint] | None = None,
    now: datetime | None = None,
) -> QuerySet[Endpoint]:
    """Return the readable endpoints, annotated with fleet_state and newest_update_status.

    scope narrows the result further, for example to the site context of the fleet UI;
    it never widens what the principal may read.
    """
    endpoints = list_endpoints(principal)
    if scope is not None:
        endpoints = endpoints.filter(pk__in=scope.values("pk"))
    return endpoints.annotate(
        fleet_state=_fleet_state_expression(now or timezone.now()),
        newest_update_status=newest_update("status"),
    )


def get_fleet_endpoint(
    principal: Principal,
    name: str,
    *,
    scope: QuerySet[Endpoint] | None = None,
    now: datetime | None = None,
) -> Endpoint:
    """Return one endpoint of fleet_endpoints(); NotFound if it is unreadable or out of scope."""
    endpoint = fleet_endpoints(principal, scope=scope, now=now).filter(endpoint=name).first()
    if endpoint is None:
        raise NotFound(f"Endpoint {name} not found.")
    return endpoint


def reachability_transitions(
    *, now: datetime | None = None, window: timedelta = timedelta(seconds=30)
) -> dict[int | None, list[int]]:
    """Return endpoint IDs whose derived reachability changed within the last window.

    Reachability is computed on read, so a periodic sweep compares the state at now
    with the state one window earlier. Endpoints that never registered do not change.
    """
    now = now or timezone.now()
    before = now - window
    changed = (
        Endpoint.objects.annotate(
            state_now=_fleet_state_expression(now),
            state_before=_fleet_state_expression(before),
        )
        .exclude(state_now=F("state_before"))
        .order_by("site_id", "pk")
    )
    by_site: dict[int | None, list[int]] = {}
    for endpoint_id, site_id in changed.values_list("pk", "site_id"):
        by_site.setdefault(site_id, []).append(endpoint_id)
    return by_site


def count_endpoints(
    principal: Principal,
    *,
    scope: QuerySet[Endpoint] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Count the endpoints in total, per fleet state, and with anomalies, in one query.

    The counts use the same conditions as the state filter of query_endpoints(), so a
    count always equals the result size of its filter.
    """
    endpoints = fleet_endpoints(principal, scope=scope, now=now).order_by()
    return endpoints.aggregate(
        total=Count("pk"),
        **{state: Count("pk", filter=_state_filter(state)) for state in STATE_FILTERS},
    )


def site_fleet_counts(*, now: datetime) -> dict[int, dict[str, int]]:
    """Count all endpoints per site like count_endpoints(), for the fleet snapshots."""
    endpoints = Endpoint.objects.annotate(
        fleet_state=_fleet_state_expression(now),
        newest_update_status=newest_update("status"),
    ).order_by()
    rows = endpoints.values("site_id").annotate(
        total=Count("pk"),
        **{state: Count("pk", filter=_state_filter(state)) for state in STATE_FILTERS},
    )
    return {row.pop("site_id"): row for row in rows}


def site_firmware_counts() -> dict[int, dict[str, int]]:
    """Endpoints per site and reported firmware version ("" when not reported)."""
    counts: dict[int, dict[str, int]] = {}
    rows = Endpoint.objects.order_by().values("site_id", "firmware_version").annotate(n=Count("pk"))
    for row in rows:
        counts.setdefault(row["site_id"], {})[row["firmware_version"]] = row["n"]
    return counts


def query_endpoints(
    principal: Principal,
    query: EndpointQuery,
    *,
    scope: QuerySet[Endpoint] | None = None,
    now: datetime | None = None,
) -> Listing:
    """Return the endpoints matching the query, annotated with fleet_state."""
    endpoints = fleet_endpoints(principal, scope=scope, now=now)
    endpoints = query.filter(endpoints).annotate(
        state_rank=_state_rank("fleet_state"),
        site_sort=Coalesce("site__name", Value("")),
        fw_sort=Collate("firmware_version_key", "C"),
        last_seen_sort=Coalesce("last_seen_at", Value(_EPOCH, output_field=DateTimeField())),
    )
    return Listing(endpoints, query.ordering())


# --- Resource values and events ---


def _time_window(queryset: QuerySet, field: str, start: datetime | None, end: datetime | None):
    if start is not None and end is not None and start >= end:
        raise InvalidRequest({"from": "Must be before 'to'."})
    if start is not None:
        queryset = queryset.filter(**{f"{field}__gte": start})
    if end is not None:
        queryset = queryset.filter(**{f"{field}__lt": end})
    return queryset


def _path_filter(path: str | Iterable[str] | None) -> Q | None:
    if not path:
        return None
    items = [path] if isinstance(path, str) else list(path)
    if not items:
        return None
    query = Q()
    for raw in items:
        query |= LwM2MPath.parse(raw).resource_filter()
    return query


def latest_values(
    principal: Principal, name: str, *, path: str | Iterable[str] | None = None
) -> QuerySet[LatestResource]:
    """Return the newest value of each resource (instance) of an endpoint, by path."""
    endpoint = get_endpoint(principal, name)
    rows = LatestResource.objects.filter(endpoint=endpoint)
    path_query = _path_filter(path)
    if path_query is not None:
        rows = rows.filter(path_query)
    return rows.select_related("resource_type").order_by(
        "resource_type__object_id",
        "instance_id",
        "resource_type__resource_id",
        "resource_instance_id",
    )


HISTORY_ORDER = Ordering(
    "history",
    (
        SortKey("timestamp_created", descending=True),
        SortKey("resource_type_id"),
        SortKey("instance_id"),
        SortKey("resource_instance_id"),
    ),
)
EVENTS_ORDER = Ordering(
    "events", (SortKey("time", descending=True), SortKey("id", descending=True))
)
OPERATIONS_ORDER = Ordering("operations", (SortKey("id", descending=True),))


def resource_history(
    principal: Principal,
    name: str,
    *,
    path: str | Iterable[str] | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
) -> QuerySet[Resource]:
    """Return stored values of an endpoint, optionally below LwM2M paths, newest first."""
    endpoint = get_endpoint(principal, name)
    rows = Resource.objects.filter(endpoint=endpoint)
    path_query = _path_filter(path)
    if path_query is not None:
        rows = rows.filter(path_query)
    rows = _time_window(rows, "timestamp_created", start, end)
    return rows.select_related("resource_type").order_by("-timestamp_created")


def list_events(
    principal: Principal,
    name: str,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> QuerySet[Event]:
    """Return events of an endpoint with their resource values, newest first."""
    endpoint = get_endpoint(principal, name)
    events = _time_window(Event.objects.filter(endpoint=endpoint), "time", start, end)
    resources = (
        Resource.objects.filter(endpoint=endpoint)
        .select_related("resource_type")
        .order_by("resource_type__object_id", "instance_id", "resource_type__resource_id")
    )
    return events.prefetch_related(Prefetch("resources", queryset=resources)).order_by(
        "-time", "-id"
    )


# --- Operations ---


# Range of the int_value column (BigIntegerField).
INT64_MIN, INT64_MAX = -(2**63), 2**63 - 1


def parse_operation_value(resource_type: ResourceType, raw_value: Any) -> dict[str, Any]:
    """Validate a write value against the resource type; return the model value field."""
    value_field = resource_type.get_value_field()
    if value_field is None:
        if raw_value is not None:
            raise InvalidRequest({"value": "Execute resource types do not accept a value."})
        return {}
    if raw_value is None:
        raise InvalidRequest({"value": "This field is required for write resource types."})
    if resource_type.data_type == ResourceType.BOOLEAN:
        if isinstance(raw_value, bool):
            return {value_field: int(raw_value)}
        if isinstance(raw_value, int) and raw_value in (0, 1):
            return {value_field: raw_value}
        if isinstance(raw_value, str) and raw_value.strip().lower() in ("true", "false", "1", "0"):
            return {value_field: int(raw_value.strip().lower() in ("true", "1"))}
        raise InvalidRequest({"value": "Invalid boolean value."})
    if resource_type.data_type == ResourceType.OPAQUE:
        if not isinstance(raw_value, str):
            raise InvalidRequest({"value": "OPAQUE value must be a hex string."})
        try:
            return {value_field: bytes.fromhex(raw_value)}
        except ValueError as exc:
            raise InvalidRequest({"value": "OPAQUE value must be valid hex."}) from exc
    if value_field == "int_value":
        if isinstance(raw_value, bool):
            raise InvalidRequest({"value": f"Invalid integer value for {resource_type.data_type}."})
        try:
            value = int(raw_value)
        except (TypeError, ValueError) as exc:
            raise InvalidRequest(
                {"value": f"Invalid integer value for {resource_type.data_type}."}
            ) from exc
        minimum = 0 if resource_type.data_type == ResourceType.UNSIGNED_INTEGER else INT64_MIN
        if not minimum <= value <= INT64_MAX:
            raise InvalidRequest(
                {"value": f"Integer value out of range for {resource_type.data_type}."}
            )
        return {value_field: value}
    if value_field == "float_value":
        if isinstance(raw_value, bool):
            raise InvalidRequest({"value": "Invalid float value."})
        try:
            value = float(raw_value)
        except (TypeError, ValueError) as exc:
            raise InvalidRequest({"value": "Invalid float value."}) from exc
        if not math.isfinite(value):
            raise InvalidRequest({"value": "Invalid float value."})
        return {value_field: value}
    return {value_field: str(raw_value)}


def _queue_operation(
    principal: Principal, name: str, operation_type: str, path: str, value: Any
) -> EndpointOperation:
    endpoint = get_endpoint(principal, name, Capability.OPERATE)
    target = LwM2MPath.parse(path, levels=(3,))
    resource_type = ResourceType.objects.filter(
        object_id=target.object_id, resource_id=target.resource_id
    ).first()
    if resource_type is None:
        raise InvalidRequest({"path": f"Unknown resource {target}."})
    if operation_type == "write" and not resource_type.writable:
        if resource_type.executable:
            raise InvalidRequest({"path": f"Resource {target} is executable, not writable."})
        raise InvalidRequest({"path": f"Resource {target} is not writable."})
    if operation_type == "execute" and not resource_type.executable:
        raise InvalidRequest({"path": f"Resource {target} is not executable."})
    return _create_operation(
        principal,
        endpoint,
        resource_type=resource_type,
        instance_id=target.instance_id,
        operation_type=operation_type,
        **parse_operation_value(resource_type, value),
    )


def _create_operation(principal: Principal, endpoint: Endpoint, **fields: Any) -> EndpointOperation:
    from .tasks import process_pending_operations

    with transaction.atomic():
        operation = EndpointOperation.objects.create(
            endpoint=endpoint, **fields, **principal.actor_for(endpoint).operation_fields()
        )
        if endpoint.registered:
            endpoint_name = endpoint.endpoint
            transaction.on_commit(lambda: process_pending_operations.delay(endpoint_name))
    audit.command_queued(operation, actor=principal.actor)
    return operation


def queue_write(principal: Principal, name: str, path: str, value: Any) -> EndpointOperation:
    """Queue a write; it is sent at once to a registered endpoint, else on registration."""
    return _queue_operation(principal, name, "write", path, value)


def queue_execute(principal: Principal, name: str, path: str) -> EndpointOperation:
    return _queue_operation(principal, name, "execute", path, None)


def _parse_readable(path: str) -> tuple[LwM2MPath, ResourceType | None]:
    """Return the target and, for a resource path, its type; else it is an object instance."""
    try:
        target = LwM2MPath.parse(path, levels=(2, 3))
    except InvalidRequest as exc:
        raise InvalidRequest(
            {"path": _("Enter an object instance or a resource, such as /3303/0 or /3303/0/5700.")}
        ) from exc
    types = ResourceType.objects.filter(object_id=target.object_id)
    if target.resource_id is None:
        if not types.exists():
            raise InvalidRequest({"path": _("Unknown object.")})
        return target, None
    resource_type = types.filter(resource_id=target.resource_id).first()
    if resource_type is None:
        raise InvalidRequest({"path": _("Unknown resource.")})
    if not resource_type.readable:
        raise InvalidRequest({"path": _("This resource cannot be read.")})
    return target, resource_type


def queue_read(principal: Principal, name: str, path: str) -> EndpointOperation:
    """Queue a Read of an object instance or a resource; the answer is stored as reported values.

    It waits for earlier writes and executes of the endpoint, so it can verify a write.
    """
    endpoint = get_endpoint(principal, name, Capability.OPERATE)
    target, resource_type = _parse_readable(path)
    if resource_type is None and not (
        ResourceType.objects.filter(object_id=target.object_id, operations__contains="R").exists()
    ):
        raise InvalidRequest({"path": _("This object has no readable resources.")})
    return _create_operation(
        principal,
        endpoint,
        resource_type=resource_type,
        object_id=target.object_id if resource_type is None else None,
        instance_id=target.instance_id,
        operation_type=EndpointOperation.READ,
    )


def list_operations(
    principal: Principal, name: str, *, status: str | None = None
) -> QuerySet[EndpointOperation]:
    endpoint = get_endpoint(principal, name)
    operations = EndpointOperation.objects.filter(endpoint=endpoint)
    if status:
        if status.upper() not in EndpointOperation.Status.values:
            raise InvalidRequest({"status": f"Unknown status {status!r}."})
        operations = operations.filter(status=status.upper())
    return operations.select_related("endpoint", "resource_type").order_by("-id")


def get_operation(principal: Principal, name: str, operation_id: int) -> EndpointOperation:
    pk = _valid_pk(operation_id)
    operation = list_operations(principal, name).filter(pk=pk).first() if pk is not None else None
    if operation is None:
        raise NotFound(f"Operation {operation_id} not found.")
    return operation


# --- Observations ---

OBSERVATIONS_ORDER = Ordering("observations", (SortKey("id"),))


def _schedule_reconcile(endpoint: Endpoint) -> None:
    from .tasks import reconcile_observations

    if endpoint.registered:
        name = endpoint.endpoint
        transaction.on_commit(lambda: reconcile_observations.delay(name))


def list_observations(principal: Principal, name: str) -> QuerySet[Observation]:
    return Observation.objects.filter(endpoint=get_endpoint(principal, name)).order_by("id")


def _check_attributes(
    target: LwM2MPath, resource_type: ResourceType | None, attributes: Mapping[str, Any]
) -> None:
    given = {name for name, value in attributes.items() if value is not None}
    if target.object_id == 5 and (target.resource_id is not None or given):
        raise InvalidRequest({"path": _("Observe Object 5 as /5/0, without attributes.")})
    numeric = (
        resource_type is not None
        and resource_type.get_value_field() in ("int_value", "float_value")
        and resource_type.data_type != ResourceType.BOOLEAN
    )
    if not numeric and (thresholds := given.intersection(Observation.THRESHOLDS)):
        raise InvalidRequest(dict.fromkeys(thresholds, _("Only for a numeric resource.")))


def create_observation(
    principal: Principal, name: str, path: str, **attributes: Any
) -> Observation:
    """Observe an object instance or a resource; Leshan gets it when the endpoint is reachable."""
    endpoint = get_endpoint(principal, name, Capability.OPERATE)
    target, resource_type = _parse_readable(path)
    _check_attributes(target, resource_type, attributes)
    observation = Observation(endpoint=endpoint, path=str(target), **attributes)
    try:
        observation.clean_fields()
        observation.clean()
    except ValidationError as exc:
        raise InvalidRequest(
            {field: " ".join(messages) for field, messages in exc.message_dict.items()}
        ) from exc
    try:
        with transaction.atomic():
            observation.save()
            _schedule_reconcile(endpoint)
    except IntegrityError as exc:
        raise InvalidRequest({"path": _("This path is already observed.")}) from exc
    audit.observation_created(observation, actor=principal.actor)
    return observation


def cancel_observation(principal: Principal, name: str, observation_id: int | str) -> None:
    endpoint = get_endpoint(principal, name, Capability.OPERATE)
    pk = _valid_pk(observation_id)
    observation = endpoint.observations.filter(pk=pk).first() if pk is not None else None
    if observation is None:
        raise NotFound(f"Observation {observation_id} not found.")
    with transaction.atomic():
        observation.delete()
        _schedule_reconcile(endpoint)
    audit.observation_cancelled(observation, actor=principal.actor)


# --- Operation lists (fleet UI) ---

# Status groups of the operation filters; "pending" waits for the endpoint or its response.
OPERATION_STATUS_GROUPS = {
    "pending": (EndpointOperation.Status.QUEUED, EndpointOperation.Status.SENDING),
    "confirmed": (EndpointOperation.Status.CONFIRMED,),
    "unconfirmed": (EndpointOperation.Status.AMBIGUOUS,),
    "failed": (EndpointOperation.Status.FAILED,),
    "cancelled": (EndpointOperation.Status.CANCELLED,),
}
# "fota": the writes and executes of a firmware update.
OPERATION_TYPES = ("write", "execute", "read", "fota")
OPERATION_SORTS = ("created", "-created")


def _fota_step() -> Exists:
    return Exists(
        FirmwareUpdate.objects.filter(
            Q(send_uri_operation=OuterRef("pk")) | Q(execute_operation=OuterRef("pk"))
        )
    )


def _object_name() -> Subquery:
    types = ResourceType.objects.filter(object_id=OuterRef("object_id"))
    return Subquery(types.values("object_name")[:1])


@dataclass(frozen=True)
class OperationQuery:
    """Filters and sort of operation lists; q matches the actor or the API token name."""

    status: str = ""
    type: str = ""
    q: str = ""
    start: datetime | None = None
    end: datetime | None = None
    sort: str = "-created"

    def __post_init__(self):
        errors = {}
        if self.status and self.status not in OPERATION_STATUS_GROUPS:
            errors["status"] = f"Expected one of {', '.join(OPERATION_STATUS_GROUPS)}."
        if self.type and self.type not in OPERATION_TYPES:
            errors["type"] = f"Expected one of {', '.join(OPERATION_TYPES)}."
        if self.sort not in OPERATION_SORTS:
            errors["sort"] = f"Expected one of {', '.join(OPERATION_SORTS)}."
        if errors:
            raise InvalidRequest(errors)

    def filter(self, operations: QuerySet[EndpointOperation]) -> QuerySet[EndpointOperation]:
        if self.status:
            operations = operations.filter(status__in=OPERATION_STATUS_GROUPS[self.status])
        if self.type == "fota":
            operations = operations.filter(is_fota=True)
        elif self.type:
            operations = operations.filter(operation_type=self.type)
        if self.q:
            operations = operations.filter(
                Q(actor__icontains=self.q) | Q(api_token__name__icontains=self.q)
            )
        if self.start is not None:
            operations = operations.filter(timestamp_created__gte=self.start)
        if self.end is not None:
            operations = operations.filter(timestamp_created__lte=self.end)
        return operations

    def ordering(self) -> Ordering:
        descending = self.sort.startswith("-")
        return Ordering(
            f"operations:{self.sort}",
            (
                SortKey("timestamp_created", descending=descending),
                SortKey("id", descending=descending),
            ),
        )


def query_operations(
    principal: Principal,
    query: OperationQuery,
    *,
    endpoints: QuerySet[Endpoint] | None = None,
) -> Listing:
    """Return the operations of the readable endpoints, narrowed to endpoints if given.

    Rows carry is_fota (a step of a firmware update), object_name (Read of an object instance),
    and their endpoint, site, resource type, user, and API token.
    """
    readable = principal.endpoints(Capability.READ)
    if endpoints is not None:
        readable = readable.filter(pk__in=endpoints.values("pk"))
    operations = (
        EndpointOperation.objects.filter(endpoint__in=readable)
        .annotate(is_fota=_fota_step(), object_name=_object_name())
        .select_related("endpoint__site", "resource_type", "created_by", "api_token")
    )
    return Listing(query.filter(operations), query.ordering())


# --- Firmware updates ---


def list_firmware(principal: Principal) -> list[Firmware]:
    """Firmware images that can be installed (not deleted), newest version first."""
    return list_images(principal)


def get_firmware(principal: Principal, version: str) -> Firmware:
    """Return an available (non-deleted) firmware image by version."""
    firmware = Firmware.objects.filter(version=version, is_deleted=False).first()
    if firmware is None:
        raise NotFound(f"Firmware image {version!r} not found.")
    return firmware


def list_images(principal: Principal, *, deleted: bool = False) -> list[Firmware]:
    """Firmware images, newest version first; deleted ones too if deleted is True.

    Images are global: every principal reads all of them.
    """
    images = Firmware.objects.all() if deleted else Firmware.objects.filter(is_deleted=False)
    return sorted(images, key=lambda image: version_key(image.version), reverse=True)


def _from_version() -> Subquery:
    """The newest 3/0/3 the endpoint reported before the update started."""
    installed = Resource.objects.filter(
        endpoint=OuterRef("endpoint"),
        resource_type__object_id=3,
        resource_type__resource_id=3,
        instance_id=0,
        resource_instance_id=-1,
        timestamp_created__lte=OuterRef("timestamp_created"),
    ).order_by("-timestamp_created")
    return Subquery(installed.values("str_value")[:1])


UPDATES_ORDER = Ordering(
    "updates:newest",
    (
        SortKey("timestamp_created", descending=True),
        SortKey("id", descending=True),
    ),
)


def list_updates(
    principal: Principal, name: str, *, status: str | None = None
) -> QuerySet[FirmwareUpdate]:
    """Return the firmware updates of an endpoint, newest first, annotated with from_version."""
    endpoint = get_endpoint(principal, name)
    qs = (
        FirmwareUpdate.objects.filter(endpoint=endpoint)
        .annotate(from_version=_from_version())
        .select_related("endpoint", "firmware", "created_by", "cancelled_by", "send_uri_operation")
        .order_by("-timestamp_created", "-id")
    )
    if status:
        normalized = status.lower()
        if normalized in UPDATE_STATUS_GROUPS:
            qs = qs.filter(status__in=UPDATE_STATUS_GROUPS[normalized])
        elif normalized.upper() in FirmwareUpdate.Status.values:
            qs = qs.filter(status=normalized.upper())
        else:
            raise InvalidRequest({"status": f"Unknown status {status!r}."})
    return qs


def get_update(principal: Principal, name: str, update_id: int) -> FirmwareUpdate:
    """Return one firmware update of an endpoint, annotated with from_version."""
    pk = _valid_pk(update_id)
    update = list_updates(principal, name).filter(pk=pk).first() if pk is not None else None
    if update is None:
        raise NotFound(f"Firmware update {update_id} not found.")
    return update


# Status groups of the update filters.
UPDATE_STATUS_GROUPS = {
    "active": FirmwareUpdate.ACTIVE_STATUSES,
    "succeeded": (FirmwareUpdate.Status.SUCCEEDED,),
    "failed": (FirmwareUpdate.Status.FAILED,),
    "cancelled": (FirmwareUpdate.Status.CANCELLED,),
}
UPDATE_SORTS = ("started", "-started")


@dataclass(frozen=True)
class UpdateQuery:
    """Filters and sort of update lists; q matches the endpoint name or the target version."""

    status: str = ""
    fw: str = ""
    q: str = ""
    start: datetime | None = None
    end: datetime | None = None
    sort: str = "-started"

    def __post_init__(self):
        errors = {}
        if self.status and self.status not in UPDATE_STATUS_GROUPS:
            errors["status"] = f"Expected one of {', '.join(UPDATE_STATUS_GROUPS)}."
        if self.sort not in UPDATE_SORTS:
            errors["sort"] = f"Expected one of {', '.join(UPDATE_SORTS)}."
        if errors:
            raise InvalidRequest(errors)

    def filter(self, updates: QuerySet[FirmwareUpdate]) -> QuerySet[FirmwareUpdate]:
        if self.status:
            updates = updates.filter(status__in=UPDATE_STATUS_GROUPS[self.status])
        if self.fw:
            updates = updates.filter(firmware__version=self.fw)
        if self.q:
            updates = updates.filter(
                Q(endpoint__endpoint__icontains=self.q) | Q(firmware__version__icontains=self.q)
            )
        if self.start is not None:
            updates = updates.filter(timestamp_created__gte=self.start)
        if self.end is not None:
            updates = updates.filter(timestamp_created__lte=self.end)
        return updates

    def ordering(self) -> Ordering:
        descending = self.sort.startswith("-")
        return Ordering(
            f"updates:{self.sort}",
            (
                SortKey("timestamp_created", descending=descending),
                SortKey("id", descending=descending),
            ),
        )


def fleet_updates(
    principal: Principal, *, endpoints: QuerySet[Endpoint] | None = None
) -> QuerySet[FirmwareUpdate]:
    """Return the firmware updates of the readable endpoints, narrowed to endpoints if given."""
    readable = principal.endpoints(Capability.READ)
    if endpoints is not None:
        readable = readable.filter(pk__in=endpoints.values("pk"))
    return FirmwareUpdate.objects.filter(endpoint__in=readable)


def query_updates(
    principal: Principal,
    query: UpdateQuery,
    *,
    endpoints: QuerySet[Endpoint] | None = None,
) -> Listing:
    """Return the updates matching the query.

    Rows carry from_version, newest_id (the newest update of their endpoint), and their
    endpoint, site, firmware, and users.
    """
    newest = FirmwareUpdate.objects.filter(endpoint=OuterRef("endpoint")).order_by(
        "-timestamp_created", "-id"
    )
    updates = (
        fleet_updates(principal, endpoints=endpoints)
        .annotate(from_version=_from_version(), newest_id=Subquery(newest.values("id")[:1]))
        .select_related("endpoint__site", "firmware", "created_by", "cancelled_by")
    )
    return Listing(query.filter(updates), query.ordering())


def update_reports(
    principal: Principal, updates: Iterable[FirmwareUpdate]
) -> dict[int, list[Resource]]:
    """Map each update id to its 3/0/3, 5/0/3, and 5/0/5 reports from start to end, oldest first."""
    updates = list(updates)
    if not updates:
        return {}
    now = timezone.now()
    periods = {u.pk: (u.timestamp_created, u.completed_at or now) for u in updates}
    during = Q()
    for update in updates:
        during |= Q(endpoint=update.endpoint_id, timestamp_created__range=periods[update.pk])
    rows = (
        Resource.objects.filter(
            during,
            Q(resource_type__object_id=3, resource_type__resource_id=3)
            | Q(resource_type__object_id=5, resource_type__resource_id__in=(3, 5)),
            endpoint__in=principal.endpoints(Capability.READ),
            instance_id=0,
            resource_instance_id=-1,
        )
        .select_related("resource_type")
        .order_by("timestamp_created", "resource_type")
    )
    return {
        u.pk: [
            row
            for row in rows
            if row.endpoint_id == u.endpoint_id
            and periods[u.pk][0] <= row.timestamp_created <= periods[u.pk][1]
        ]
        for u in updates
    }


def start_update(principal: Principal, name: str, version: str) -> FirmwareUpdate:
    """Start a firmware update of an endpoint to the image with this version.

    InvalidRequest names "firmware" for an unknown, deleted, or unusable image and
    "endpoint" when the endpoint already has an active update.
    """
    endpoint = get_endpoint(principal, name, Capability.OPERATE)
    firmware = Firmware.objects.filter(version=version).first()
    if firmware is None:
        raise InvalidRequest({"firmware": f"Unknown firmware image {version!r}."})
    try:
        with log_context(actor=principal.actor):
            return start_firmware_update(endpoint, firmware, principal.actor_for(endpoint))
    except ValidationError as exc:
        message = "; ".join(exc.messages)
        busy = not firmware.is_deleted and (
            FirmwareUpdate.objects.filter(
                endpoint=endpoint, status__in=FirmwareUpdate.ACTIVE_STATUSES
            ).exists()
        )
        raise InvalidRequest({"endpoint" if busy else "firmware": message}) from exc


def cancel_update(principal: Principal, name: str, update_id: int) -> FirmwareUpdate:
    """Cancel the active firmware update update_id of an endpoint."""
    endpoint = get_endpoint(principal, name, Capability.OPERATE)
    pk = _valid_pk(update_id)
    update = (
        FirmwareUpdate.objects.filter(endpoint=endpoint, pk=pk).first() if pk is not None else None
    )
    if update is None:
        raise NotFound(f"Firmware update {update_id} not found.")
    if not update.is_active:
        raise InvalidRequest({"update": "The update is not active."})
    by = principal.user.get_username() if principal.user else principal.actor
    with log_context(actor=principal.actor):
        update = cancel_firmware_update(
            update,
            reason=f"Cancelled by {by}",
            cancelled_by=principal.user,
            actor=principal.actor_for(endpoint),
        )
    # The update can end between the check above and the cancel, which then changes nothing.
    if update.status != FirmwareUpdate.Status.CANCELLED:
        raise InvalidRequest({"update": "The update is not active."})
    return update


# --- Firmware images ---

FIRMWARE_MAX_SIZE = 1024 * 1024


def _manage_firmware(principal: Principal) -> None:
    """Firmware images are global: only superusers or firmware-scoped tokens manage them."""
    if principal.user is not None:
        if not principal.user.is_superuser:
            raise PermissionDenied("Only superusers manage firmware images.")
        return
    if Capability.MANAGE_FIRMWARE not in principal.capabilities:
        raise PermissionDenied("Token lacks firmware management scope.")


def _image(version: str) -> Firmware:
    firmware = Firmware.objects.filter(version=version).first()
    if firmware is None:
        raise NotFound(f"Firmware image {version!r} not found.")
    return firmware


def upload_firmware(principal: Principal, version: str, binary) -> Firmware:
    """Store a new firmware image; the version must be what the endpoint reports in 3/0/3.

    InvalidRequest names "version" (empty, with whitespace, too long, or taken, also by a
    deleted image) or "file" (missing, empty, or larger than 1 MB).
    """
    _manage_firmware(principal)
    version = version.strip()
    errors = {}
    if not version:
        errors["version"] = "Enter the version."
    elif any(char.isspace() for char in version):
        errors["version"] = "The version cannot contain whitespace."
    elif "/" in version or "\\" in version or version in (".", ".."):
        errors["version"] = "The version cannot contain slashes or be '.' or '..'."
    elif len(version) > Firmware._meta.get_field("version").max_length:
        errors["version"] = "The version is too long."
    else:
        existing = Firmware.objects.filter(version=version).first()
        if existing is not None:
            if existing.is_deleted:
                errors["version"] = f"Version {version!r} already exists as a deleted image."
            else:
                errors["version"] = f"Version {version!r} already exists."
    if binary is None:
        errors["file"] = "Choose an image file."
    elif not binary.size:
        errors["file"] = "The file is empty."
    elif binary.size > FIRMWARE_MAX_SIZE:
        errors["file"] = "The file size must be under 1 MB."
    if errors:
        raise InvalidRequest(errors)
    firmware = Firmware(version=version, binary=binary)
    try:
        with transaction.atomic():
            firmware.save()
    except IntegrityError as exc:
        if firmware.binary and firmware.binary.name:
            firmware.binary.storage.delete(firmware.binary.name)
        raise InvalidRequest({"version": f"Version {version!r} already exists."}) from exc
    audit.firmware_uploaded(firmware, actor=principal.actor)
    return firmware


def delete_firmware(principal: Principal, version: str) -> Firmware:
    """Soft-delete an image; new updates can no longer use it, the update history keeps it.

    ImageInUse (an InvalidRequest naming "firmware") while active updates in any site use it.
    """
    _manage_firmware(principal)
    with transaction.atomic():
        firmware = Firmware.objects.select_for_update().filter(version=version).first()
        if firmware is None:
            raise NotFound(f"Firmware image {version!r} not found.")
        if firmware.is_deleted:
            return firmware
        active = FirmwareUpdate.objects.filter(
            firmware=firmware, status__in=FirmwareUpdate.ACTIVE_STATUSES
        ).count()
        if active:
            audit.firmware_delete_blocked(firmware, actor=principal.actor)
            raise ImageInUse(active)
        firmware.is_deleted = True
        firmware.save(update_fields=["is_deleted"])
    audit.firmware_deleted(firmware, soft=True, actor=principal.actor)
    return firmware


def restore_firmware(principal: Principal, version: str) -> Firmware:
    """Make a soft-deleted image usable for new updates again."""
    _manage_firmware(principal)
    firmware = _image(version)
    if firmware.is_deleted:
        firmware.is_deleted = False
        firmware.save(update_fields=["is_deleted"])
        audit.firmware_restored(firmware, actor=principal.actor)
    return firmware
