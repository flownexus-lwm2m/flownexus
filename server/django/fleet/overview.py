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
from django.utils.formats import number_format
from django.utils.http import urlencode
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from sensordata import insights, services
from sensordata.models import FirmwareUpdate
from sensordata.services import Principal
from sensordata.versions import version_key
from ui import states
from ui.charts import LINE, STACK, ZOOM_LOCAL, Chart, Series, epoch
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
# Bucket width and label per range of the area charts; None keeps every snapshot.
TREND_RANGES = {
    "1h": (None, gettext_lazy("1 h")),
    "4h": (None, gettext_lazy("4 h")),
    "24h": (None, gettext_lazy("24 h")),
    "7d": (timedelta(hours=1), gettext_lazy("7 d")),
    "30d": (timedelta(hours=4), gettext_lazy("30 d")),
}
TREND_RANGE_DEFAULT = "24h"
# Bucket width of the telemetry rate per range: raw values up to 24 h, the hourly aggregate after.
TELEMETRY_STEPS = {
    "1h": timedelta(minutes=1),
    "4h": timedelta(minutes=1),
    "24h": timedelta(minutes=5),
    "7d": timedelta(hours=1),
    "30d": timedelta(hours=1),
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


@dataclass(frozen=True)
class Layer:
    """One stacked area: the sum of the counts under keys, as a share of the sample total."""

    keys: tuple[str, ...]
    label: Any
    css: str
    color: str
    hatch: bool = False


def _area_chart(layers: list[Layer], samples, start, end, step, aria, key) -> Chart | None:
    """Stacked shares in percent, first layer at the bottom; None without data.

    A missing sample (gap > 2 steps or no endpoints) breaks the areas; a lone sample is
    widened to one step. The window ends at the newest sample unless that is stale, so a
    stopped snapshot task shows as a gap.
    """
    present = [sample for sample in samples if sample.total]
    if not present:
        return None
    newest = present[-1].at
    if end - 2 * step < newest < end:
        start, end = start - (end - newest), newest
    half = step / 2
    times: list[float] = []
    rows: list[list[float | None]] = []
    previous = None
    for index, sample in enumerate(present):
        lone_before = previous is None or sample.at - previous > 2 * step
        following = present[index + 1].at if index + 1 < len(present) else None
        lone_after = following is None or following - sample.at > 2 * step
        if lone_before and times:
            times.append(epoch(previous + (sample.at - previous) / 2))
            rows.append([None] * len(layers))
        shares = [
            100 * sum(sample.counts.get(k, 0) for k in layer.keys) / sample.total
            for layer in layers
        ]
        moments = [sample.at]
        if lone_before and lone_after:
            moments = [max(start, sample.at - half), min(end, sample.at + half)]
        for moment in moments:
            times.append(epoch(moment))
            rows.append(shares)
        previous = sample.at
    return Chart(
        kind=STACK,
        x=times,
        series=[
            Series(str(layer.label), [row[i] for row in rows], color=layer.color, hatch=layer.hatch)
            for i, layer in enumerate(layers)
        ],
        label=str(aria),
        unit="%",
        decimals=0,
        x_range=(epoch(start), epoch(end)),
        zoom=ZOOM_LOCAL,
        key=key,
    )


def _trend_range(request, param: str, steps=None, **link_params: str):
    """The start and bucket width of the selected range, and the links of the range selector."""
    key = request.GET.get(param)
    key = key if key in TREND_RANGES else TREND_RANGE_DEFAULT
    step = (steps or {}).get(key) or TREND_RANGES[key][0]
    step = step or timedelta(seconds=settings.FLEET_SNAPSHOT_SECONDS)
    links = [
        {
            "label": label,
            "active": option == key,
            "url": _live_url(request, **link_params, **{param: option}),
        }
        for option, (_width, label) in TREND_RANGES.items()
    ]
    return PERIODS[key], step, links


def _firmware_trend(request, principal: Principal, scope, now) -> dict[str, Any]:
    period, step, ranges = _trend_range(request, "fwrange", fwview="trend")
    start = now - period
    samples = insights.firmware_version_series(
        principal, scope=scope, start=start, now=now, step=step
    )
    seen = {version for sample in samples for version in sample.counts}
    versions = sorted((v for v in seen if v), key=version_key, reverse=True)
    legend = _firmware_legend(versions, "" in seen)
    layers = [
        Layer(
            b.versions,
            b.label,
            f"fnx-chart-fill-{'hatch' if b.hatch else b.fill}",
            "--fnx-chart-unknown" if b.hatch else f"--fnx-chart-seq-{b.fill}",
            b.hatch,
        )
        for b in reversed(legend)
    ]
    aria = _("Share of endpoints per firmware version")
    chart = _area_chart(layers, samples, start, now, step, aria, f"firmware:{period}")
    return {"ranges": ranges, "legend": legend, "chart": chart}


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


def _attention_text(metric: metrics.Metric, count: int) -> str:
    direction, limit = metric.threshold
    values = {"count": _num(count), "limit": metrics.number_text(limit, metric.unit)}
    if direction == metrics.BELOW:
        return ngettext("%(count)s below %(limit)s", "%(count)s below %(limit)s", count) % values
    return ngettext("%(count)s above %(limit)s", "%(count)s above %(limit)s", count) % values


def _metrics_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    rows = []
    for summary in metrics.fleet_metrics(principal, scope=scope):
        metric = summary.metric
        row = {
            "key": metric.key,
            "label": metric.label,
            "reporting": _("%(count)s of %(total)s reporting")
            % {"count": _num(summary.count), "total": _num(summary.total)},
            "median": summary.median,
            "top": summary.buckets if metric.aggregation == metrics.TOP_N else [],
        }
        if summary.attention is not None:
            row["attention"] = summary.attention
            row["attention_text"] = _attention_text(metric, summary.attention)
            if summary.attention and isinstance(metric.source, str):
                row["attention_url"] = (
                    f"{reverse('fleet:endpoints')}?{urlencode({'metric': metric.key})}"
                )
        rows.append(row)
    return {
        "subtitle": _("Latest values of the last %(days)s days in %(scope)s")
        % {"days": metrics.STALE_AFTER.days, "scope": _scope_label(request)},
        "metrics": rows,
    }


def _online_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    period, step, ranges = _trend_range(request, "onrange")
    start = now - period
    samples = insights.online_rate_series(principal, scope=scope, start=start, now=now, step=step)
    legend = [
        Layer(("online",), _("Online"), "fnx-rate-ok", "--fnx-status-ok-ui"),
        Layer(("sleeping",), _("Sleeping"), "fnx-rate-sleeping", "--fnx-status-sleeping-ui"),
    ]
    aria = _("Share of online and sleeping endpoints")
    return {
        "subtitle": _("Online + sleeping endpoints over time"),
        "ranges": ranges,
        "chart": _area_chart(legend, samples, start, now, step, aria, f"online:{period}"),
        "legend": legend,
    }


def _per_minute(count: int, seconds: float) -> float:
    return round(60 * count / seconds, 2) if seconds > 0 else 0.0


def _telemetry_widget(request, principal: Principal, scope, all_sites: bool, now) -> dict:
    period, step, ranges = _trend_range(request, "tlrange", TELEMETRY_STEPS)
    data = insights.telemetry_rate(principal, scope=scope, start=now - period, now=now, width=step)
    times, rates = [], []
    for start, count in data.buckets:
        seconds = (min(start + step, now) - start).total_seconds()
        if seconds < min(60, step.total_seconds()):
            continue
        times.append(epoch(start + step / 2) if seconds == step.total_seconds() else epoch(now))
        rates.append(_per_minute(count, seconds))
    current = _per_minute(data.current, insights.CURRENT_WINDOW.total_seconds())
    chart = Chart(
        kind=LINE,
        x=times,
        series=[Series(str(_("Values")), rates)],
        label=_("Stored values per minute, now %(rate)s") % {"rate": number_format(current)},
        unit=str(_("/min")),
        decimals=2,
        x_range=(epoch(now - period), epoch(now)),
        zoom=ZOOM_LOCAL,
        key=f"telemetry:{period}",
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
        "subtitle": _("Values stored per minute"),
        "rate": number_format(current, decimal_pos=1 if current < 10 else 0),
        "headline_label": _(
            "/min in the last 15 min · %(total)s values in this range · "
            "%(recent)s of %(known)s reported in the last 24 h"
        )
        % {"total": _num(data.total), "recent": _num(data.recent), "known": known_phrase},
        "ranges": ranges,
        "chart": chart,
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
    pending = None
    if data.pending:
        pending = {
            "href": f"{operations_url}?status=pending",
            "label": ngettext(
                "%(count)s operation pending",
                "%(count)s operations pending",
                data.pending,
            )
            % {"count": _num(data.pending)},
            "oldest": data.oldest_pending,
        }
    return {
        "subtitle": _("Reads, writes, and executes, last 7 days"),
        "done": data.done,
        "pending": pending,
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
