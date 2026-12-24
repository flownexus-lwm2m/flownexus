#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Endpoint list with summary tiles, filters, sort, cursor pages, and CSV export."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import UTC

from django.http import StreamingHttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_http_methods

from core.db import release_db_connections
from sensordata import services
from sensordata.pagination import Listing
from sensordata.services import Principal
from ui.listing import cursor_list, query_url
from ui.views import ALL_SITES_KEY

from .. import administration, metrics
from ..access import capabilities, fleet_access_required, scoped_endpoints
from ..endpoints import (
    DEFAULT_SORT,
    FILTER_KEYS,
    endpoint_fota,
    endpoint_query,
    firmware_options,
    with_fota,
)
from ..live import live_url
from ..summary import FleetCounts, summary_tiles


@dataclass(frozen=True)
class Column:
    key: str
    label: str


COLUMNS = (
    Column("status", _("Status")),
    Column("name", _("Name")),
    Column("site", _("Site")),
    Column("fw", _("Firmware")),
    Column("last_seen", _("Last seen")),
)


@dataclass(frozen=True)
class SortHeader:
    label: str
    href: str
    direction: str
    icon: str


def _sort_headers(request, sort: str, all_sites: bool) -> list[SortHeader]:
    """Sort links: a click sorts ascending, a second click on the sorted column descending."""
    headers = []
    for column in COLUMNS:
        if column.key == "site" and not all_sites:
            continue
        direction = {column.key: "ascending", f"-{column.key}": "descending"}.get(sort, "")
        target = f"-{column.key}" if direction == "ascending" else column.key
        headers.append(
            SortHeader(
                label=column.label,
                href=query_url(request, sort=None if target == DEFAULT_SORT else target),
                direction=direction,
                icon={"ascending": "chevron-up", "descending": "chevron-down"}.get(
                    direction, "selector"
                ),
            )
        )
    return headers


def _metric_filter(request, principal, scope):
    """The metric of ?metric= and the scope narrowed to its endpoints that need attention."""
    metric = metrics.find(request.GET.get("metric") or "")
    narrowed = metric and metrics.attention_endpoints(metric, principal, scope)
    return (metric, narrowed) if narrowed is not None else (None, scope)


def _metric_filter_label(metric) -> str:
    direction, limit = metric.threshold
    values = {"metric": metric.label, "limit": metrics.number_text(limit, metric.unit)}
    if direction == metrics.BELOW:
        return _("%(metric)s below %(limit)s") % values
    return _("%(metric)s above %(limit)s") % values


@fleet_access_required
def endpoints(request):
    now = timezone.now()
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request)
    query = endpoint_query(request.GET)
    metric, listed = _metric_filter(request, principal, scope)
    all_sites = request.current_site_key == ALL_SITES_KEY
    raw = services.count_endpoints(principal, scope=scope, now=now)
    counts = FleetCounts(**raw, failed_updates=raw[services.ANOMALIES])
    site = getattr(request, "site", None)
    can_move = capabilities(request).can_admin and site is not None and not all_sites
    context = {
        "counts": counts,
        "query": query,
        "all_sites": all_sites,
        "live_url": live_url(request, "endpoints", "firmware"),
        "move_source": site,
        "move_targets": administration.move_targets(request.user, site) if can_move else [],
    }
    if counts.total:
        listing = services.query_endpoints(principal, query, scope=listed, now=now)
        filtered = metric is not None or any(getattr(query, key) for key in FILTER_KEYS)
        page = cursor_list(
            request,
            Listing(with_fota(listing.queryset), listing.ordering),
        )
        for endpoint in page.items:
            endpoint.fota = endpoint_fota(endpoint)
        headers = _sort_headers(request, query.sort, all_sites)
        export_params = {key: getattr(query, key) for key in FILTER_KEYS if getattr(query, key)}
        if query.sort != DEFAULT_SORT:
            export_params["sort"] = query.sort
        if metric is not None:
            export_params["metric"] = metric.key
        context.update(
            page=page,
            filtered=filtered,
            result_count=listing.queryset.count() if filtered else counts.total,
            firmware_options=firmware_options(scope),
            headers=headers,
            # Sort columns, the row chevron, and the checkbox column of writers.
            colspan=len(headers) + 1 + capabilities(request).can_write,
            reset_url=query_url(request, q=None, state=None, fw=None, metric=None),
            metric_filter=metric and _metric_filter_label(metric),
            metric_reset_url=query_url(request, metric=None),
            export_url=(
                f"{reverse('fleet:endpoints-export')}?{urlencode(export_params)}"
                if export_params
                else reverse("fleet:endpoints-export")
            ),
            tiles=summary_tiles(
                counts,
                lambda state: query_url(request, state=state or None),
                mode="filter",
                active=query.state,
                all_sites=all_sites,
            ),
        )
    return render(request, "fleet/endpoints.html", context)


# --- CSV export ---

CSV_HEADER = ("name", "site", "status", "firmware", "firmware_update", "binding", "last_seen")
# Spreadsheets run cells that start with these characters as formulas.
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_cell(value) -> str:
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(FORMULA_PREFIXES) else text


class _Echo:
    def write(self, value):
        return value


def _csv_lines(endpoints):
    writer = csv.writer(_Echo())
    yield "\ufeff" + writer.writerow(CSV_HEADER)
    try:
        for endpoint in endpoints.iterator(chunk_size=500):
            fota = endpoint_fota(endpoint)
            last_seen = endpoint.last_seen_at
            yield writer.writerow(
                csv_cell(value)
                for value in (
                    endpoint.endpoint,
                    endpoint.site.name if endpoint.site else "",
                    endpoint.fleet_state,
                    endpoint.firmware_version,
                    fota.key if fota else "",
                    endpoint.binding_mode,
                    last_seen.astimezone(UTC).isoformat() if last_seen else "",
                )
            )
    finally:
        release_db_connections()


@require_http_methods(["GET", "POST"])
@fleet_access_required
def endpoints_export(request):
    """Stream the endpoints of the current scope as CSV, for every fleet role.

    GET exports the filtered list (same query contract as the list); POST exports the
    endpoints selected by name. POST carries a CSRF token and keeps long selections out of
    the URL.
    """
    now = timezone.now()
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request)
    if request.method == "POST":
        query = endpoint_query({"sort": request.POST.get("sort")})
        scope = scope.filter(endpoint__in=request.POST.getlist("endpoint"))
    else:
        query = endpoint_query(request.GET)
        scope = _metric_filter(request, principal, scope)[1]
    listing = services.query_endpoints(principal, query, scope=scope, now=now)
    rows = with_fota(listing.queryset).order_by(*listing.ordering.order_by())
    response = StreamingHttpResponse(_csv_lines(rows), content_type="text/csv; charset=utf-8")
    filename = f"endpoints-{now.astimezone(UTC):%Y%m%d-%H%M%S}.csv"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
