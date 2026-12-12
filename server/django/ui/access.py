#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from functools import wraps

from django.core.exceptions import PermissionDenied

from sensordata.models import SiteMembership

Role = SiteMembership.Role


def site_role(request) -> str | None:
    """Return the role of the user in the current site; superusers act as admins."""
    if request.user.is_superuser:
        return Role.ADMIN
    membership = getattr(request, "site_membership", None)
    return membership.role if membership else None


def has_site_role(request, role: str) -> bool:
    current = site_role(request)
    return current is not None and current in SiteMembership.roles_at_least(role)


def is_site_member(request) -> bool:
    return request.user.is_superuser or bool(getattr(request, "available_sites", []))


def fleet_sites(request) -> list:
    """Return the active sites that the user may open in the fleet UI."""
    if request.user.is_superuser:
        return list(getattr(request, "available_sites", []))
    memberships = getattr(request, "available_site_memberships", [])
    return [membership.site for membership in memberships if membership.fleet_access]


def has_fleet_access(request) -> bool:
    return request.user.is_superuser or bool(fleet_sites(request))


def site_member_required(view):
    """Allow superusers and members of an active site, for example in customer apps."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not is_site_member(request):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped
