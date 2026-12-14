#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Overview widget registry and view data (P-004 step 3.5).

The registry replaces the sketch WIDGETS list until P-021's generic metric registry is
built. Every entry names its template, size, event topics (all through the throttled
``summary`` topic), and a data function on the service layer; placeholders carry text only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from django.urls import reverse
from django.utils.formats import date_format, number_format
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from core.middleware import UNASSIGNED_SITE_KEY
from sensordata import insights, services
from sensordata.models import FirmwareUpdate
from sensordata.services import Principal
from ui import states
from ui.formatting import percent
from ui.views import ALL_SITES_KEY

from .endpoints import endpoint_url, fleet_states

SIZES = {
    "S": "g-col-12 g-col-md-6 g-col-xl-3",
    "M": "g-col-12 g-col-xl-6",
}
FIRMWARE_SHOWN = 4
SUMMARY_TOPIC = "summary"


@dataclass(frozen=True)
class Widget:
    id: str
    title: Any
    size: str
    template: str
    builder: Callable[[Any, Principal, Any, bool, Any], dict[str, Any]] | None = None
    placeholder: bool = False
    text: Any = ""
    topics: tuple[str, ...] = (SUMMARY_TOPIC,)


def _num(value: int) -> str:
    return number_format(value, force_grouping=True)


def _live_url(request, **params: str) -> str:
    query = urlencode(params)
    return f"{reverse('fleet:index')}?{query}" if query else reverse("fleet:index")


def _scope_label(request) -> str:
    if request.current_site_key == ALL_SITES_KEY:
        return _("all sites")
    if request.current_site_key == UNASSIGNED_SITE_KEY or not getattr(request, "site", None):
        return _("endpoints without a site")
    return _("this site")


def _firmware_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    data = insights.firmware_versions(principal, scope=scope)
    total = data.total
    versions = data.versions
    keep = versions[:FIRMWARE_SHOWN]
    rest: list[tuple[str, int]] = []
    if len(versions) - FIRMWARE_SHOWN >= 2:
        rest = versions[FIRMWARE_SHOWN:]
    else:
        keep = versions[: FIRMWARE_SHOWN + 1]
    endpoints_url = reverse("fleet:endpoints")
    buckets = []
    for index, (version, count) in enumerate(keep):
        buckets.append(
            {
                "label": version,
                "count": count,
                "pct": percent(count, total),
                "width": f"{100 * count / total:.2f}" if total else "0",
                "fill": min(index + 1, 5),
                "hatch": False,
                "code": True,
                "newest": index == 0,
                "hint": "",
                "title": "",
                "href": f"{endpoints_url}?{urlencode({'fw': version})}",
            }
        )
    if rest:
        count = sum(n for _, n in rest)
        buckets.append(
            {
                "label": _("Other"),
                "count": count,
                "pct": percent(count, total),
                "width": f"{100 * count / total:.2f}" if total else "0",
                "fill": 5,
                "hatch": False,
                "code": False,
                "newest": False,
                "hint": ngettext("%(count)s older version", "%(count)s older versions", len(rest))
                % {"count": len(rest)},
                "title": ", ".join(version for version, _ in rest),
                "href": "",
            }
        )
    if data.not_reported:
        count = data.not_reported
        buckets.append(
            {
                "label": _("Not reported"),
                "count": count,
                "pct": percent(count, total),
                "width": f"{100 * count / total:.2f}" if total else "0",
                "fill": 0,
                "hatch": True,
                "code": False,
                "newest": False,
                "hint": "",
                "title": "",
                "href": f"{endpoints_url}?{urlencode({'fw': services.NOT_REPORTED})}",
            }
        )
    subtitle = ngettext(
        "Reported in 3/0/3 by %(count)s endpoint in %(scope)s",
        "Reported in 3/0/3 by %(count)s endpoints in %(scope)s",
        total,
    ) % {"count": _num(total), "scope": _scope_label(request)}
    view = "trend" if request.GET.get("fwview") == "trend" else "current"
    return {
        "subtitle": subtitle,
        "buckets": buckets,
        "segments": [bucket for bucket in buckets if bucket["count"]],
        "total": total,
        "aria": ", ".join(f"{bucket['label']}: {bucket['count']}" for bucket in buckets),
        "view": view,
        "current_url": _live_url(request),
        "trend_url": _live_url(request, fwview="trend"),
    }


