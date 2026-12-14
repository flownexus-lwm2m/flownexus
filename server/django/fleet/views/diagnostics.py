#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Diagnostics placeholders: planned pages with their own URLs and an empty state."""

from django.shortcuts import render
from django.urls import reverse
from django.utils.translation import gettext as _

from ..access import fleet_access_required


def _placeholder(request, **context):
    return render(request, "fleet/placeholder.html", context)


@fleet_access_required
def issues(request):
    endpoints = reverse("fleet:endpoints")
    return _placeholder(
        request,
        title=_("Issues"),
        icon="bug",
        heading=_("Issue tracking is not available yet"),
        text=_(
            "Issues will group crashes, coredumps and failed operations across the fleet, "
            "so you see which endpoints need attention and since when."
        ),
        items=[
            _("Crash rate per firmware version"),
            _("Coredumps with endpoint and firmware"),
            _("Failed and unconfirmed operations, grouped by cause"),
        ],
        note=_("Until then:"),
        actions=[
            {
                "url": f"{endpoints}?state=anomalies",
                "label": _("Endpoints with anomalies"),
                "icon": "alert-triangle",
            },
            {
                "url": f"{reverse('fleet:operations')}?status=failed",
                "label": _("Failed operations"),
                "icon": "arrow-bar-to-right",
            },
        ],
    )


@fleet_access_required
def logs(request):
    return _placeholder(
        request,
        title=_("Logs & Metrics"),
        icon="chart-line",
        heading=_("Device logs and metrics are not available yet"),
        text=_(
            "Debug logs and health metrics (signal, battery, uptime) will appear here "
            "once endpoints report them."
        ),
        items=[_("Per-endpoint debug log with level control"), _("Fleet-wide metrics and trends")],
        note=_("Until then, each endpoint lists the values it reports in its LwM2M tab."),
        actions=[{"url": reverse("fleet:endpoints"), "label": _("Go to endpoints"), "icon": "cpu"}],
    )
