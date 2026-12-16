#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Helpers of filterable cursor lists: query URLs, page size, period filter, and cursor pages.

All lists share the query contract of the fleet UI and ``/api/v1/``: ``cursor`` and
``limit`` for pages, ``period`` (``24h``, ``7d``, ``30d``, ``custom``) with ISO-8601
times in ``from`` and ``to`` for a time range. Times without UTC offset are local to the IANA
zone in ``tz``, else to the profile time zone, else UTC. Any change of the query resets the
cursor.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.timezones import get_zone, profile_time_zone
from sensordata.errors import InvalidRequest
from sensordata.pagination import Listing

PERIODS = {
    "1h": timedelta(hours=1),
    "4h": timedelta(hours=4),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
CUSTOM_PERIOD = "custom"
LIMITS = (25, 50, 100)
DEFAULT_LIMIT = 25


def query_url(request, **changes: Any) -> str:
    """Return the current path with changed query parameters; empty values remove a key."""
    params = request.GET.copy()
    changes.setdefault("cursor", None)
    for key, value in changes.items():
        if value is None or value == "" or value is False:
            params.pop(key, None)
        else:
            params[key] = str(value)
    query = params.urlencode()
    return f"{request.path}?{query}" if query else request.path


def parse_instant(raw: str | None, zone: ZoneInfo | None = None) -> datetime | None:
    """Parse an ISO-8601 time; one without UTC offset is local to zone, or invalid without zone.

    A local time in a DST gap or overlap resolves with fold=0 (the offset before the change).
    """
    try:
        value = datetime.fromisoformat(raw or "")
    except ValueError:
        return None
    if value.tzinfo is None:
        if zone is None:
            return None
        value = value.replace(tzinfo=zone)
    return value.astimezone(UTC)


@dataclass(frozen=True)
class Period:
    key: str = ""
    start: datetime | None = None
    end: datetime | None = None
    error: str = ""

    @classmethod
    def for_request(cls, request, **kwargs) -> Period:
        return cls.from_params(request.GET, default_zone=profile_time_zone(request), **kwargs)

    @classmethod
    def from_params(
        cls, params, *, now: datetime | None = None, default_zone: str | None = None
    ) -> Period:
        key = params.get("period", "")
        if key in PERIODS:
            return cls(key, (now or timezone.now()) - PERIODS[key])
        if key != CUSTOM_PERIOD:
            return cls()
        zone = get_zone(params.get("tz")) or get_zone(default_zone) or ZoneInfo("UTC")
        start = parse_instant(params.get("from"), zone)
        end = parse_instant(params.get("to"), zone)
        if start and end and start > end:
            return cls(key, start, end, str(_("The start must be before the end.")))
        return cls(key, start, end)

    def filter(self, queryset: QuerySet, field: str) -> QuerySet:
        """Limit the queryset to the period; an invalid range keeps only its start."""
        if self.start:
            queryset = queryset.filter(**{f"{field}__gte": self.start})
        if self.end and not self.error:
            queryset = queryset.filter(**{f"{field}__lte": self.end})
        return queryset


@dataclass(frozen=True)
class CursorList:
    items: list[Any]
    limit: int
    limits: tuple[int, ...]
    next_url: str | None
    previous_url: str | None


def parse_list_limit(raw: Any, default: int = DEFAULT_LIMIT) -> int:
    try:
        limit = int(raw)
    except TypeError, ValueError:
        return default
    return limit if limit in LIMITS else default


def cursor_list(request, listing: Listing, *, default_limit: int = DEFAULT_LIMIT) -> CursorList:
    """Return one page of the listing; a stale or invalid cursor falls back to the first page."""
    limit = parse_list_limit(request.GET.get("limit"), default_limit)
    try:
        page = listing.page(cursor=request.GET.get("cursor") or None, limit=limit)
    except InvalidRequest:
        page = listing.page(limit=limit)
    return CursorList(
        items=page.items,
        limit=limit,
        limits=LIMITS,
        next_url=query_url(request, cursor=page.next_cursor) if page.next_cursor else None,
        previous_url=(
            query_url(request, cursor=page.previous_cursor) if page.previous_cursor else None
        ),
    )
