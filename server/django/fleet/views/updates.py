#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Start and cancel firmware updates; shared by the endpoint detail and the Firmware pages.

Both take the endpoint name in the form and return to next, a fleet URL.
"""

from __future__ import annotations

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from sensordata import services
from sensordata.models import Firmware, SiteMembership
from sensordata.services import Capability, Principal
from ui import states

from ..access import capabilities, fleet_role_required, scoped_endpoints
from ..endpoints import endpoint_url


def fleet_next(request, fallback: str) -> str:
    """The posted next URL if it is a fleet URL on this host, else fallback."""
    url = request.POST.get("next", "")
    safe = url_has_allowed_host_and_scheme(
        url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    )
    return url if safe and url.startswith(reverse("fleet:index")) else fallback


def _next_url(request, name: str) -> str:
    return fleet_next(
        request, endpoint_url(name, "firmware") if name else reverse("fleet:firmware-updates")
    )


def _operate(request, name: str):
    """The principal and endpoint of an update action; raises PermissionDenied or NotFound."""
    if not capabilities(request).can_write:
        raise PermissionDenied
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request, Capability.OPERATE)
    try:
        return principal, services.get_fleet_endpoint(principal, name, scope=scope)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def update_start(request):
    name = request.POST.get("endpoint", "")
    version = request.POST.get("firmware", "")
    try:
        principal, ep = _operate(request, name)
        services.start_update(principal, ep.endpoint, version)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest as exc:
        if "endpoint" in exc.errors:
            text = _("%(name)s already has an active update. Cancel it or wait until it ends.")
        elif not Firmware.objects.filter(version=version, is_deleted=False).exists():
            text = _("The firmware image %(version)s is deleted or unknown. Choose another image.")
        else:
            text = _("The update to %(version)s could not be started. Check the firmware image.")
        messages.error(request, text % {"name": name, "version": version})
    else:
        wait = states.wait_for(ep.fleet_state)
        if wait == states.Wait.WAKEUP:
            text = _("Update of %(name)s to %(version)s started. It begins at the next wake-up.")
        elif wait == states.Wait.REGISTRATION:
            text = _(
                "Update of %(name)s to %(version)s started. It begins when the endpoint registers."
            )
        else:
            text = _("Update of %(name)s to %(version)s started.")
        messages.success(request, text % {"name": ep.endpoint, "version": version})
    return redirect(_next_url(request, name))


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def update_cancel(request):
    name = request.POST.get("endpoint", "")
    try:
        update_id = int(request.POST.get("update", ""))
    except ValueError:
        update_id = 0
    try:
        principal, ep = _operate(request, name)
        update = services.cancel_update(principal, ep.endpoint, update_id)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest:
        messages.info(request, _("The update already ended; there is nothing to cancel."))
    else:
        messages.success(
            request,
            _("Update of %(name)s to %(version)s cancelled.")
            % {"name": ep.endpoint, "version": update.firmware.version},
        )
    return redirect(_next_url(request, name))
