#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Firmware update display helpers, the shared Start update dialog, and the Firmware pages.

fleet/partials/start_update_dialog.html renders a StartDialog. The endpoint detail passes
one endpoint; the Firmware pages pass endpoint choices (busy ones disabled). The dialog
posts endpoint, firmware (version), and next to fleet:update-start.

image_rows() builds the Images tab and update_list() the Updates tab. Query parameters of
Updates: q (endpoint or target), status, fw (target version), period/from/to, sort
(started, -started), cursor, limit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from django.db.models import Count, QuerySet
from django.urls import reverse
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _

from sensordata import services
from sensordata.models import Endpoint, EndpointOperation, Firmware, FirmwareUpdate, Resource
from sensordata.services import Capability, Principal, UpdateQuery
from sensordata.versions import normalize_version, version_key
from ui import states
from ui.listing import CursorList, Period, cursor_list, query_url
from ui.states import Wait

from .endpoints import fleet_states

# Object 5 reports no download progress, so the active update shows steps only.
STEPS = (
    (FirmwareUpdate.Status.URI_SENT, _("Package URI sent")),
    (FirmwareUpdate.Status.DOWNLOADING, _("Downloading")),
    (FirmwareUpdate.Status.DOWNLOADED, _("Downloaded")),
    (FirmwareUpdate.Status.UPDATING, _("Installing")),
    (FirmwareUpdate.Status.VERIFYING, _("Verifying")),
    (FirmwareUpdate.Status.SUCCEEDED, _("Done")),
)
# The step that a 5/0/3 State report proves.
STATE_STEPS = {
    1: FirmwareUpdate.Status.DOWNLOADING,
    2: FirmwareUpdate.Status.DOWNLOADED,
    3: FirmwareUpdate.Status.UPDATING,
}
# 5/0/3 State and 5/0/5 Update Result of LwM2M Object 5.
STATE_LABELS = {0: _("Idle"), 1: _("Downloading"), 2: _("Downloaded"), 3: _("Updating")}
RESULT_LABELS = {
    0: _("Initial value"),
    1: _("Success"),
    2: _("Not enough flash memory"),
    3: _("Out of RAM"),
    4: _("Connection lost during download"),
    5: _("Integrity check failure"),
    6: _("Unsupported package type"),
    7: _("Invalid URI"),
    8: _("Firmware update failed"),
    9: _("Unsupported protocol"),
}


@dataclass(frozen=True)
class Code:
    """An Object 5 code with its label."""

    code: int
    label: str


def state_code(value: int) -> Code:
    return Code(value, STATE_LABELS.get(value, _("Unknown")))


def result_code(value: int) -> Code:
    return Code(value, RESULT_LABELS.get(value, _("Unknown")))


@dataclass(frozen=True)
class Step:
    """A step of an update; at is None if the time is unknown."""

    label: str
    done: bool
    current: bool
    at: datetime | None


@dataclass(frozen=True)
class Message:
    at: datetime
    label: str
    path: str = ""
    detail: str = ""


@dataclass(frozen=True)
class Timeline:
    """Steps and messages of an update; stopped is the state of a failed or cancelled one."""

    steps: list[Step]
    messages: list[Message]
    stopped: states.State | None


OPERATIONS = ("send_uri_operation", "execute_operation")


def _operation_messages(operation: EndpointOperation | None, label: str, path: str):
    if operation is None:
        return
    confirmed = operation.timestamp_confirmed
    if operation.last_attempt:
        detail = _("Sent") if confirmed else _("Attempted, not confirmed")
        yield Message(operation.last_attempt, label, path, detail)
    if confirmed:
        yield Message(confirmed, label, path, _("Confirmed"))


