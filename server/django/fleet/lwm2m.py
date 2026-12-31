#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""LwM2M tab of the endpoint detail: current values grouped by object, and the history chart."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db.models import (
    Aggregate,
    Avg,
    Count,
    DateTimeField,
    F,
    Func,
    Max,
    Min,
    QuerySet,
    Window,
)
from django.db.models import Value as DbValue
from django.db.models.functions import Lag
from django.utils.formats import number_format
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from sensordata import services
from sensordata.models import Endpoint, EndpointOperation, LatestResource, ResourceType
from sensordata.services import LwM2MPath, Principal
from ui.charts import LINE, STEP, Chart, Series, epoch, with_gaps

from .values import Value, display_value, input_value

# A q that looks like an LwM2M path filters by path prefix, anything else by resource name.
PATH_QUERY = re.compile(r"^/?\d+(/\d+){0,3}/?$")
# Object 5 is driven by the firmware update state machine; the tab offers no Write/Execute there.
FIRMWARE_OBJECT = 5
PENDING_STATUSES = (EndpointOperation.Status.QUEUED, EndpointOperation.Status.SENDING)


READ_HINT = _("Object instance or resource, for example /3303/0 or /3303/0/5700.")
FIRMWARE_ERROR = _(
    "Firmware update resources (Object 5) are written by firmware updates, not by hand. "
    "Start or cancel an update on the Firmware tab."
)


def is_firmware_path(path: str) -> bool:
    """True for a valid LwM2M path in Object 5, which only firmware updates may change."""
    try:
        return LwM2MPath.parse(path).object_id == FIRMWARE_OBJECT
    except services.InvalidRequest:
        return False


def path_ids(path: str) -> tuple[int, ...]:
    return tuple(int(part) for part in path.strip("/").split("/") if part)


def path_matches(path: str, prefix: str) -> bool:
    """/3 matches /3 and /3/*, not /30; /3/0/1 does not match /3/0/13."""
    prefix_ids = path_ids(prefix)
    return path_ids(path)[: len(prefix_ids)] == prefix_ids


@dataclass(frozen=True)
class WriteForm:
    """The Write dialog after a rejected value: rendered open with the input and the error."""

    path: str
    name: str
    data_type: str
    value: str
    current: Value
    error: str


VALUE_ERRORS = {
    ResourceType.INTEGER: _("Enter a whole number."),
    ResourceType.UNSIGNED_INTEGER: _("Enter a whole number."),
    ResourceType.TIME: _("Enter a whole number (Unix time in seconds)."),
    ResourceType.FLOAT: _("Enter a number."),
    ResourceType.BOOLEAN: _("Choose true or false."),
    ResourceType.OPAQUE: _("Enter pairs of hex digits, for example 0a1b2c."),
}


def write_form(endpoint: Endpoint, path: str, value: str, errors: dict[str, str]) -> WriteForm:
    resource_type = latest = None
    try:
        target = LwM2MPath.parse(path, levels=(3,))
    except services.InvalidRequest:
        target = None
    if target is not None:
        resource_type = ResourceType.objects.filter(
            object_id=target.object_id, resource_id=target.resource_id
        ).first()
        latest = (
            LatestResource.objects.filter(
                endpoint=endpoint,
                resource_type=resource_type,
                instance_id=target.instance_id,
                resource_instance_id=-1,
            )
            .select_related("resource_type")
            .first()
            if resource_type
            else None
        )
    data_type = resource_type.data_type if resource_type else ""
    if "firmware" in errors:
        error = FIRMWARE_ERROR
    elif "value" in errors:
        error = VALUE_ERRORS.get(data_type, _("Enter a valid value."))
    else:
        error = _("This resource cannot be written.")
    return WriteForm(
        path=path,
        name=resource_type.name if resource_type else path,
        data_type=data_type,
        value=value,
        current=display_value(latest) if latest else Value(),
        error=error,
    )


@dataclass(frozen=True)
class ResourceRow:
    path: str
    name: str
    data_type: str
    value: Value
    updated: datetime | None
    history_url: str
    writable: bool
    executable: bool
    actions: bool
    current: str
    pending: EndpointOperation | None
    read_path: str = ""


@dataclass
class InstanceGroup:
    path: str
    instance_id: int
    readable: bool = False
    pending: EndpointOperation | None = None
    rows: list[ResourceRow] = field(default_factory=list)


