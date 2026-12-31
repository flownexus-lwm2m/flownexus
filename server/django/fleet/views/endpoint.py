#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Endpoint detail: header, tab bar, the tabs, and the Reboot, Read, Write, and Execute actions.

One view renders every tab. fleet/endpoint/base.html holds the header, the tab bar, and the
dialogs of the header actions; each tab has its own URL, a body template, and optionally a
context function in TAB_CONTEXT.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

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
from sensordata.models import Endpoint, EndpointOperation, FirmwareUpdate, Resource, SiteMembership
from sensordata.pagination import Listing, Ordering, SortKey
from sensordata.services import Capability, LwM2MPath, Principal
from sensordata.versions import normalize_version
from ui import states
from ui.listing import CUSTOM_PERIOD, Period, cursor_list, query_url

from ..access import capabilities, fleet_access_required, fleet_role_required, scoped_endpoints
from ..endpoints import endpoint_url, fota_badge
from ..firmware import (
    OPERATIONS,
    RESULT_LABELS,
    STATE_LABELS,
    start_dialog,
    timeline,
    update_rows,
)
from ..live import site_live_url
from ..lwm2m import (
    FIRMWARE_ERROR,
    READ_HINT,
    current_values,
    history_chart,
    is_firmware_path,
    write_form,
)
from ..operations import operation_list
from ..values import Value, display_value

REBOOT_PATH = "/3/0/4"
HISTORY_FILTER_ID = "lw-history-filter"
# Objects of the LwM2M core, the device, connectivity, and firmware, and the registration
# events of flownexus (10240). The Overview lists only the other, application objects.
CORE_OBJECTS = frozenset((*range(8), 10240))
PENDING_STATUSES = (EndpointOperation.Status.QUEUED, EndpointOperation.Status.SENDING)


@dataclass(frozen=True)
class Tab:
    key: str
    label: str
    template: str
    topics: tuple[str, ...] = ("endpoints", "firmware")
    soon: bool = False


