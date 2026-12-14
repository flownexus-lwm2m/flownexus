#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Read-only fleet aggregates for the Overview (P-004 step 3.5, P-021)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from django.db.models import Count, Q, QuerySet

from . import queries, services
from .models import Endpoint, EndpointOperation, FirmwareUpdate
from .versions import version_key

TELEMETRY_DAYS = 7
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
class DayCount:
    day: date
    count: int
    partial: bool = False


@dataclass(frozen=True)
class TelemetryActivity:
    days: list[DayCount]
    total: int
    known: int
    recent: int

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


def _readable(principal: services.Principal, scope: QuerySet[Endpoint]) -> QuerySet[Endpoint]:
    return services.list_endpoints(principal).filter(pk__in=scope.values("pk")).order_by()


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


def telemetry_activity(
    principal: services.Principal, *, scope: QuerySet[Endpoint], now: datetime
) -> TelemetryActivity:
    """Readings per UTC day for the last 7 days and endpoint coverage.

    Today comes from hourly buckets because the daily aggregate has a one-day
    end offset and its current bucket may lag.
    """
    endpoints = services.fleet_endpoints(principal, scope=scope, now=now).order_by()
    today = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start = today - timedelta(days=TELEMETRY_DAYS - 1)
    tomorrow = today + timedelta(days=1)
    daily = queries.bucketed_resource_counts(
        endpoints, start_date=start, end_date=today, mode="daily"
    )
    hourly = queries.bucketed_resource_counts(
        endpoints, start_date=today, end_date=tomorrow, mode="hourly"
    )
    daily_by_day = {bucket.date(): count for bucket, count in daily.items()}
    today_count = sum(count for bucket, count in hourly.items() if bucket.date() == today.date())
    days = []
    for offset in range(TELEMETRY_DAYS):
        day = (start + timedelta(days=offset)).date()
        partial = day == today.date()
        days.append(
            DayCount(
                day=day,
                count=today_count if partial else daily_by_day.get(day, 0),
                partial=partial,
            )
        )
    stats = endpoints.aggregate(
        known=Count("pk", filter=~Q(fleet_state=services.NEVER_REGISTERED)),
        recent=Count("pk", filter=Q(last_seen_at__gte=now - RECENT_WINDOW)),
    )
    return TelemetryActivity(
        days=days,
        total=sum(day.count for day in days),
        known=stats["known"],
        recent=stats["recent"],
    )


def operations_health(
    principal: services.Principal, *, scope: QuerySet[Endpoint], now: datetime
) -> OperationHealth:
    """Outcomes of operations in the last 7 days, and the latest bad one per endpoint."""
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
    return OperationHealth(
        confirmed=counts["confirmed"],
        unconfirmed=counts["unconfirmed"],
        failed=counts["failed"],
        affected=affected,
        bad_endpoints=counts["bad_endpoints"],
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