def timeline(update: FirmwareUpdate, reports: Iterable[Resource]) -> Timeline:
    """Derive the timeline from the operations of the update and services.update_reports()."""
    status = FirmwareUpdate.Status
    write, execute = update.send_uri_operation, update.execute_operation
    messages = [
        Message(
            update.timestamp_created,
            _("Update started"),
            detail=update.created_by.get_username() if update.created_by else _("System"),
        ),
        *_operation_messages(write, _("Write package URI"), "5/0/1"),
        *_operation_messages(execute, _("Execute update"), "5/0/2"),
    ]
    times = {status.URI_SENT: write.timestamp_confirmed if write else None}
    executed = execute.last_attempt if execute else None
    target = normalize_version(update.firmware.version)
    latest: dict[str, Any] = {}
    for report in reports:
        at, value = report.timestamp_created, report.get_value()
        path = f"{report.resource_type.object_id}/0/{report.resource_type.resource_id}"
        if path == "5/0/3":
            label, detail = _("State"), f"{state_code(value).label} ({value})"
            if value in STATE_STEPS:
                times.setdefault(STATE_STEPS[value], at)
        elif path == "5/0/5":
            label, detail = _("Result"), f"{result_code(value).label} ({value})"
        else:
            label, detail = _("Version"), value
            if executed and at >= executed and normalize_version(value) == target:
                times.setdefault(status.VERIFYING, at)
        initial_result = path == "5/0/5" and value == FirmwareUpdate.Result.RESULT_DEFAULT
        if latest.get(path) != value and not initial_result:
            messages.append(Message(at, label, path, detail))
        latest[path] = value
    if execute:
        times.setdefault(status.UPDATING, execute.timestamp_confirmed)
    if update.status == status.SUCCEEDED:
        times[status.SUCCEEDED] = update.completed_at
    final = None if update.is_active else states.resolve("update", update.status)
    if final and update.completed_at:
        user = update.cancelled_by.get_username() if update.cancelled_by else ""
        messages.append(Message(update.completed_at, final.label, detail=user))

    keys = [key for key, _ in STEPS]
    stopped = update.status in (status.FAILED, status.CANCELLED)
    if stopped:
        reached = {key for key, at in times.items() if at} | {STATE_STEPS.get(update.state)}
        index = max((i for i, key in enumerate(keys) if key in reached), default=0)
    else:
        index = keys.index(update.status) if update.status in keys else -1
    return Timeline(
        steps=[
            Step(label, i < index, i == index, times.get(key) if i <= index else None)
            for i, (key, label) in enumerate(STEPS)
        ],
        messages=sorted(messages, key=lambda message: message.at),
        stopped=final if stopped else None,
    )


@dataclass(frozen=True)
class UpdateRow:
    """A row of an update list; retry marks the newest failed update of its endpoint."""

    update: FirmwareUpdate
    result: Code | None
    retry: bool
    timeline: Timeline
    wait: Wait | None = None
    cancel: bool = False


def _result(update: FirmwareUpdate) -> Code | None:
    if update.status == FirmwareUpdate.Status.CANCELLED:
        return None
    return result_code(update.result)


def update_rows(updates, reports, retry_id: int | None = None) -> list[UpdateRow]:
    return [
        UpdateRow(
            update=update,
            result=_result(update),
            retry=update.pk == retry_id,
            timeline=timeline(update, reports[update.pk]),
        )
        for update in updates
    ]


# --- Images tab ---

IMAGE_SORTS = ("-version", "version", "-uploaded", "uploaded")
DEFAULT_IMAGE_SORT = "-version"


@dataclass(frozen=True)
class ImageRow:
    """An image with its use in the current scope; active_all counts every site."""

    image: Firmware
    size: int | None
    installed: int
    installed_url: str
    updating: int
    updating_url: str
    active_all: int


def _size(image: Firmware) -> int | None:
    try:
        return image.binary.size if image.binary else None
    except OSError:
        return None


