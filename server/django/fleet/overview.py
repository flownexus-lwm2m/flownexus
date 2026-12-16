#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Overview widget registry and view data (P-004 step 3.5).

Every entry names its template, size, event topics (all through the throttled
``summary`` topic), and a data function on the service layer; placeholders carry text only.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.urls import reverse
from django.utils.formats import date_format, number_format
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from sensordata import insights, services
from sensordata.models import FirmwareUpdate
from sensordata.services import Principal
from sensordata.versions import version_key
from ui import states
from ui.formatting import percent
from ui.listing import PERIODS
from ui.views import ALL_SITES_KEY

from . import metrics
from .endpoints import endpoint_url, fleet_states

SIZES = {
    "S": "g-col-12 g-col-md-6 g-col-xl-3",
    "M": "g-col-12 g-col-xl-6",
}
FIRMWARE_SHOWN = 4
AREA_WIDTH, AREA_HEIGHT = 600, 160
# Bucket width per range of the area charts; None keeps every snapshot.
TREND_RANGES = {
    "1h": None,
    "4h": None,
    "24h": None,
    "7d": timedelta(hours=1),
    "30d": timedelta(hours=4),
}
TREND_RANGE_DEFAULT = "24h"
TREND_RANGE_LABELS = {
    "1h": gettext_lazy("1 h"),
    "4h": gettext_lazy("4 h"),
    "24h": gettext_lazy("24 h"),
    "7d": gettext_lazy("7 d"),
    "30d": gettext_lazy("30 d"),
}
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


def _live_url(request, **params: str | None) -> str:
    """The Overview URL with the current query changed by params; None drops a parameter."""
    merged = {**request.GET.dict(), **params}
    query = urlencode({key: value for key, value in merged.items() if value is not None})
    return f"{reverse('fleet:index')}?{query}" if query else reverse("fleet:index")


def _scope_label(request) -> str:
    if request.current_site_key == ALL_SITES_KEY:
        return _("all sites")
    return _("this site")


def _firmware_groups(versions: list[str]) -> tuple[list[str], list[str]]:
    """Split versions (newest first) into the ones shown on their own and the rest as Other."""
    if len(versions) - FIRMWARE_SHOWN >= 2:
        return versions[:FIRMWARE_SHOWN], versions[FIRMWARE_SHOWN:]
    return versions[: FIRMWARE_SHOWN + 1], []


@dataclass(frozen=True)
class Bucket:
    """One version group of the firmware charts, with its count once counted()."""

    versions: tuple[str, ...]
    label: Any
    fill: int = 5
    hatch: bool = False
    code: bool = False
    newest: bool = False
    hint: str = ""
    title: str = ""
    href: str = ""
    count: int = 0
    pct: str = ""
    width: str = "0"

    def counted(self, counts: dict[str, int], total: int) -> Bucket:
        count = sum(counts.get(version, 0) for version in self.versions)
        return replace(self, count=count, **_share(count, total))


def _firmware_legend(versions: list[str], not_reported: bool) -> list[Bucket]:
    """The buckets of the firmware charts, newest first: versions, Other, Not reported."""
    keep, rest = _firmware_groups(versions)
    endpoints_url = reverse("fleet:endpoints")
    buckets = [
        Bucket(
            (version,),
            version,
            fill=min(index + 1, 5),
            code=True,
            newest=index == 0,
            href=f"{endpoints_url}?{urlencode({'fw': version})}",
        )
        for index, version in enumerate(keep)
    ]
    if rest:
        hint = ngettext("%(count)s older version", "%(count)s older versions", len(rest))
        buckets.append(
            Bucket(tuple(rest), _("Other"), hint=hint % {"count": len(rest)}, title=", ".join(rest))
        )
    if not_reported:
        href = f"{endpoints_url}?{urlencode({'fw': services.NOT_REPORTED})}"
        buckets.append(Bucket(("",), _("Not reported"), fill=0, hatch=True, href=href))
    return buckets


def _share(count: int, total: int) -> dict[str, str]:
    return {"pct": percent(count, total), "width": f"{100 * count / total:.2f}" if total else "0"}


def _day_label(day) -> str:
    return _("Today") if day.partial else date_format(day.day, "D")


@dataclass(frozen=True)
class Layer:
    """One stacked area: the sum of the counts under keys, as a share of the sample total."""

    keys: tuple[str, ...]
    label: Any
    css: str
    hatch: bool = False


def _area_chart(layers: list[Layer], samples, start, end, step) -> dict[str, Any]:
    """SVG polygons of stacked areas, first layer at the bottom.

    samples are (time, counts, total) tuples. A missing sample (gap > 2 steps or no
    endpoints) splits the areas into runs.
    """
    span = (end - start).total_seconds()

    def x(when) -> float:
        return AREA_WIDTH * max(0.0, (when - start).total_seconds()) / span

    runs: list[list] = []
    previous = None
    for sample in samples:
        if not sample[2]:
            previous = None
            continue
        if previous is None or sample[0] - previous > 2 * step:
            runs.append([])
        runs[-1].append(sample)
        previous = sample[0]
    polygons: list[list[str]] = [[] for _layer in layers]
    for run in runs:
        edges = [(x(at), counts, total) for at, counts, total in run]
        if len(edges) == 1:
            half = AREA_WIDTH * step.total_seconds() / span / 2
            at_x, counts, total = edges[0]
            edges = [
                (max(0.0, at_x - half), counts, total),
                (min(AREA_WIDTH, at_x + half), counts, total),
            ]
        tops: list[list[tuple[float, float]]] = [[] for _layer in layers]
        bottoms: list[list[tuple[float, float]]] = [[] for _layer in layers]
        for at_x, counts, total in edges:
            share = 0.0
            for index, layer in enumerate(layers):
                bottoms[index].append((at_x, AREA_HEIGHT * (1 - share)))
                share += sum(counts.get(key, 0) for key in layer.keys) / total
                tops[index].append((at_x, AREA_HEIGHT * (1 - share)))
        for index in range(len(layers)):
            if tops[index] == bottoms[index]:
                continue
            outline = tops[index] + bottoms[index][::-1]
            polygons[index].append(" ".join(f"{px:.1f},{py:.1f}" for px, py in outline))
    return {
        "viewbox": f"0 0 {AREA_WIDTH} {AREA_HEIGHT}",
        "height": AREA_HEIGHT,
        "start": start,
        "end": end,
        "hatch": any(layer.hatch for layer in layers),
        "layers": [
            {"layer": layer, "polygons": shapes}
            for layer, shapes in zip(layers, polygons, strict=True)
            if shapes
        ],
    }


def _latest(samples) -> tuple[dict[str, int], int]:
    """counts and total of the newest sample with endpoints."""
    _at, counts, total = next(sample for sample in reversed(samples) if sample[2])
    return counts, total


def _trend_range(request, param: str, **link_params: str):
    """The selected range key, its bucket width, and the links of the range selector."""
    key = request.GET.get(param)
    key = key if key in TREND_RANGES else TREND_RANGE_DEFAULT
    step = TREND_RANGES[key] or timedelta(seconds=settings.FLEET_SNAPSHOT_SECONDS)
    links = [
        {
            "label": label,
            "active": option == key,
            "url": _live_url(request, **link_params, **{param: option}),
        }
        for option, label in TREND_RANGE_LABELS.items()
    ]
    return key, step, links


def _firmware_trend(request, principal: Principal, scope, now) -> dict[str, Any]:
    key, step, ranges = _trend_range(request, "fwrange", fwview="trend")
    series = insights.firmware_version_series(
        principal, scope=scope, start=now - PERIODS[key], now=now, step=step
    )
    if series.empty:
        return {"empty": True, "ranges": ranges}
    seen = {version for sample in series.samples for version in sample.counts}
    versions = sorted((v for v in seen if v), key=version_key, reverse=True)
    legend = _firmware_legend(versions, "" in seen)

    def describe(counts, total) -> str:
        parts = (bucket.counted(counts, total) for bucket in legend)
        return ", ".join(f"{part.label} {part.pct}" for part in parts if part.count)

    layers = [
        Layer(b.versions, b.label, "fnx-area-hatch" if b.hatch else f"fnx-area-{b.fill}", b.hatch)
        for b in reversed(legend)
    ]
    samples = [(s.at, s.counts, sum(s.counts.values())) for s in series.samples]
    chart = _area_chart(layers, samples, series.start, series.end, step)
    chart["aria"] = _("Share of endpoints per firmware version; latest sample: %(latest)s") % {
        "latest": describe(*_latest(samples))
    }
    return {"empty": False, "ranges": ranges, "legend": legend, "chart": chart}


def _firmware_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    data = insights.firmware_versions(principal, scope=scope)
    total = data.total
    counts = {**dict(data.versions), "": data.not_reported}
    legend = _firmware_legend([version for version, _n in data.versions], bool(data.not_reported))
    buckets = [bucket.counted(counts, total) for bucket in legend]
    subtitle = ngettext(
        "Reported in 3/0/3 by %(count)s endpoint in %(scope)s",
        "Reported in 3/0/3 by %(count)s endpoints in %(scope)s",
        total,
    ) % {"count": _num(total), "scope": _scope_label(request)}
    view = "trend" if request.GET.get("fwview") == "trend" else "current"
    return {
        "subtitle": subtitle,
        "buckets": buckets,
        "segments": [bucket for bucket in buckets if bucket.count],
        "total": total,
        "aria": ", ".join(f"{bucket.label}: {bucket.count}" for bucket in buckets),
        "view": view,
        "trend": _firmware_trend(request, principal, scope, now) if view == "trend" else None,
        "current_url": _live_url(request, fwview=None),
        "trend_url": _live_url(request, fwview="trend"),
    }


def _metrics_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    rows = []
    for summary in metrics.fleet_metrics(principal, scope=scope):
        total = sum(count for _label, count in summary.buckets)
        rows.append(
            {
                "key": summary.metric.key,
                "label": summary.metric.label,
                "count": ngettext("%(count)s endpoint", "%(count)s endpoints", summary.count)
                % {"count": _num(summary.count)},
                "stats": summary.stats,
                "distribution": summary.metric.aggregation == metrics.DISTRIBUTION,
                "buckets": [
                    {
                        "label": label,
                        "count": count,
                        "fill": min(index + 1, 5),
                        **_share(count, total),
                    }
                    for index, (label, count) in enumerate(summary.buckets)
                ],
            }
        )
    return {
        "subtitle": _("Latest value per endpoint in %(scope)s") % {"scope": _scope_label(request)},
        "metrics": rows,
    }


def _online_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    key, step, ranges = _trend_range(request, "onrange")
    series = insights.online_rate_series(
        principal, scope=scope, start=now - PERIODS[key], now=now, step=step
    )

    def describe(counts, total) -> str:
        return _("%(rate)s reachable (%(online)s online, %(sleeping)s sleeping)") % {
            "rate": percent(counts["online"] + counts["sleeping"], total),
            "online": percent(counts["online"], total),
            "sleeping": percent(counts["sleeping"], total),
        }

    layers = [
        Layer(("online",), _("Online"), "fnx-area-ok"),
        Layer(("sleeping",), _("Sleeping"), "fnx-area-sleeping"),
    ]
    samples = [(s.at, {"online": s.online, "sleeping": s.sleeping}, s.total) for s in series]
    chart = None
    if any(total for _at, _counts, total in samples):
        chart = _area_chart(layers, samples, now - PERIODS[key], now, step)
        chart["aria"] = _("Reachable endpoints; latest sample: %(latest)s") % {
            "latest": describe(*_latest(samples))
        }
    return {
        "subtitle": _("Online + sleeping endpoints over time"),
        "ranges": ranges,
        "chart": chart,
        "legend": [
            {"tone": "ok", "label": _("Online")},
            {"tone": "sleeping", "label": _("Sleeping")},
        ],
    }


def _telemetry_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    data = insights.telemetry_activity(principal, scope=scope, now=now)
    maximum = max((day.count for day in data.days), default=0) or 1
    days = []
    for day in data.days:
        label = _day_label(day)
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
        "fleet/overview/online_rate.html",
        builder=_online_widget,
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
        "fleet/overview/metrics.html",
        builder=_metrics_widget,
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
