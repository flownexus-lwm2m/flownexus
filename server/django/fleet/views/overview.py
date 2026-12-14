#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet Overview: summary tiles and the widget grid of the current scope."""

from __future__ import annotations

from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from sensordata import services
from sensordata.services import Principal
from ui.views import ALL_SITES_KEY

from ..access import fleet_access_required, scoped_endpoints
from ..live import live_url
from ..overview import build_widgets
from ..summary import FleetCounts, summary_tiles


@fleet_access_required
def index(request):
    now = timezone.now()
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request)
    raw = services.count_endpoints(principal, scope=scope, now=now)
    counts = FleetCounts(**raw, failed_updates=raw[services.ANOMALIES])
    all_sites = request.current_site_key == ALL_SITES_KEY
    endpoints_url = reverse("fleet:endpoints")
    context = {
        "counts": counts,
        "as_of": now,
        "tiles": summary_tiles(
            counts,
            lambda state: (
                f"{endpoints_url}?{urlencode({'state': state})}" if state else endpoints_url
            ),
            mode="link",
            all_sites=all_sites,
        ),
        "widgets": build_widgets(request, principal, scope, now=now) if counts.total else [],
        "live_url": live_url(request, "summary"),
    }
    return render(request, "fleet/index.html", context)
