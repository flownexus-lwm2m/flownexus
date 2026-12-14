#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from dataclasses import dataclass
from functools import wraps

from django.core.exceptions import PermissionDenied
from django.db.models import QuerySet
from django.shortcuts import redirect

from core.middleware import UNASSIGNED_SITE_KEY
from sensordata.models import Endpoint, SiteMembership
from sensordata.services import Capability, Principal
from ui.access import fleet_sites, has_site_role
from ui.views import ALL_SITES_KEY

Role = SiteMembership.Role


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
            if role != Role.VIEWER and not has_site_role(request, role):
                raise PermissionDenied
            return view(request, *args, **kwargs)

        return fleet_access_required(wrapped)

    return decorator


@dataclass(frozen=True)
class Capabilities:
    """What the user may do in the current fleet scope; templates hide what is not allowed.

    "All sites" is read-only, except global firmware images for superusers.
    """

    can_write: bool
    can_admin: bool
    can_manage_firmware: bool
    can_view_settings: bool


def capabilities(request) -> Capabilities:
    key = request.current_site_key
    has_site = getattr(request, "site", None) is not None
    admin_anywhere = request.user.is_superuser or any(
        m.role == Role.ADMIN and m.fleet_access
        for m in getattr(request, "available_site_memberships", [])
    )
    can_admin = has_site and has_site_role(request, Role.ADMIN)
    can_write_scope = has_site or (key == UNASSIGNED_SITE_KEY and request.user.is_superuser)
    return Capabilities(
        can_write=(
            can_write_scope and key != ALL_SITES_KEY and has_site_role(request, Role.OPERATOR)
        ),
        can_admin=can_admin,
        can_manage_firmware=request.user.is_superuser,
        can_view_settings=(
            can_admin or request.user.is_superuser or (key == ALL_SITES_KEY and admin_anywhere)
        ),
    )


def scoped_endpoints(request, capability: Capability = Capability.READ) -> QuerySet[Endpoint]:
    """Return the endpoints of the current fleet scope on which the user holds the capability.

    Needs fleet_access_required, which sets request.shell_sites.
    """
    endpoints = Principal.for_user(request.user).endpoints(capability)
    key = request.current_site_key
    if key == ALL_SITES_KEY:
        return endpoints.filter(site__in=request.shell_sites)
    if key == UNASSIGNED_SITE_KEY and request.user.is_superuser:
        return endpoints.filter(site__isnull=True)
    site = getattr(request, "site", None)
    if site is None or site not in request.shell_sites:
        return endpoints.none()
    return endpoints.filter(site=site)