def image_rows(
    principal: Principal, scope: QuerySet[Endpoint], *, deleted: bool, q: str, sort: str
) -> list[ImageRow]:
    """The images of the Images tab; counts of installs and active updates are per scope.

    Installed counts compare versions with normalize_version(), like the update check; the
    link filters the Endpoints list by the version string the endpoints report.
    """
    images = services.list_images(principal, deleted=deleted)
    if q:
        images = [image for image in images if q.lower() in image.version.lower()]
    if sort.removeprefix("-") == "uploaded":
        images.sort(key=lambda image: (image.created_at, image.pk), reverse=sort[0] == "-")
    elif sort == "version":
        images.sort(key=lambda image: version_key(image.version))
    reported: dict[str, list[tuple[int, str]]] = {}
    rows = scope.order_by().values("firmware_version").annotate(n=Count("pk"))
    for row in rows:
        if row["firmware_version"]:
            key = normalize_version(row["firmware_version"])
            reported.setdefault(key, []).append((row["n"], row["firmware_version"]))
    active = FirmwareUpdate.objects.filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
    active_all = dict(
        active.order_by()
        .values("firmware_id")
        .annotate(n=Count("pk"))
        .values_list("firmware_id", "n")
    )
    active_scope = dict(
        services.fleet_updates(principal, endpoints=scope)
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .order_by()
        .values("firmware_id")
        .annotate(n=Count("pk"))
        .values_list("firmware_id", "n")
    )
    endpoints_url = reverse("fleet:endpoints")
    updates_url = reverse("fleet:firmware-updates")
    result = []
    for image in images:
        variants = reported.get(normalize_version(image.version), [])
        exact = [version for _, version in variants if version == image.version]
        linked = exact[0] if exact else max(variants)[1] if variants else image.version
        result.append(
            ImageRow(
                image=image,
                size=_size(image),
                installed=sum(n for n, _ in variants),
                installed_url=f"{endpoints_url}?{urlencode({'fw': linked})}",
                updating=active_scope.get(image.pk, 0),
                updating_url=(
                    f"{updates_url}?{urlencode({'status': 'active', 'fw': image.version})}"
                ),
                active_all=active_all.get(image.pk, 0),
            )
        )
    return result


# --- Updates tab ---

STATUS_OPTIONS = (
    ("active", _("Active")),
    ("succeeded", _("Succeeded")),
    ("failed", _("Failed")),
    ("cancelled", _("Cancelled")),
)
DEFAULT_UPDATE_SORT = "-started"
UPDATE_FILTER_KEYS = ("q", "status", "fw", "period", "from", "to", "tz")


def update_query(params: Mapping[str, Any], period: Period) -> UpdateQuery:
    """Parse the filters leniently: unknown status or sort values are ignored."""
    status = (params.get("status") or "").strip()
    sort = (params.get("sort") or "").strip()
    return UpdateQuery(
        status=status if status in services.UPDATE_STATUS_GROUPS else "",
        fw=(params.get("fw") or "").strip(),
        q=(params.get("q") or "").strip(),
        start=period.start,
        end=period.end if not period.error else None,
        sort=sort if sort in services.UPDATE_SORTS else DEFAULT_UPDATE_SORT,
    )


@dataclass(frozen=True)
class SortHeader:
    href: str
    direction: str
    icon: str


@dataclass(frozen=True)
class UpdateList:
    page: CursorList
    rows: list[UpdateRow]
    query: UpdateQuery
    period: Period
    filtered: bool
    count: int
    reset_url: str
    sort: SortHeader
    targets: list[str]
    status_options: tuple = STATUS_OPTIONS