@dataclass
class ObjectGroup:
    object_id: int
    name: str = ""
    instances: list[InstanceGroup] = field(default_factory=list)

    @property
    def path(self) -> str:
        return f"/{self.object_id}"

    @property
    def firmware(self) -> bool:
        return self.object_id == FIRMWARE_OBJECT

    @property
    def resource_count(self) -> int:
        return sum(len(instance.rows) for instance in self.instances)


@dataclass(frozen=True)
class CurrentValues:
    groups: list[ObjectGroup]
    total: int
    shown: int


def _matches(row: ResourceRow, q: str) -> bool:
    if not q:
        return True
    if PATH_QUERY.match(q):
        return path_matches(row.path, q)
    return q.lower() in row.name.lower()


def current_values(principal: Principal, endpoint: Endpoint, q: str, history_url: str):
    """Latest value of each resource plus the executable resources of reported instances.

    Writes target resources (three levels), so resource instances are not writable. A Read of a
    resource instance reads its whole resource.
    """
    latest = list(services.latest_values(principal, endpoint.endpoint))
    pending = {}
    operations = (
        EndpointOperation.objects.filter(endpoint=endpoint, status__in=PENDING_STATUSES)
        .select_related("resource_type")
        .order_by("id")
    )
    for operation in operations:
        pending[services.operation_path(operation)] = operation
    instances = sorted({(row.resource_type.object_id, row.instance_id) for row in latest})
    readable = {row.resource_type.object_id for row in latest if row.resource_type.readable}
    executable = ResourceType.objects.filter(
        object_id__in={object_id for object_id, _ in instances}, operations="E"
    ).order_by("object_id", "resource_id")
    entries = [
        (row.resource_type, row.instance_id, row.resource_instance_id, row) for row in latest
    ]
    reported = {(rt.object_id, inst, rt.resource_id) for rt, inst, _, _ in entries}
    for rt in executable:
        for object_id, instance_id in instances:
            key = (object_id, instance_id, rt.resource_id)
            if object_id == rt.object_id and key not in reported:
                entries.append((rt, instance_id, -1, None))
    entries.sort(key=lambda e: (e[0].object_id, e[1], e[0].resource_id, e[2]))

    groups: dict[int, ObjectGroup] = {}
    total = shown = 0
    for rt, instance_id, resource_instance, row in entries:
        multi = resource_instance >= 0
        resource = LwM2MPath(rt.object_id, instance_id, rt.resource_id)
        target = LwM2MPath(rt.object_id, instance_id, rt.resource_id, resource_instance)
        path = str(target if multi else resource)
        operation = pending.get(str(resource))
        item = ResourceRow(
            path=path,
            name=f"{rt.name} [{resource_instance}]" if multi else rt.name,
            data_type=rt.data_type,
            value=display_value(row) if row else Value(),
            updated=row.timestamp_created if row else None,
            history_url=f"{history_url}?{urlencode({'view': 'history', 'path': path})}",
            writable=rt.writable and not multi,
            executable=rt.executable and not multi,
            actions=rt.object_id != FIRMWARE_OBJECT,
            current=input_value(row) if row else "",
            pending=operation if operation and (operation.is_read or not multi) else None,
            read_path=str(resource) if rt.readable else "",
        )
        total += 1
        if not _matches(item, q):
            continue
        shown += 1
        group = groups.setdefault(rt.object_id, ObjectGroup(rt.object_id, rt.object_name))
        if not group.instances or group.instances[-1].instance_id != instance_id:
            instance = str(LwM2MPath(rt.object_id, instance_id))
            group.instances.append(
                InstanceGroup(
                    instance, instance_id, rt.object_id in readable, pending.get(instance)
                )
            )
        group.instances[-1].rows.append(item)
    return CurrentValues(list(groups.values()), total, shown)


CHART_FIELDS = {
    ResourceType.INTEGER: "int_value",
    ResourceType.UNSIGNED_INTEGER: "int_value",
    ResourceType.FLOAT: "float_value",
    ResourceType.BOOLEAN: "int_value",
}
# About one point per pixel of a wide chart; more values are bucketed with time_bucket.
CHART_POINTS = 800


class Last(Aggregate):
    """TimescaleDB last(value, time): the value of the newest row of a group."""

    function = "last"


@dataclass(frozen=True)
class HistoryChart:
    chart: Chart
    step: bool
    minimum: str
    maximum: str
    latest: str
    start: datetime
    end: datetime
    count: int
    shown: int
    changes: int | None = None

    @property
    def downsampled(self) -> bool:
        return self.shown < self.count


def _chart_label(value, boolean: bool) -> str:
    if boolean:
        return "true" if value else "false"
    return number_format(round(value, 3) if isinstance(value, float) else value)


