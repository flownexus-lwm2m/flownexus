#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.middleware import UNASSIGNED_SITE_KEY
from sensordata.models import Site, SiteMembership

from . import customer_apps
from .access import has_fleet_access, is_site_member

ALL_SITES_KEY = "all"


def home(request):
    """Redirect authenticated users to their shell: Fleet if permitted, else first customer app."""
    if has_fleet_access(request):
        return redirect("fleet:index")
    if is_site_member(request):
        if installed := customer_apps.installed():
            return redirect(installed[0].url)
    raise PermissionDenied


@require_POST
def switch_site(request):
    """Store the selected site in the session and return to the page of the form."""
    key = request.POST.get("site", "")
    user = request.user
    if key == ALL_SITES_KEY:
        if len(getattr(request, "available_sites", [])) > 1:
            request.session["current_site_id"] = ALL_SITES_KEY
    elif key == UNASSIGNED_SITE_KEY:
        if user.is_superuser:
            request.session["current_site_id"] = UNASSIGNED_SITE_KEY
    elif key.isdigit():
        sites = Site.objects.filter(id=int(key), is_active=True)
        if not user.is_superuser:
            sites = sites.filter(id__in=SiteMembership.objects.filter(user=user).values("site_id"))
        if site := sites.first():
            request.session["current_site_id"] = site.id

    next_url = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = "/"
    return redirect(next_url)