def update_list(
    request, principal: Principal, *, endpoints: QuerySet[Endpoint], can_write: bool
) -> UpdateList:
    """One page of the updates of endpoints, filtered and sorted by the request query.

    Retry is offered on the newest update of an endpoint when it failed and its image is
    not deleted; Cancel on active updates. Both need can_write.
    """
    period = Period.for_request(request)
    query = update_query(request.GET, period)
    listing = services.query_updates(principal, query, endpoints=endpoints)
    listing = replace(listing, queryset=listing.queryset.select_related(*OPERATIONS))
    page = cursor_list(request, listing)
    reports = services.update_reports(principal, page.items)
    pending = [u.endpoint_id for u in page.items if u.status == FirmwareUpdate.Status.PENDING]
    fleet_state = fleet_states(principal, pending)
    rows = [
        UpdateRow(
            update=update,
            result=_result(update),
            retry=can_write
            and update.status == FirmwareUpdate.Status.FAILED
            and update.pk == update.newest_id
            and not update.firmware.is_deleted,
            timeline=timeline(update, reports[update.pk]),
            wait=states.wait_for(fleet_state.get(update.endpoint_id)),
            cancel=can_write and update.is_active,
        )
        for update in page.items
    ]
    targets = (
        services.fleet_updates(principal, endpoints=endpoints)
        .order_by()
        .values_list("firmware__version", flat=True)
        .distinct()
    )
    ascending = query.sort == "started"
    return UpdateList(
        page=page,
        rows=rows,
        query=query,
        period=period,
        filtered=bool(query.status or query.fw or query.q or period.key),
        count=listing.queryset.count(),
        reset_url=query_url(request, **dict.fromkeys(UPDATE_FILTER_KEYS)),
        sort=SortHeader(
            href=query_url(request, sort=None if ascending else "started"),
            direction="ascending" if ascending else "descending",
            icon="chevron-up" if ascending else "chevron-down",
        ),
        targets=sorted(targets, key=version_key, reverse=True),
    )


@dataclass(frozen=True)
class ImageOption:
    version: str
    installed: bool


@dataclass(frozen=True)
class EndpointChoice:
    name: str
    busy: bool
    wait: Wait | None = None
    state: str = ""
    installed: str = ""


@dataclass(frozen=True)
class StartDialog:
    action_url: str
    next_url: str
    images: list[ImageOption]
    selected: str
    endpoint: str = ""
    installed: str = ""
    wait: Wait | None = None
    busy: bool = False
    endpoints: list[EndpointChoice] = field(default_factory=list)


def start_dialog(
    principal: Principal,
    *,
    next_url: str,
    endpoint=None,
    busy: bool = False,
    wait: Wait | None = None,
    endpoints: list[EndpointChoice] | None = None,
) -> StartDialog:
    """The Start update dialog for one endpoint, or for a choice of endpoints."""
    installed = endpoint.firmware_version if endpoint is not None else ""
    images = [
        ImageOption(
            image.version,
            bool(installed) and normalize_version(image.version) == normalize_version(installed),
        )
        for image in services.list_firmware(principal)
    ]
    selectable = [image.version for image in images if not image.installed]
    return StartDialog(
        action_url=reverse("fleet:update-start"),
        next_url=next_url,
        images=images,
        selected=selectable[0] if selectable else "",
        endpoint=endpoint.endpoint if endpoint is not None else "",
        installed=installed,
        wait=wait,
        busy=busy,
        endpoints=endpoints or [],
    )


def endpoint_choices(principal: Principal, scope: QuerySet[Endpoint]) -> list[EndpointChoice]:
    """The endpoints of the scope the principal may update, by name; installed names the
    image whose version the endpoint reports, so the dialog can disable it."""
    images = {
        normalize_version(image.version): image.version for image in services.list_images(principal)
    }
    operable = principal.endpoints(Capability.OPERATE).filter(pk__in=scope.values("pk"))
    rows = services.fleet_endpoints(principal, scope=operable).order_by("endpoint")
    return [
        EndpointChoice(
            name=endpoint.endpoint,
            busy=endpoint.newest_update_status in FirmwareUpdate.ACTIVE_STATUSES,
            wait=states.wait_for(endpoint.fleet_state),
            state=str(states.resolve("reachability", endpoint.fleet_state).label),
            installed=images.get(normalize_version(endpoint.firmware_version), "")
            if endpoint.firmware_version
            else "",
        )
        for endpoint in rows
    ]
