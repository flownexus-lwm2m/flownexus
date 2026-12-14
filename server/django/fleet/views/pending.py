#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Pages of the fleet UI that later steps of the redesign build; until then they show an
empty state, so the navigation works while the UI is built under /fleet/."""

from django.core.exceptions import PermissionDenied
from django.shortcuts import render
from django.utils.translation import gettext as _

from ..access import capabilities, fleet_access_required


def _pending(request, title: str, icon: str):
    return render(request, "fleet/pending.html", {"title": title, "icon": icon})


@fleet_access_required
def endpoints(request):
    return _pending(request, _("Endpoints"), "cpu")


@fleet_access_required
def firmware(request):
    return _pending(request, _("Firmware"), "package")


@fleet_access_required
def operations(request):
    return _pending(request, _("Operations"), "arrow-bar-to-right")


@fleet_access_required
def settings(request):
    if not capabilities(request).can_view_settings:
        raise PermissionDenied
    return _pending(request, _("Settings"), "settings")


@fleet_access_required
def profile(request):
    return _pending(request, _("Profile"), "user")
