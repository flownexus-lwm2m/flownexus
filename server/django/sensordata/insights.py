#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Read-only fleet aggregates for the Overview (P-004 step 3.5, P-021)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from django.db import connection
from django.db.models import Count, Min, Q, QuerySet

from . import queries, services
from .models import (
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    FleetFirmwareSnapshot,
    FleetReachabilitySnapshot,
    Resource,
)
from .versions import version_key

CURRENT_WINDOW = timedelta(minutes=15)
ACTIVITY_WINDOW = timedelta(days=7)
RECENT_WINDOW = timedelta(hours=24)
OPERATION_WINDOW = timedelta(days=7)
UPDATE_WINDOW = timedelta(days=7)


@dataclass(frozen=True)
class FirmwareVersions:
    versions: list[tuple[str, int]]
    not_reported: int

    @property
    def total(self) -> int:
        return sum(count for _, count in self.versions) + self.not_reported


@dataclass(frozen=True)
class TelemetryRate:
    """Stored values per bucket (oldest first, empty buckets as 0) and endpoint coverage.

    The newest bucket is still running and ends at now.
    """

    buckets: list[tuple[datetime, int]]
    width: timedelta
    now: datetime
    current: int
    known: int
    recent: int

    @property
    def total(self) -> int:
        return sum(count for _, count in self.buckets)

    @property
    def silent(self) -> int:
        return max(0, self.known - self.recent)


@dataclass(frozen=True)
class OperationHealth:
    confirmed: int
    unconfirmed: int
    failed: int
    affected: list[EndpointOperation]
    bad_endpoints: int
    pending: int = 0
    oldest_pending: datetime | None = None

    @property
    def done(self) -> int:
        return self.confirmed + self.unconfirmed + self.failed


@dataclass(frozen=True)
class UpdateHealth:
    succeeded: int
    failed: int
    active_count: int
    active: list[FirmwareUpdate]

    @property
    def finished(self) -> int:
        return self.succeeded + self.failed


class Sample(NamedTuple):
    """Endpoint counts of one snapshot run; total is the base of the shares."""

    at: datetime
    counts: dict[str, int]
    total: int


def _readable(principal: services.Principal, scope: QuerySet[Endpoint]) -> QuerySet[Endpoint]:
    return services.list_endpoints(principal).filter(pk__in=scope.values("pk")).order_by()


def _scope_sites(principal: services.Principal, scope: QuerySet[Endpoint]) -> list[int]:
    return list(_readable(principal, scope).values_list("site_id", flat=True).distinct())


def _runs_sql() -> str:
    """CTE runs: the newest snapshot run per time_bucket; params site_ids, start, end, step.

    Relies on snapshot_fleet_state() writing all sites with one captured_at.
    """
    return f"""
        WITH runs AS (
            SELECT max(captured_at) AS at
            FROM {FleetReachabilitySnapshot._meta.db_table}
            WHERE site_id = ANY(%s) AND captured_at BETWEEN %s AND %s
            GROUP BY time_bucket(%s, captured_at)
        )
    """


def firmware_versions(
    principal: services.Principal, *, scope: QuerySet[Endpoint]
) -> FirmwareVersions:
    """Reported firmware versions in the scope, newest first, plus unreported endpoints."""
    rows = _readable(principal, scope).values("firmware_version").annotate(count=Count("pk"))
    versions: list[tuple[str, int]] = []
    not_reported = 0
    for row in rows:
        version = row["firmware_version"]
        if version:
            versions.append((version, row["count"]))
        else:
            not_reported += row["count"]
    versions.sort(key=lambda item: version_key(item[0]), reverse=True)
    return FirmwareVersions(versions=versions, not_reported=not_reported)


