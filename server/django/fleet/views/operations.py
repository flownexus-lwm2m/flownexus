#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet-wide Operations: every EndpointOperation in the scope, with endpoint and actor.

The two tiles toggle the Pending and the "Failed, last 7 days" filters; their counts equal
the result size of those filters.
"""

from __future__ import annotations

from django.db.models import Count, Q
from django.shortcuts import render
from django.utils import timezone
from django.utils.translation import gettext as _

from sensordata import services
from sensordata.models import EndpointOperation
from sensordata.services import OperationQuery, Principal
from ui import states
from ui.listing import PERIODS, query_url
from ui.views import ALL_SITES_KEY

from ..access import fleet_access_required, scoped_endpoints
from ..live import live_url
from ..operations import operation_list
from ..summary import Tile

FAILED_PERIOD = "7d"
CLEAR_PERIOD = {"period": None, "from": None, "to": None}


def _tile(request, key: str, label: str, value: int, state: str, pressed: bool, target: dict):
    shown = states.resolve("operation", state)
    return Tile(
        key=key,
        label=label,
        value=value,
        href=query_url(request, **({"status": None} | CLEAR_PERIOD if pressed else target)),
        icon=shown.icon,
        tone=shown.tone,
        title=shown.help,
        pressed=pressed,
        go_icon="x" if pressed else "filter",
    )


@fleet_access_required
def operations(request):
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request)
    in_scope = services.query_operations(principal, OperationQuery(), endpoints=scope).queryset
    names = tuple(
        in_scope.order_by("endpoint__endpoint")
        .values_list("endpoint__endpoint", flat=True)
        .distinct()
    )
    ops = operation_list(
        request,
        principal,
        endpoints=scope,
        show_endpoint=True,
        show_site=request.current_site_key == ALL_SITES_KEY,
        endpoint_options=names,
    )
    since = timezone.now() - PERIODS[FAILED_PERIOD]
    counts = in_scope.order_by().aggregate(
        pending=Count("pk", filter=Q(status__in=services.OPERATION_STATUS_GROUPS["pending"])),
        failed=Count(
            "pk",
            filter=Q(status=EndpointOperation.Status.FAILED, timestamp_created__gte=since),
        ),
    )
    status, period = ops.query.status, ops.period.key
    tiles = [
        _tile(
            request,
            "pending",
            _("Pending"),
            counts["pending"],
            "QUEUED",
            status == "pending",
            {"status": "pending", **CLEAR_PERIOD},
        ),
        _tile(
            request,
            "failed",
            _("Failed, last 7 days"),
            counts["failed"],
            "FAILED",
            status == "failed" and period == FAILED_PERIOD,
            {"status": "failed", **CLEAR_PERIOD, "period": FAILED_PERIOD},
        ),
    ]
    return render(
        request,
        "fleet/operations.html",
        {
            "ops": ops,
            "tiles": {"mode": "filter", "items": tiles},
            "extra_filters_template": "fleet/partials/operation_endpoint_filter.html",
            "scope_name": (
                _("all sites")
                if request.current_site_key == ALL_SITES_KEY
                else request.site.name
                if getattr(request, "site", None)
                else _("endpoints without a site")
            ),
            "live_url": live_url(request, "operations", "endpoints"),
        },
    )
