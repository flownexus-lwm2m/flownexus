#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Endpoint detail: header, tab bar, Overview tab, and the Reboot action.

One view renders every tab. fleet/endpoint/base.html holds the header and the tab bar; each
tab has its own URL, a body template, and optionally a context function in TAB_CONTEXT.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from sensordata import services
from sensordata.models import EndpointOperation, FirmwareUpdate, ResourceType, SiteMembership
from sensordata.services import Capability, LwM2MPath, Principal
from ui import states

from ..access import capabilities, fleet_access_required, fleet_role_required, scoped_endpoints
from ..endpoints import fota_badge

REBOOT_PATH = "/3/0/4"
# Objects of the LwM2M core, the device, connectivity, and firmware, and the registration
# events of flownexus (10240). The Overview lists only the other, application objects.
CORE_OBJECTS = frozenset((*range(8), 10240))
PENDING_STATUSES = (EndpointOperation.Status.QUEUED, EndpointOperation.Status.SENDING)


@dataclass(frozen=True)
class Tab:
    key: str
    label: str
    template: str
    soon: bool = False


STUB = "fleet/endpoint/stub.html"
SOON = "fleet/endpoint/soon.html"
TABS = (
    Tab("overview", gettext_lazy("Overview"), "fleet/endpoint/overview.html"),
    Tab("firmware", gettext_lazy("Firmware"), STUB),
    Tab("operations", gettext_lazy("Operations"), STUB),
    Tab("lwm2m", gettext_lazy("LwM2M"), STUB),
    Tab("config", gettext_lazy("Config"), SOON, soon=True),
    Tab("logs", gettext_lazy("Logs & Metrics"), SOON, soon=True),
    Tab("coredumps", gettext_lazy("Coredumps"), SOON, soon=True),
)
TAB_BY_KEY = {tab.key: tab for tab in TABS}
# URL pattern of the tabs besides Overview.
TAB_PATTERN = "|".join(tab.key for tab in TABS[1:])

# Device card: Object 3 without the firmware version (in the header), plus signal strength.
DEVICE_FIELDS = (
    (gettext_lazy("Manufacturer"), 3, 0, ""),
    (gettext_lazy("Model"), 3, 1, ""),
    (gettext_lazy("Serial number"), 3, 2, ""),
    (gettext_lazy("Hardware version"), 3, 18, ""),
    (gettext_lazy("Battery"), 3, 9, "%"),
    (gettext_lazy("Signal strength"), 4, 2, "dBm"),
)
BINDINGS = {
    "U": gettext_lazy("UDP"),
    "UQ": gettext_lazy("UDP, queue mode"),
    "T": gettext_lazy("TCP"),
    "TQ": gettext_lazy("TCP, queue mode"),
    "S": gettext_lazy("SMS"),
    "SQ": gettext_lazy("SMS, queue mode"),
    "N": gettext_lazy("Non-IP"),
    "NQ": gettext_lazy("Non-IP, queue mode"),
}
PLACEHOLDERS = {
    "config": (
        "adjustments",
        gettext_lazy("No configuration management yet"),
        gettext_lazy("Desired configuration per endpoint, compared with the values it reports."),
        (
            gettext_lazy("Desired vs. reported values"),
            gettext_lazy("Changes that wait for the next wake-up"),
            gettext_lazy("Configuration templates per group"),
        ),
    ),
    "logs": (
        "chart-line",
        gettext_lazy("No device logs or metrics yet"),
        gettext_lazy(
            "The debug log and health metrics of this endpoint will appear here once it "
            "reports them."
        ),
        (
            gettext_lazy("Debug log with level control"),
            gettext_lazy("Signal, battery and uptime trends"),
        ),
    ),
    "coredumps": (
        "file-code",
        gettext_lazy("No coredumps yet"),
        gettext_lazy(
            "Coredumps uploaded by this endpoint will be listed here with firmware version "
            "and time."
        ),
        (
            gettext_lazy("Coredump list with firmware version"),
            gettext_lazy("Decoded backtrace and download"),
        ),
    ),
}


def tab_url(name: str, key: str) -> str:
    if key == "overview":
        return reverse("fleet:endpoint", args=[name])
    return reverse("fleet:endpoint-tab", args=[name, key])


# --- Values ---


@dataclass(frozen=True)
class Value:
    """A displayed resource value: text, a time, or missing (both None)."""

    text: str | None = None
    time: datetime | None = None
    code: bool = False