def telemetry_rate(
    principal: services.Principal,
    *,
    scope: QuerySet[Endpoint],
    start: datetime,
    now: datetime,
    width: timedelta,
) -> TelemetryRate:
    """Stored values per width bucket since start, and the values of the last CURRENT_WINDOW.

    Buckets of an hour or more come from the hourly continuous aggregate (real-time, so the
    running hour is included), shorter ones from the raw values.
    """
    endpoints = services.fleet_endpoints(principal, scope=scope, now=now).order_by()
    seconds = int(width.total_seconds())
    first = datetime.fromtimestamp(int(start.timestamp()) // seconds * seconds, UTC)
    hourly = width >= timedelta(hours=1)
    counts = queries.bucketed_resource_counts(
        endpoints,
        start_date=first,
        end_date=now,
        mode="hourly" if hourly else "raw",
        width=width,
    )
    if hourly and width > timedelta(hours=1):
        merged: dict[datetime, int] = {}
        for bucket, count in counts.items():
            key = datetime.fromtimestamp(int(bucket.timestamp()) // seconds * seconds, UTC)
            merged[key] = merged.get(key, 0) + count
        counts = merged
    buckets = []
    bucket = first
    while bucket < now:
        buckets.append((bucket, counts.get(bucket, 0)))
        bucket += width
    current = Resource.objects.filter(
        endpoint__in=endpoints.values("pk"), timestamp_created__gt=now - CURRENT_WINDOW
    ).count()
    stats = endpoints.aggregate(
        known=Count("pk", filter=~Q(fleet_state=services.NEVER_REGISTERED)),
        recent=Count("pk", filter=Q(last_seen_at__gte=now - RECENT_WINDOW)),
    )
    return TelemetryRate(
        buckets=buckets,
        width=width,
        now=now,
        current=current,
        known=stats["known"],
        recent=stats["recent"],
    )


def operations_health(
    principal: services.Principal, *, scope: QuerySet[Endpoint], now: datetime
) -> OperationHealth:
    """Outcomes of operations in the last 7 days, the latest bad one per endpoint, and all
    pending operations regardless of age."""
    readable = _readable(principal, scope)
    base = EndpointOperation.objects.filter(
        endpoint__in=readable.values("pk"),
        timestamp_created__gte=now - OPERATION_WINDOW,
        timestamp_created__lte=now,
    )
    bad_statuses = (EndpointOperation.Status.FAILED, EndpointOperation.Status.AMBIGUOUS)
    counts = base.aggregate(
        confirmed=Count("pk", filter=Q(status=EndpointOperation.Status.CONFIRMED)),
        unconfirmed=Count("pk", filter=Q(status=EndpointOperation.Status.AMBIGUOUS)),
        failed=Count("pk", filter=Q(status=EndpointOperation.Status.FAILED)),
        bad_endpoints=Count("endpoint_id", filter=Q(status__in=bad_statuses), distinct=True),
    )
    latest_ids = (
        base.filter(status__in=bad_statuses)
        .order_by("endpoint_id", "-timestamp_created", "-id")
        .distinct("endpoint_id")
        .values("pk")
    )
    affected = list(
        EndpointOperation.objects.filter(pk__in=latest_ids)
        .select_related("endpoint__site", "resource_type")
        .order_by("-timestamp_created", "-id")[:3]
    )
    pending = EndpointOperation.objects.filter(
        endpoint__in=readable.values("pk"),
        status__in=services.OPERATION_STATUS_GROUPS["pending"],
    ).aggregate(count=Count("pk"), oldest=Min("timestamp_created"))
    return OperationHealth(
        confirmed=counts["confirmed"],
        unconfirmed=counts["unconfirmed"],
        failed=counts["failed"],
        affected=affected,
        bad_endpoints=counts["bad_endpoints"],
        pending=pending["count"],
        oldest_pending=pending["oldest"],
    )


def update_health(
    principal: services.Principal, *, scope: QuerySet[Endpoint], now: datetime
) -> UpdateHealth:
    """Finished updates in the last 7 days and active updates, newest activity first."""
    base = services.fleet_updates(principal, endpoints=scope)
    finished = base.filter(
        status__in=(FirmwareUpdate.Status.SUCCEEDED, FirmwareUpdate.Status.FAILED),
        completed_at__gte=now - UPDATE_WINDOW,
        completed_at__lte=now,
    ).aggregate(
        succeeded=Count("pk", filter=Q(status=FirmwareUpdate.Status.SUCCEEDED)),
        failed=Count("pk", filter=Q(status=FirmwareUpdate.Status.FAILED)),
    )
    active = services.query_updates(
        principal, services.UpdateQuery(status="active"), endpoints=scope
    ).queryset.order_by("-timestamp_updated", "-id")
    return UpdateHealth(
        succeeded=finished["succeeded"],
        failed=finished["failed"],
        active_count=active.count(),
        active=list(active[:3]),
    )


def online_rate_series(
    principal: services.Principal,
    *,
    scope: QuerySet[Endpoint],
    start: datetime,
    now: datetime,
    step: timedelta,
) -> list[Sample]:
    """Online and sleeping endpoints over time, one sample per step from the fleet snapshots."""
    site_ids = _scope_sites(principal, scope)
    table = FleetReachabilitySnapshot._meta.db_table
    sql = f"""{_runs_sql()}
        SELECT r.captured_at, SUM(r.total), SUM(r.online), SUM(r.sleeping)
        FROM {table} AS r
        JOIN runs ON r.captured_at = runs.at
        WHERE r.site_id = ANY(%s) AND r.captured_at BETWEEN %s AND %s
        GROUP BY r.captured_at
        ORDER BY r.captured_at
    """
    samples = []
    if site_ids:
        with connection.cursor() as cursor:
            cursor.execute(sql, [site_ids, start, now, step, site_ids, start, now])
            samples = [
                Sample(at, {"online": int(online), "sleeping": int(sleeping)}, int(total))
                for at, total, online, sleeping in cursor.fetchall()
            ]
    return samples


def firmware_version_series(
    principal: services.Principal,
    *,
    scope: QuerySet[Endpoint],
    start: datetime,
    now: datetime,
    step: timedelta,
) -> list[Sample]:
    """Endpoints per firmware version over time, one sample per step from the fleet snapshots.

    Each sample is the newest snapshot run in its time_bucket of width step. counts maps
    the version ("" when not reported) to its endpoints in the sites of the scope.
    """
    site_ids = _scope_sites(principal, scope)
    sql = f"""{_runs_sql()}
        SELECT runs.at, f.firmware_version, SUM(f.endpoint_count)::bigint
        FROM runs
        LEFT JOIN {FleetFirmwareSnapshot._meta.db_table} AS f
            ON f.captured_at = runs.at AND f.site_id = ANY(%s)
            AND f.captured_at BETWEEN %s AND %s
        GROUP BY runs.at, f.firmware_version
        ORDER BY runs.at
    """
    by_time: dict[datetime, dict[str, int]] = {}
    if site_ids:
        with connection.cursor() as cursor:
            cursor.execute(sql, [site_ids, start, now, step, site_ids, start, now])
            for at, version, count in cursor.fetchall():
                counts = by_time.setdefault(at, {})
                if version is not None and count:
                    counts[version] = int(count)
    return [Sample(at, counts, sum(counts.values())) for at, counts in by_time.items()]