SOON = "fleet/endpoint/soon.html"
TABS = (
    Tab(
        "overview",
        gettext_lazy("Overview"),
        "fleet/endpoint/overview.html",
        ("endpoints", "data", "operations", "firmware"),
    ),
    Tab(
        "firmware",
        gettext_lazy("Firmware"),
        "fleet/endpoint/firmware.html",
        ("firmware", "endpoints"),
    ),
    Tab(
        "operations",
        gettext_lazy("Operations"),
        "fleet/endpoint/operations.html",
        ("operations", "endpoints"),
    ),
    Tab(
        "lwm2m",
        gettext_lazy("LwM2M"),
        "fleet/endpoint/lwm2m.html",
        ("data", "operations", "endpoints"),
    ),
    Tab(
        "observations",
        gettext_lazy("Observations"),
        "fleet/endpoint/observations.html",
        ("operations", "data", "endpoints"),
    ),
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
# Fields of the Observe dialog: name, label, hint, and step of the number input.
OBSERVE_FIELDS = (
    (
        "path",
        gettext_lazy("Path"),
        READ_HINT,
        "",
    ),
    ("pmin", gettext_lazy("Minimum period"), gettext_lazy("Seconds between two reports."), "1"),
    (
        "pmax",
        gettext_lazy("Maximum period"),
        gettext_lazy("Reports at least once in this many seconds."),
        "1",
    ),
    ("gt", gettext_lazy("Upper threshold"), gettext_lazy("Reports when crossed."), "any"),
    ("lt", gettext_lazy("Lower threshold"), gettext_lazy("Reports when crossed."), "any"),
    ("st", gettext_lazy("Step"), gettext_lazy("Reports a change of at least this size."), "any"),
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


tab_url = endpoint_url
UPDATES_ORDER = Ordering(
    "updates", (SortKey("timestamp_created", descending=True), SortKey("id", descending=True))
)


# --- Values ---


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
    name: str = ""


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
        path = str(LwM2MPath(rt.object_id, row.instance_id, rt.resource_id, instance))
        key = (rt.object_id, row.instance_id)
        group = groups.setdefault(
            key, ValueGroup(f"/{key[0]}/{key[1]}", rt.object_id, [], rt.object_name)
        )
        group.rows.append(
            LatestRow(
                name=rt.name if instance is None else f"{rt.name} [{instance}]",
                path=path,
                value=display_value(row),
                updated=row.timestamp_created,
                history_url=f"{history}?{urlencode({'view': 'history', 'path': path})}",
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


def _pending_callout(endpoint, count: int, wait, label: str = "") -> Callout:
    url = f"{tab_url(endpoint.endpoint, 'operations')}?status=pending"
    label = label or _("View pending")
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
            "%(count)s operation waits until the endpoint is online",
            "%(count)s operations wait until the endpoint is online",
            count,
        )
        return Callout(
            states.Tone.UNKNOWN,
            "hourglass",
            title % {"count": count},
            _("The endpoint is offline. Pending operations are sent when it registers."),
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


def _lwm2m(request, endpoint, detail) -> dict:
    principal = Principal.for_user(request.user)
    url = tab_url(endpoint.endpoint, "lwm2m")
    context = {
        "current_url": url,
        "history_view_url": f"{url}?view=history",
        "operations_url": f"{tab_url(endpoint.endpoint, 'operations')}?status=pending",
    }
    if request.GET.get("view") != "history":
        params = request.POST if request.method == "POST" else request.GET
        q = (params.get("q") or "").strip()
        return {
            **context,
            "view": "current",
            "q": q,
            "firmware_url": tab_url(endpoint.endpoint, "firmware"),
            "read_hint": READ_HINT,
            "values": current_values(principal, endpoint, q, url),
        }
    path = (request.GET.get("path") or "").strip()
    period = Period.for_request(request)
    path_error = ""
    try:
        rows = services.resource_history(principal, endpoint.endpoint, path=path or None)
    except services.InvalidRequest:
        path_error = _("Enter an LwM2M path such as /3, /3/0, or /3/0/1.")
        rows = Resource.objects.none()
    rows = period.filter(rows, "timestamp_created")
    page = cursor_list(request, Listing(rows, services.HISTORY_ORDER))
    history = [
        {
            "path": services.resource_path(row),
            "name": (
                f"{row.resource_type.name} [{row.resource_instance_id}]"
                if row.resource_instance_id >= 0
                else row.resource_type.name
            ),
            "data_type": row.resource_type.data_type,
            "value": display_value(row),
            "time": row.timestamp_created,
        }
        for row in page.items
    ]
    for row in history:
        row["filter_url"] = query_url(request, path=row["path"])
    return {
        **context,
        "view": "history",
        "path": path,
        "path_error": path_error,
        "period": period,
        "page": page,
        "history": history,
        "chart": _history_chart(rows, path, period) if history and not path_error else None,
        "zoom_out_url": _zoom_out_url(request, period),
        "filtered": bool(path or period.key),
        "reset_url": f"{url}?view=history",
    }


def _history_chart(rows, path: str, period: Period):
    end = period.end or (timezone.now() if period.start else None)
    return history_chart(rows, path, period.start, end, zoom=f"#{HISTORY_FILTER_ID}")


def _zoom_out_url(request, period: Period) -> str:
    """The custom period three times as wide around its middle, ending at the latest now."""
    if period.key != CUSTOM_PERIOD or not (period.start and period.end) or period.error:
        return ""
    now = timezone.now()
    span = max(period.end - period.start, timedelta(minutes=1))
    start, end = period.start - span, min(now, period.end + span)
    return query_url(
        request,
        period=CUSTOM_PERIOD,
        start=None,
        cursor=None,
        **{"from": start.isoformat(timespec="seconds"), "to": end.isoformat(timespec="seconds")},
    )


def _operations(request, endpoint, detail) -> dict:
    wait = detail["wait"]
    ops = operation_list(
        request,
        Principal.for_user(request.user),
        endpoints=Endpoint.objects.filter(pk=endpoint.pk),
        wait_for=lambda operation: wait,
    )
    count = detail["pending_count"]
    callout = None
    if count and ops.query.status != "pending":
        callout = _pending_callout(endpoint, count, wait, _("Show pending"))
    return {"ops": ops, "callout": callout}


def _firmware(request, endpoint, detail) -> dict:
    principal = Principal.for_user(request.user)
    updates = services.list_updates(principal, endpoint.endpoint).select_related(*OPERATIONS)
    active = updates.filter(status__in=FirmwareUpdate.ACTIVE_STATUSES).first()
    newest = detail["update"]
    failed = newest if newest and newest.status == FirmwareUpdate.Status.FAILED else None
    page = cursor_list(
        request, Listing(updates.exclude(status__in=FirmwareUpdate.ACTIVE_STATUSES), UPDATES_ORDER)
    )
    reports = services.update_reports(principal, [*page.items, *([active] if active else [])])
    images = services.list_firmware(principal)
    return {
        "active": active,
        "active_timeline": timeline(active, reports[active.pk]) if active else None,
        "active_state": STATE_LABELS.get(active.state, "") if active else "",
        "active_result": RESULT_LABELS.get(active.result, "") if active else "",
        "failed": failed,
        "page": page,
        "update_rows": update_rows(page.items, reports, failed.pk if failed else None),
        "newest_image": images[0].version if images else "",
        "newest_installed": bool(images)
        and normalize_version(images[0].version) == normalize_version(endpoint.firmware_version),
        "cancel_url": reverse("fleet:update-cancel"),
    }


def _observe_fields(values=None, errors=None) -> list[dict]:
    return [
        {
            "name": name,
            "label": label,
            "hint": hint,
            "step": step,
            "value": (values or {}).get(name, ""),
            "error": (errors or {}).get(name, ""),
        }
        for name, label, hint, step in OBSERVE_FIELDS
    ]


def _observations(request, endpoint, detail) -> dict:
    rows = services.list_observations(Principal.for_user(request.user), endpoint.endpoint)
    return {
        "observations": [
            (row, [f"{key}={value}" for key, value in row.attributes.items() if value is not None])
            for row in rows
        ],
        "observe_fields": _observe_fields(),
    }


TAB_CONTEXT = {
    "overview": _overview,
    "lwm2m": _lwm2m,
    "operations": _operations,
    "observations": _observations,
    "firmware": _firmware,
    **dict.fromkeys(PLACEHOLDERS, _placeholder),
}


def _render_tab(request, name: str, tab: str, extra: dict | None = None, status: int = 200):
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
    wait = states.wait_for(ep.fleet_state)
    busy = update is not None and update.is_active
    detail = {
        "now": now,
        "endpoint": ep,
        "tab": current,
        "update": update,
        "pending_count": pending_count,
        "wait": wait,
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
        "live_url": site_live_url(ep.site_id, *current.topics),
        "refresh_url": request.get_full_path(),
        "start": (
            start_dialog(
                principal,
                next_url=tab_url(ep.endpoint, "firmware"),
                endpoint=ep,
                busy=busy,
                wait=wait,
            )
            if capabilities(request).can_write
            else None
        ),
    }
    if build := TAB_CONTEXT.get(current.key):
        detail.update(build(request, ep, detail))
    detail.update(extra or {})
    return render(request, current.template, detail, status=status)


@fleet_access_required
def endpoint(request, name, tab="overview"):
    return _render_tab(request, name, tab)


def _queued_text(wait, now: str, wakeup: str, registration: str) -> str:
    if wait == states.Wait.WAKEUP:
        return wakeup
    if wait == states.Wait.REGISTRATION:
        return registration
    return now


def _writable_endpoint(request, name):
    """The endpoint for a write action; raises PermissionDenied or services.NotFound."""
    if not capabilities(request).can_write:
        raise PermissionDenied
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request, Capability.OPERATE)
    return principal, services.get_fleet_endpoint(principal, name, scope=scope)


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def endpoint_reboot(request, name):
    """Queue Execute /3/0/4 (Operator and up, in a single site), then return to the tab."""
    tab = request.POST.get("tab", "")
    try:
        principal, ep = _writable_endpoint(request, name)
        services.queue_execute(principal, ep.endpoint, REBOOT_PATH)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest:
        messages.error(request, _("The reboot could not be queued: resource /3/0/4 is unknown."))
    else:
        text = _queued_text(
            states.wait_for(ep.fleet_state),
            _("Reboot of %(name)s queued. It is sent to the endpoint now."),
            _("Reboot of %(name)s queued. It is sent at the next wake-up."),
            _("Reboot of %(name)s queued. It is sent when the endpoint registers."),
        )
        messages.success(request, text % {"name": ep.endpoint})
    return redirect(tab_url(name, tab if tab in TAB_BY_KEY else "overview"))


def _lwm2m_return(name: str, q: str) -> str:
    url = tab_url(name, "lwm2m")
    return f"{url}?{urlencode({'q': q})}" if q else url


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def endpoint_write(request, name):
    """Queue a write from the LwM2M tab; a rejected value reopens the dialog with the input."""
    path = request.POST.get("path", "")
    value = request.POST.get("value", "")
    q = request.POST.get("q", "")
    try:
        principal, ep = _writable_endpoint(request, name)
        if is_firmware_path(path):
            raise services.InvalidRequest({"firmware": "Object 5 is written by firmware updates."})
        services.queue_write(principal, ep.endpoint, path, value)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest as exc:
        form = write_form(ep, path, value, exc.errors)
        return _render_tab(
            request,
            name,
            "lwm2m",
            {"write": form, "refresh_url": _lwm2m_return(name, q)},
            status=400,
        )
    text = _queued_text(
        states.wait_for(ep.fleet_state),
        _("Write of %(path)s queued. It is sent to the endpoint now."),
        _("Write of %(path)s queued. It is sent at the next wake-up."),
        _("Write of %(path)s queued. It is sent when the endpoint registers."),
    )
    messages.success(request, text % {"path": path})
    return redirect(_lwm2m_return(name, q))


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def endpoint_execute(request, name):
    """Queue an execute from the LwM2M tab."""
    path = request.POST.get("path", "")
    q = request.POST.get("q", "")
    try:
        principal, ep = _writable_endpoint(request, name)
        if is_firmware_path(path):
            raise services.InvalidRequest({"firmware": "Object 5 is executed by firmware updates."})
        services.queue_execute(principal, ep.endpoint, path)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest as exc:
        if "firmware" in exc.errors:
            messages.error(request, FIRMWARE_ERROR)
        else:
            messages.error(request, _("%(path)s cannot be executed.") % {"path": path})
    else:
        text = _queued_text(
            states.wait_for(ep.fleet_state),
            _("Execute of %(path)s queued. It is sent to the endpoint now."),
            _("Execute of %(path)s queued. It is sent at the next wake-up."),
            _("Execute of %(path)s queued. It is sent when the endpoint registers."),
        )
        messages.success(request, text % {"path": path})
    return redirect(_lwm2m_return(name, q))


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def endpoint_read(request, name):
    """Queue a read from the LwM2M tab; a rejected path opens the dialog with the input."""
    path = request.POST.get("path", "").strip()
    q = request.POST.get("q", "")
    try:
        principal, ep = _writable_endpoint(request, name)
        operation = services.queue_read(principal, ep.endpoint, path)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest as exc:
        extra = {
            "read": {"path": path, "error": exc.errors["path"]},
            "refresh_url": _lwm2m_return(name, q),
        }
        return _render_tab(request, name, "lwm2m", extra, status=400)
    text = _queued_text(
        states.wait_for(ep.fleet_state),
        _("Read of %(path)s queued. It is sent to the endpoint now."),
        _("Read of %(path)s queued. It is sent at the next wake-up."),
        _("Read of %(path)s queued. It is sent when the endpoint registers."),
    )
    messages.success(request, text % {"path": services.operation_path(operation)})
    return redirect(_lwm2m_return(name, q))


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def observation_create(request, name):
    """Observe a path; a rejected request reopens the dialog with the input."""
    values = {field: request.POST.get(field, "").strip() for field, *_rest in OBSERVE_FIELDS}
    try:
        principal, ep = _writable_endpoint(request, name)
        services.create_observation(
            principal, ep.endpoint, **{field: value or None for field, value in values.items()}
        )
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.InvalidRequest as exc:
        extra = {
            "observe_fields": _observe_fields(values, exc.errors),
            "observe_rejected": True,
            "refresh_url": tab_url(name, "observations"),
        }
        return _render_tab(request, name, "observations", extra, status=400)
    text = _queued_text(
        states.wait_for(ep.fleet_state),
        _("Observation of %(path)s requested."),
        _("Observation of %(path)s starts at the next wake-up."),
        _("Observation of %(path)s starts when the endpoint registers."),
    )
    messages.success(request, text % {"path": values["path"]})
    return redirect(tab_url(name, "observations"))


@require_POST
@fleet_role_required(SiteMembership.Role.OPERATOR)
def observation_cancel(request, name):
    """Cancel an observation; one that is already gone counts as cancelled."""
    try:
        principal, ep = _writable_endpoint(request, name)
    except services.NotFound:
        return render(request, "fleet/endpoint/missing.html", status=404)
    try:
        services.cancel_observation(principal, ep.endpoint, request.POST.get("observation", ""))
    except services.PermissionDenied as exc:
        raise PermissionDenied from exc
    except services.NotFound:
        pass
    messages.success(request, _("Observation cancelled."))
    return redirect(tab_url(name, "observations"))
