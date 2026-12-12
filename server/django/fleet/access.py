#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from functools import wraps

from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect

from sensordata.models import SiteMembership
from ui.access import fleet_sites, has_site_role
from ui.views import ALL_SITES_KEY


def _site_allowed(request, sites) -> bool:
    if request.current_site_key == ALL_SITES_KEY:
        memberships = getattr(request, "available_site_memberships", [])
        return len(sites) > 1 and all(m.fleet_access for m in memberships)
    return getattr(request, "site", None) in sites


def fleet_access_required(view):
    """Allow users with fleet access and keep the site context on fleet sites.

    The site switcher of the fleet shell lists only fleet sites. When the current
    site context includes a site without fleet access, a plain GET switches to
    the first fleet site; other requests are denied, so no action is lost silently.
    """

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        sites = fleet_sites(request)
        if not request.user.is_superuser:
            if not sites:
                raise PermissionDenied
            if not _site_allowed(request, sites):
                if request.method != "GET" or request.headers.get("HX-Request"):
                    raise PermissionDenied
                request.session["current_site_id"] = sites[0].id
                return redirect(request.get_full_path())
        request.shell_sites = sites
        return view(request, *args, **kwargs)

    return wrapped


def fleet_role_required(role: str):
    """Require fleet access and at least the given role in the current site.

    Fleet access implies the viewer role, also in "All sites" mode. Higher roles
    need a single current site.
    """

    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if role != SiteMembership.Role.VIEWER and not has_site_role(request, role):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return fleet_access_required(wrapped)

    return decorator
