#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""LwM2M tab of the endpoint detail: the current value of each resource, grouped by object."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from sensordata import services
from sensordata.models import Endpoint, EndpointOperation, LatestResource, ResourceType
from sensordata.services import LwM2MPath, Principal

from .values import Value, display_value, input_value

# A q that looks like an LwM2M path filters by path prefix, anything else by resource name.
PATH_QUERY = re.compile(r"^/?\d+(/\d+){0,3}/?$")
EXECUTE_TYPE = "NONE"
# Object 5 is driven by the firmware update state machine; the tab offers no Write/Execute there.
FIRMWARE_OBJECT = 5
PENDING_STATUSES = (EndpointOperation.Status.QUEUED, EndpointOperation.Status.SENDING)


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


@dataclass
class InstanceGroup:
    path: str
    instance_id: int
    rows: list[ResourceRow] = field(default_factory=list)


@dataclass
class ObjectGroup:
    object_id: int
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

    Writes target resources (three levels), so resource instances are not writable.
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
    executable = ResourceType.objects.filter(
        object_id__in={object_id for object_id, _ in instances}, data_type=EXECUTE_TYPE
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
        item = ResourceRow(
            path=path,
            name=f"{rt.name} [{resource_instance}]" if multi else rt.name,
            data_type=rt.data_type,
            value=display_value(row) if row else Value(),
            updated=row.timestamp_created if row else None,
            history_url=f"{history_url}?{urlencode({'view': 'history', 'path': path})}",
            writable=rt.get_value_field() is not None and not multi,
            executable=rt.data_type == EXECUTE_TYPE,
            actions=rt.object_id != FIRMWARE_OBJECT,
            current=input_value(row) if row else "",
            pending=None if multi else pending.get(str(resource)),
        )
        total += 1
        if not _matches(item, q):
            continue
        shown += 1
        group = groups.setdefault(rt.object_id, ObjectGroup(rt.object_id))
        if not group.instances or group.instances[-1].instance_id != instance_id:
            group.instances.append(InstanceGroup(f"/{rt.object_id}/{instance_id}", instance_id))
        group.instances[-1].rows.append(item)
    return CurrentValues(list(groups.values()), total, shown)