def _bucketed(rows: QuerySet, field: str, boolean: bool, first: datetime, last: datetime):
    """(time, value, low, high) per bucket: mean, min and max for numbers, the last boolean."""
    span = (last - first).total_seconds()
    width = timedelta(seconds=max(1, math.ceil(span / (CHART_POINTS - 2))))
    bucket = Func(
        DbValue(width),
        F("timestamp_created"),
        DbValue(first, output_field=DateTimeField()),
        function="time_bucket",
        output_field=DateTimeField(),
    )
    if boolean:
        aggregates = {"value": Last(field, "timestamp_created")}
    else:
        aggregates = {"value": Avg(field), "low": Min(field), "high": Max(field)}
    buckets = (
        rows.annotate(bucket=bucket).values("bucket").annotate(**aggregates).order_by("bucket")
    )
    return [(b["bucket"] + width / 2, b["value"], b.get("low"), b.get("high")) for b in buckets]


def _changes(rows: QuerySet, field: str) -> int:
    previous = Window(Lag(field), order_by=F("timestamp_created").asc())
    return (
        rows.annotate(previous=previous)
        .filter(previous__isnull=False)
        .exclude(previous=F(field))
        .count()
    )


def history_chart(
    rows: QuerySet,
    path: str,
    start: datetime | None = None,
    end: datetime | None = None,
    zoom: str = "",
) -> HistoryChart | None:
    """Line (numbers) or step (booleans) chart of one resource for the history view.

    Only for a path naming one resource or resource instance. start and end widen the time
    axis to the selected period; without them it spans the values. Past CHART_POINTS values
    the line shows the bucket mean and a band its min and max.
    """
    try:
        target = LwM2MPath.parse(path, levels=(3, 4))
    except services.InvalidRequest:
        return None
    resource_type = ResourceType.objects.filter(
        object_id=target.object_id, resource_id=target.resource_id
    ).first()
    if resource_type is None or resource_type.data_type not in CHART_FIELDS:
        return None
    field = CHART_FIELDS[resource_type.data_type]
    boolean = resource_type.data_type == ResourceType.BOOLEAN
    rows = rows.order_by().filter(**{f"{field}__isnull": False})
    if target.resource_instance_id is None:
        rows = rows.filter(resource_instance_id=-1)
    stats = rows.aggregate(
        count=Count("timestamp_created"),
        first=Min("timestamp_created"),
        last=Max("timestamp_created"),
        low=Min(field),
        high=Max(field),
    )
    if not stats["count"]:
        return None
    first, last = stats["first"], stats["last"]
    latest = rows.order_by("-timestamp_created").values_list(field, flat=True).first()
    low = high = None
    if stats["count"] <= CHART_POINTS:
        samples = list(rows.order_by("timestamp_created").values_list("timestamp_created", field))
        times, values = [epoch(t) for t, _v in samples], [v for _t, v in samples]
        columns = [values]
    else:
        buckets = _bucketed(rows, field, boolean, first, last)
        times = [epoch(b[0]) for b in buckets]
        columns = [[b[1] for b in buckets]]
        if not boolean:
            columns += [[b[2] for b in buckets], [b[3] for b in buckets]]
    shown = len(times)
    times, columns = with_gaps(times, columns)
    if len(columns) == 3:
        low, high = columns[1], columns[2]
    start, end = start or first, end or last
    unit = resource_type.units if not boolean else ""
    chart = Chart(
        kind=STEP if boolean else LINE,
        x=times,
        series=[Series(str(resource_type.name), columns[0])],
        label=str(
            _("%(name)s from %(low)s to %(high)s, latest %(latest)s")
            % {
                "name": resource_type.name,
                "low": _chart_label(stats["low"], boolean),
                "high": _chart_label(stats["high"], boolean),
                "latest": _chart_label(latest, boolean),
            }
        ),
        unit=unit,
        decimals=0 if boolean or (field == "int_value" and low is None) else 3,
        low=low,
        high=high,
        x_range=(epoch(min(start, first)), epoch(max(end, last))),
        y_labels={0: "false", 1: "true"} if boolean else {},
        zoom=zoom,
    )
    return HistoryChart(
        chart=chart,
        step=boolean,
        minimum=_chart_label(stats["low"], boolean),
        maximum=_chart_label(stats["high"], boolean),
        latest=_chart_label(latest, boolean),
        start=first,
        end=last,
        count=stats["count"],
        shown=shown,
        changes=_changes(rows, field) if boolean else None,
    )