def _telemetry_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    data = insights.telemetry_activity(principal, scope=scope, now=now)
    maximum = max((day.count for day in data.days), default=0) or 1
    days = []
    for day in data.days:
        label = _("Today") if day.partial else date_format(day.day, "D")
        suffix = _(" (so far)") if day.partial else ""
        title = ngettext(
            "%(day)s%(suffix)s: %(count)s reading",
            "%(day)s%(suffix)s: %(count)s readings",
            day.count,
        ) % {
            "day": label,
            "suffix": suffix,
            "count": _num(day.count),
        }
        days.append(
            {
                "label": label,
                "count": day.count,
                "height": f"{100 * day.count / maximum:.2f}",
                "partial": day.partial,
                "title": title,
            }
        )
    known_phrase = ngettext(
        "%(count)s registered endpoint", "%(count)s registered endpoints", data.known
    ) % {"count": _num(data.known)}
    footer = []
    if data.silent:
        footer.append(
            {
                "href": f"{reverse('fleet:endpoints')}?sort=last_seen",
                "label": ngettext(
                    "%(count)s endpoint silent for more than 24 h",
                    "%(count)s endpoints silent for more than 24 h",
                    data.silent,
                )
                % {"count": _num(data.silent)},
            }
        )
    return {
        "subtitle": _("Readings stored per day, last 7 days"),
        "total": _num(data.total),
        "headline_label": _("readings · %(recent)s of %(known)s reported in the last 24 h")
        % {"recent": _num(data.recent), "known": known_phrase},
        "days": days,
        "aria": _("Readings per day: %(counts)s")
        % {"counts": ", ".join(_num(day.count) for day in data.days)},
        "footer": footer,
    }


def _outcomes(parts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "parts": parts,
        "segments": [part for part in parts if part["count"]],
        "aria": ", ".join(f"{part['label']} {part['count']}" for part in parts),
    }


def _updates_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    data = insights.update_health(principal, scope=scope, now=now)
    states_by_endpoint = fleet_states(principal, [update.endpoint_id for update in data.active])
    running = []
    for update in data.active:
        wait = (
            states.wait_for(states_by_endpoint.get(update.endpoint_id))
            if update.status == FirmwareUpdate.Status.PENDING
            else None
        )
        running.append(
            {
                "update": update,
                "wait": wait,
                "endpoint_url": endpoint_url(update.endpoint.endpoint, "firmware"),
                "site": update.endpoint.site.name if all_sites and update.endpoint.site else "",
            }
        )
    outcomes = _outcomes(
        [
            {"label": _("Succeeded"), "count": data.succeeded, "tone": "ok"},
            {"label": _("Failed"), "count": data.failed, "tone": "error"},
        ]
    )
    updates_url = reverse("fleet:firmware-updates")
    footer = []
    if data.failed:
        footer.append(
            {
                "href": f"{updates_url}?status=failed&period=7d",
                "label": _("Failed updates (7 d)"),
            }
        )
    if data.active_count > 3:
        footer.append(
            {
                "href": f"{updates_url}?status=active",
                "label": _("All %(count)s active") % {"count": data.active_count},
            }
        )
    footer.append({"href": updates_url, "label": _("All updates")})
    return {
        "subtitle": _("%(active)s active · %(ok)s succeeded · %(failed)s failed in the last 7 days")
        % {
            "active": data.active_count,
            "ok": data.succeeded,
            "failed": data.failed,
        },
        "finished": data.finished,
        "rate": percent(data.succeeded, data.finished),
        "headline_label": ngettext(
            "success rate of %(count)s finished update",
            "success rate of %(count)s finished updates",
            data.finished,
        )
        % {"count": _num(data.finished)},
        "outcomes": outcomes,
        "running": running,
        "footer": footer,
    }