def display_value(row, unit: str = "") -> Value:
    value = row.get_value()
    data_type = row.resource_type.data_type
    if value is None:
        return Value()
    if data_type == ResourceType.TIME:
        try:
            return Value(time=datetime.fromtimestamp(int(value), UTC))
        except OverflowError, OSError, ValueError:
            return Value(text=str(value))
    if data_type == ResourceType.OPAQUE:
        return Value(text=bytes(value).hex(), code=True)
    if data_type == ResourceType.BOOLEAN:
        return Value(text="true" if value else "false", code=True)
    return Value(text=f"{value} {unit}" if unit else str(value))


@dataclass(frozen=True)
class LatestRow:
    name: str
    path: str
    value: Value
    updated: datetime
    history_url: str


@dataclass(frozen=True)
class ValueGroup:
    path: str
    object_id: int
    rows: list[LatestRow]


def _latest_values(principal, endpoint) -> tuple[list[dict], list[ValueGroup]]:
    """Return the Device card fields and the application values, grouped by object instance."""
    rows = services.latest_values(principal, endpoint.endpoint)
    single = {}
    groups: dict[tuple[int, int], ValueGroup] = {}
    history = tab_url(endpoint.endpoint, "lwm2m")
    for row in rows:
        rt = row.resource_type
        if row.resource_instance_id < 0:
            single[(rt.object_id, row.instance_id, rt.resource_id)] = row
        if rt.object_id in CORE_OBJECTS:
            continue
        instance = row.resource_instance_id if row.resource_instance_id >= 0 else None
        resource = LwM2MPath(rt.object_id, row.instance_id, rt.resource_id)
        key = (rt.object_id, row.instance_id)
        group = groups.setdefault(key, ValueGroup(f"/{key[0]}/{key[1]}", rt.object_id, []))
        group.rows.append(
            LatestRow(
                name=rt.name if instance is None else f"{rt.name} [{instance}]",
                path=str(LwM2MPath(rt.object_id, row.instance_id, rt.resource_id, instance)),
                value=display_value(row),
                updated=row.timestamp_created,
                history_url=f"{history}?{urlencode({'view': 'history', 'path': str(resource)})}",
            )
        )
    device = []
    for label, object_id, resource_id, unit in DEVICE_FIELDS:
        row = single.get((object_id, 0, resource_id))
        device.append(
            {
                "label": label,
                "path": f"{object_id}/0/{resource_id}",
                "value": display_value(row, unit) if row else Value(),
            }
        )
    return device, list(groups.values())


