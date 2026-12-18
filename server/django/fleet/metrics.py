#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet metric registry: what the Overview *Fleet metrics* widget aggregates (P-021 phase 2).

Metrics are declared in code: the built-ins below, a fleet_metrics attribute or method on a
CustomerAppConfig, and sources registered with register_source() (for example metrics
discovered from device heartbeats). Values come from the latest value of each endpoint;
path sources ignore values older than STALE_AFTER.
"""

from __future__ import annotations

import statistics
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _

from ui import customer_apps

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from sensordata.models import Endpoint
    from sensordata.services import Principal

DISTRIBUTION = "distribution"
PERCENTILES = "percentiles"
LATEST_STATS = "latest_stats"
TOP_N = "top_n"
AGGREGATIONS = (DISTRIBUTION, PERCENTILES, LATEST_STATS, TOP_N)
NUMERIC_TYPES = ("INTEGER", "UNSIGNED_INTEGER", "FLOAT")
BELOW, ABOVE = "below", "above"
STALE_AFTER = timedelta(days=7)
# Capabilities of sensordata.services; plain strings so customer apps.py can import this module.
READ, OPERATE, ADMIN = "read", "operate", "admin"

ValueSource = Callable[["QuerySet[Endpoint]"], list[Any]]


@dataclass(frozen=True)
class Metric:
    """One fleet metric.

    source is an LwM2M resource path (/obj/inst/res) read from the latest values, or a
    callable that returns one value per endpoint of the endpoints it is given. aggregation
    is one of AGGREGATIONS; top_n also takes strings. buckets are the increasing upper
    bounds of a distribution; values above the last bound get their own bucket. threshold
    (BELOW or ABOVE, limit) marks the values that need attention. The metric uses only the
    endpoints on which the user holds capability.
    """

    key: str
    label: Any
    source: str | ValueSource
    aggregation: str = LATEST_STATS
    unit: str = ""
    buckets: tuple[float, ...] = ()
    top: int = 5
    capability: str = READ
    threshold: tuple[str, float] | None = None

    def __post_init__(self):
        if self.aggregation not in AGGREGATIONS:
            raise ImproperlyConfigured(f"Metric {self.key!r}: unknown aggregation.")
        if self.aggregation == DISTRIBUTION and (
            not self.buckets or list(self.buckets) != sorted(set(self.buckets))
        ):
            raise ImproperlyConfigured(f"Metric {self.key!r}: needs increasing buckets.")
        if self.top < 1:
            raise ImproperlyConfigured(f"Metric {self.key!r}: top must be at least 1.")
        if isinstance(self.source, str) and not _is_resource_path(self.source):
            raise ImproperlyConfigured(f"Metric {self.key!r}: source must be /obj/inst/res.")
        if self.capability not in (READ, OPERATE, ADMIN):
            raise ImproperlyConfigured(f"Metric {self.key!r}: unknown capability.")
        if self.threshold and (
            self.threshold[0] not in (BELOW, ABOVE) or self.aggregation == TOP_N
        ):
            raise ImproperlyConfigured(f"Metric {self.key!r}: threshold needs BELOW or ABOVE.")

    def needs_attention(self, value: float) -> bool:
        if self.threshold is None:
            return False
        direction, limit = self.threshold
        return value < limit if direction == BELOW else value > limit


def _is_resource_path(path: str) -> bool:
    parts = path.strip("/").split("/")
    return len(parts) == 3 and all(part.isascii() and part.isdigit() for part in parts)


BUILTIN = (
    Metric(
        "battery",
        _("Battery level"),
        "/3/0/9",
        DISTRIBUTION,
        unit="%",
        buckets=(20, 40, 60, 80, 100),
        threshold=(BELOW, 20),
    ),
    Metric("signal", _("Signal strength"), "/4/0/2", PERCENTILES, unit="dBm"),
)

_sources: list[Callable[[], Iterable[Metric]]] = []


def register_source(source: Callable[[], Iterable[Metric]]) -> None:
    """Add a callable that returns metrics at request time, such as discovered ones."""
    if source not in _sources:
        _sources.append(source)


def unregister_source(source: Callable[[], Iterable[Metric]]) -> None:
    if source in _sources:
        _sources.remove(source)


def registered() -> list[Metric]:
    """All metrics: built-ins, then customer apps by slug, then registered sources."""
    found = list(BUILTIN)
    for config in customer_apps.installed():
        declared = getattr(config, "fleet_metrics", ())
        found.extend(declared() if callable(declared) else declared)
    for source in _sources:
        found.extend(source())
    keys = [metric.key for metric in found]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    if duplicates:
        raise ImproperlyConfigured(f"Fleet metric keys must be unique: {duplicates}")
    return found


def find(key: str) -> Metric | None:
    return next((metric for metric in registered() if metric.key == key), None)


@dataclass(frozen=True)
class MetricSummary:
    """count endpoints report the metric out of total; attention is None without threshold."""

    metric: Metric
    count: int
    stats: list[tuple[Any, str]] = field(default_factory=list)
    buckets: list[tuple[str, int]] = field(default_factory=list)
    total: int = 0
    median: str = ""
    attention: int | None = None


def _latest_rows(path: str, endpoints: QuerySet[Endpoint], numeric: bool):
    """Fresh latest rows of path and their value field, or None if path has no usable type."""
    from sensordata.models import LatestResource, ResourceType
    from sensordata.services import LwM2MPath

    target = LwM2MPath.parse(path, levels=(3,))
    resource_type = ResourceType.objects.filter(
        object_id=target.object_id, resource_id=target.resource_id
    ).first()
    if resource_type is None or not resource_type.get_value_field():
        return None
    if numeric and resource_type.data_type not in NUMERIC_TYPES:
        return None
    value_field = resource_type.get_value_field()
    rows = LatestResource.objects.filter(
        endpoint__in=endpoints.values("pk"),
        resource_type=resource_type,
        instance_id=target.instance_id,
        resource_instance_id=-1,
        timestamp_created__gte=timezone.now() - STALE_AFTER,
        **{f"{value_field}__isnull": False},
    ).order_by()
    return rows, value_field


def _latest_values(path: str, endpoints: QuerySet[Endpoint], numeric: bool) -> list[Any]:
    found = _latest_rows(path, endpoints, numeric)
    if found is None:
        return []
    rows, value_field = found
    return list(rows.values_list(value_field, flat=True))


def attention_endpoints(
    metric: Metric, principal: Principal, scope: QuerySet[Endpoint]
) -> QuerySet[Endpoint] | None:
    """The endpoints of scope whose fresh value needs attention, for path sources only."""
    from sensordata.services import Capability

    if not metric.threshold or not isinstance(metric.source, str):
        return None
    endpoints = principal.endpoints(Capability(metric.capability)).filter(pk__in=scope.values("pk"))
    found = _latest_rows(metric.source, endpoints, numeric=True)
    if found is None:
        return scope.none()
    rows, value_field = found
    direction, limit = metric.threshold
    lookup = "lt" if direction == BELOW else "gt"
    matching = rows.filter(**{f"{value_field}__{lookup}": limit}).values("endpoint_id")
    return scope.filter(pk__in=matching)


def number_text(value: float, unit: str) -> str:
    if isinstance(value, float):
        value = float(f"{value:.4g}")
        value = int(value) if value.is_integer() else value
    text = number_format(value)
    return f"{text} {unit}".strip()


def _distribution(metric: Metric, values: list[float]) -> list[tuple[str, int]]:
    bounds, unit = metric.buckets, metric.unit
    counts = [0] * (len(bounds) + 1)
    for value in values:
        counts[bisect_left(bounds, value)] += 1
    labels = [
        f"≤ {number_text(bounds[0], unit)}",
        *(f"{low}–{number_text(high, unit)}" for low, high in pairwise(bounds)),
        f"> {number_text(bounds[-1], unit)}",
    ]
    buckets = list(zip(labels, counts, strict=True))
    return buckets if counts[-1] else buckets[:-1]


def summarize(metric: Metric, values: list[Any], total: int = 0) -> MetricSummary:
    total = max(total, len(values))
    if metric.aggregation == TOP_N:
        top = Counter(str(value) for value in values).most_common(metric.top)
        return MetricSummary(metric, len(values), buckets=top, total=total)
    numbers = [float(value) for value in values]
    common = {
        "total": total,
        "median": number_text(statistics.median(numbers), metric.unit),
        "attention": (
            sum(metric.needs_attention(value) for value in numbers) if metric.threshold else None
        ),
    }
    if metric.aggregation == DISTRIBUTION:
        return MetricSummary(
            metric,
            len(numbers),
            stats=[(_("median"), common["median"])],
            buckets=_distribution(metric, numbers),
            **common,
        )
    if metric.aggregation == PERCENTILES:
        if len(numbers) > 1:
            deciles = statistics.quantiles(numbers, n=10, method="inclusive")
            p10, p50, p90 = deciles[0], deciles[4], deciles[8]
        else:
            p10 = p50 = p90 = numbers[0]
        return MetricSummary(
            metric,
            len(numbers),
            stats=[
                ("p10", number_text(p10, metric.unit)),
                ("p50", number_text(p50, metric.unit)),
                ("p90", number_text(p90, metric.unit)),
            ],
            **common,
        )
    return MetricSummary(
        metric,
        len(numbers),
        stats=[
            (_("min"), number_text(min(numbers), metric.unit)),
            (_("mean"), number_text(statistics.fmean(numbers), metric.unit)),
            (_("max"), number_text(max(numbers), metric.unit)),
        ],
        **common,
    )


def fleet_metrics(principal: Principal, *, scope: QuerySet[Endpoint]) -> list[MetricSummary]:
    """Summaries of the registered metrics that have values in the scope, those with the most
    endpoints needing attention first."""
    from sensordata.services import Capability

    summaries = []
    for metric in registered():
        endpoints = principal.endpoints(Capability(metric.capability)).filter(
            pk__in=scope.values("pk")
        )
        if isinstance(metric.source, str):
            values = _latest_values(metric.source, endpoints, metric.aggregation != TOP_N)
        else:
            values = [value for value in metric.source(endpoints) if value is not None]
        if values:
            summaries.append(summarize(metric, values, total=endpoints.count()))
    return sorted(summaries, key=lambda summary: -(summary.attention or 0))