def _operations_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    data = insights.operations_health(principal, scope=scope, now=now)
    affected = []
    for operation in data.affected:
        affected.append(
            {
                "operation": operation,
                "path": services.operation_path(operation),
                "endpoint_url": endpoint_url(operation.endpoint.endpoint, "operations"),
                "site": operation.endpoint.site.name
                if all_sites and operation.endpoint.site
                else "",
            }
        )
    outcomes = _outcomes(
        [
            {"label": _("Confirmed"), "count": data.confirmed, "tone": "ok"},
            {"label": _("Unconfirmed"), "count": data.unconfirmed, "tone": "unknown"},
            {"label": _("Failed"), "count": data.failed, "tone": "error"},
        ]
    )
    operations_url = reverse("fleet:operations")
    footer = []
    if data.bad_endpoints:
        footer.append(
            {
                "label": ngettext(
                    "%(count)s endpoint has failed or unconfirmed operations",
                    "%(count)s endpoints have failed or unconfirmed operations",
                    data.bad_endpoints,
                )
                % {"count": _num(data.bad_endpoints)}
            }
        )
    if data.failed:
        footer.append(
            {
                "href": f"{operations_url}?status=failed&period=7d",
                "label": _("Failed (7 d)"),
            }
        )
    if data.unconfirmed:
        footer.append(
            {
                "href": f"{operations_url}?status=unconfirmed&period=7d",
                "label": _("Unconfirmed (7 d)"),
            }
        )
    footer.append({"href": operations_url, "label": _("All operations")})
    return {
        "subtitle": _("Writes and executes, last 7 days"),
        "done": data.done,
        "rate": percent(data.confirmed, data.done),
        "headline_label": ngettext(
            "confirmed of %(count)s completed operation",
            "confirmed of %(count)s completed operations",
            data.done,
        )
        % {"count": _num(data.done)},
        "outcomes": outcomes,
        "affected": affected,
        "footer": footer,
    }


WIDGETS = (
    Widget(
        "firmware",
        gettext_lazy("Firmware versions"),
        "M",
        "fleet/overview/firmware.html",
        builder=_firmware_widget,
    ),
    Widget(
        "telemetry",
        gettext_lazy("Telemetry activity"),
        "M",
        "fleet/overview/telemetry.html",
        builder=_telemetry_widget,
    ),
    Widget(
        "updates",
        gettext_lazy("Firmware updates"),
        "M",
        "fleet/overview/updates.html",
        builder=_updates_widget,
    ),
    Widget(
        "operations",
        gettext_lazy("Operations health"),
        "M",
        "fleet/overview/operations.html",
        builder=_operations_widget,
    ),
    Widget(
        "online",
        gettext_lazy("Online rate"),
        "S",
        "fleet/overview/widget.html",
        placeholder=True,
        text=gettext_lazy("Share of reachable endpoints (online + sleeping) over time."),
    ),
    Widget(
        "crashes",
        gettext_lazy("Crash rate"),
        "S",
        "fleet/overview/widget.html",
        placeholder=True,
        text=gettext_lazy(
            "Crashes per endpoint, once endpoints report them (device observability)."
        ),
    ),
    Widget(
        "coredumps",
        gettext_lazy("Coredumps"),
        "S",
        "fleet/overview/widget.html",
        placeholder=True,
        text=gettext_lazy("Uploaded coredumps will be listed here."),
    ),
    Widget(
        "metrics",
        gettext_lazy("Fleet metrics"),
        "S",
        "fleet/overview/widget.html",
        placeholder=True,
        text=gettext_lazy("Distributions and trends of installation-specific metrics."),
    ),
)


def build_widgets(request, principal: Principal, scope, *, now) -> list[dict[str, Any]]:
    """Return the widgets of the current scope with the context their templates render."""
    all_sites = request.current_site_key == ALL_SITES_KEY
    widgets = []
    for widget in WIDGETS:
        data = widget.builder(request, principal, scope, all_sites, now) if widget.builder else {}
        widgets.append(
            {
                "id": widget.id,
                "title": widget.title,
                "template": widget.template,
                "size_class": SIZES[widget.size],
                "placeholder": widget.placeholder,
                "soon": widget.placeholder,
                "text": widget.text,
                "topics": widget.topics,
                "footer": [],
                **data,
            }
        )
    return widgets