def _duration(seconds: int) -> str:
    if seconds >= 3600 and seconds % 3600 == 0:
        return _("%(count)s h") % {"count": seconds // 3600}
    if seconds >= 60 and seconds % 60 == 0:
        return _("%(count)s min") % {"count": seconds // 60}
    return _("%(count)s s") % {"count": seconds}


@dataclass(frozen=True)
class Callout:
    tone: str
    icon: str
    title: str
    text: str
    action_url: str = ""
    action_label: str = ""


def _pending_callout(endpoint, count: int, wait) -> Callout:
    url = f"{tab_url(endpoint.endpoint, 'operations')}?status=pending"
    label = _("View pending")
    if wait == states.Wait.WAKEUP:
        title = ngettext(
            "%(count)s operation waits for the next wake-up",
            "%(count)s operations wait for the next wake-up",
            count,
        )
        return Callout(
            states.Tone.SLEEPING,
            "zzz",
            title % {"count": count},
            _("Sent when the endpoint wakes up."),
            url,
            label,
        )
    if wait == states.Wait.REGISTRATION:
        title = ngettext(
            "%(count)s operation waits for registration",
            "%(count)s operations wait for registration",
            count,
        )
        return Callout(
            states.Tone.UNKNOWN,
            "hourglass",
            title % {"count": count},
            _("The endpoint is not registered. Pending operations are sent when it registers."),
            url,
            label,
        )
    title = ngettext("%(count)s operation in progress", "%(count)s operations in progress", count)
    return Callout(
        states.Tone.UNKNOWN,
        "hourglass",
        title % {"count": count},
        _("Sent to the endpoint now; the status changes when it responds."),
        url,
        label,
    )


def _overview(request, endpoint, detail) -> dict:
    now = detail["now"]
    callouts = []
    update = detail["update"]
    if update is not None and update.status == FirmwareUpdate.Status.FAILED:
        callouts.append(
            Callout(
                states.Tone.ERROR,
                "alert-triangle",
                _("Update to %(target)s failed") % {"target": update.firmware.version},
                update.failure_reason or _("No reason reported"),
                tab_url(endpoint.endpoint, "firmware"),
                _("View update"),
            )
        )
    never = endpoint.fleet_state == services.NEVER_REGISTERED
    if detail["pending_count"] and not never:
        callouts.append(_pending_callout(endpoint, detail["pending_count"], detail["wait"]))
    if never:
        callouts.append(
            Callout(
                states.Tone.UNKNOWN,
                "circle-dashed",
                _("Not registered yet"),
                _(
                    "flownexus knows this endpoint, but it has never registered with the LwM2M "
                    "server. Operations are queued and sent when it registers."
                ),
            )
        )
    expires = services.lifetime_expires(endpoint) if endpoint.registered else None
    expired = (
        expires is not None
        and services.reachability(endpoint, now=now) == services.Reachability.OFFLINE
    )
    device, groups = _latest_values(Principal.for_user(request.user), endpoint)
    return {
        "callouts": callouts,
        "never": never,
        "lifetime": _duration(endpoint.lifetime) if endpoint.lifetime else "",
        "expires": expires,
        "expired": expired,
        "in_grace": expires is not None and not expired and expires < now,
        "binding_label": BINDINGS.get(endpoint.binding_mode, ""),
        "device": device,
        "device_reported": any(field["value"] != Value() for field in device),
        "value_groups": groups,
        "lwm2m_url": tab_url(endpoint.endpoint, "lwm2m"),
        "history_url": f"{tab_url(endpoint.endpoint, 'lwm2m')}?view=history",
    }


def _placeholder(request, endpoint, detail) -> dict:
    icon, title, text, items = PLACEHOLDERS[detail["tab"].key]
    return {"placeholder": {"icon": icon, "title": title, "text": text, "items": items}}


TAB_CONTEXT = {"overview": _overview, **dict.fromkeys(PLACEHOLDERS, _placeholder)}


@fleet_access_required
def endpoint(request, name, tab="overview"):
    now = timezone.now()
    current = TAB_BY_KEY[tab]
    principal = Principal.for_user(request.user)
    try:
        ep = services.get_fleet_endpoint(principal, name, scope=scoped_endpoints(request), now=now)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    update = (
        FirmwareUpdate.objects.filter(endpoint=ep)
        .select_related("firmware")
        .order_by("-timestamp_created", "-id")
        .first()
    )
    pending_count = EndpointOperation.objects.filter(
        endpoint=ep, status__in=PENDING_STATUSES
    ).count()
    detail = {
        "now": now,
        "endpoint": ep,
        "tab": current,
        "update": update,
        "pending_count": pending_count,
        "wait": states.wait_for(ep.fleet_state),
        "fota": (
            fota_badge(
                update.status, update.firmware.version, update.failure_reason, ep.fleet_state
            )
            if update
            else None
        ),
        "tabs": [
            {
                "tab": item,
                "url": tab_url(ep.endpoint, item.key),
                "active": item.key == current.key,
                "count": pending_count if item.key == "operations" else 0,
            }
            for item in TABS
        ],
        "reboot_url": reverse("fleet:endpoint-reboot", args=[ep.endpoint]),
        "endpoints_url": reverse("fleet:endpoints"),
    }
    if build := TAB_CONTEXT.get(current.key):
        detail.update(build(request, ep, detail))
    return render(request, current.template, detail)


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def endpoint_reboot(request, name):
    """Queue Execute /3/0/4 (Operator and up, in a single site), then return to the tab."""
    if not capabilities(request).can_write:
        raise PermissionDenied
    principal = Principal.for_user(request.user)
    tab = request.POST.get("tab", "")
    try:
        ep = services.get_fleet_endpoint(
            principal, name, scope=scoped_endpoints(request, Capability.OPERATE)
        )
        services.queue_execute(principal, ep.endpoint, REBOOT_PATH)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest:
        messages.error(request, _("The reboot could not be queued: resource /3/0/4 is unknown."))
    else:
        wait = states.wait_for(ep.fleet_state)
        if wait == states.Wait.WAKEUP:
            text = _("Reboot of %(name)s queued. It is sent at the next wake-up.")
        elif wait == states.Wait.REGISTRATION:
            text = _("Reboot of %(name)s queued. It is sent when the endpoint registers.")
        else:
            text = _("Reboot of %(name)s queued. It is sent to the endpoint now.")
        messages.success(request, text % {"name": ep.endpoint})
    return redirect(tab_url(name, tab if tab in TAB_BY_KEY else "overview"))
