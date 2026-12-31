#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Operation list of the endpoint Operations tab, reused by the fleet Operations page.

operation_list() returns an OperationList for the partials
fleet/partials/operation_filters.html and fleet/partials/operation_list.html. The fleet
page passes show_endpoint=True for the Endpoint column, show_site in "All sites", and
endpoint_options for the endpoint filter.
Query parameters: q (actor), status, type, endpoint, period/from/to, sort (created,
-created), cursor, limit.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from django.db.models import QuerySet
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, pgettext_lazy

from sensordata import services
from sensordata.models import Endpoint, EndpointOperation
from sensordata.services import OperationQuery, Principal
from ui import states
from ui.listing import CursorList, Period, cursor_list, query_url
from ui.states import Wait

from .endpoints import fleet_states
from .values import Value, display_value

DEFAULT_SORT = "-created"
FILTER_KEYS = ("q", "status", "type", "endpoint", "period", "from", "to", "tz")
STATUS_OPTIONS = (
    ("pending", gettext_lazy("Pending")),
    ("confirmed", gettext_lazy("Confirmed")),
    ("unconfirmed", gettext_lazy("Unconfirmed")),
    ("failed", gettext_lazy("Failed")),
    ("cancelled", gettext_lazy("Cancelled")),
)
TYPE_OPTIONS = (
    ("write", gettext_lazy("Write")),
    ("execute", gettext_lazy("Execute")),
    ("read", pgettext_lazy("LwM2M operation", "Read")),
    ("fota", gettext_lazy("Firmware update steps")),
)


def operation_query(params: Mapping[str, Any], period: Period) -> OperationQuery:
    """Parse the filters leniently: unknown status, type, or sort values are ignored."""
    status = (params.get("status") or "").strip()
    kind = (params.get("type") or "").strip()
    sort = (params.get("sort") or "").strip()
    return OperationQuery(
        status=status if status in services.OPERATION_STATUS_GROUPS else "",
        type=kind if kind in services.OPERATION_TYPES else "",
        q=(params.get("q") or "").strip(),
        start=period.start,
        end=period.end if not period.error else None,
        sort=sort if sort in services.OPERATION_SORTS else DEFAULT_SORT,
    )


@dataclass(frozen=True)
class ActorCell:
    """Who created an operation: a user with the role snapshot, an API token, or the system."""

    kind: str
    name: str
    role: str
    title: str


def actor_cell(operation: EndpointOperation) -> ActorCell:
    if operation.api_token_id is not None or operation.actor.startswith("token:"):
        name = operation.api_token.name if operation.api_token else operation.actor
        return ActorCell("token", name, _("API"), _("API token %(name)s") % {"name": name})
    if operation.created_by is not None or operation.actor.startswith("user:"):
        name = (
            operation.created_by.get_username()
            if operation.created_by
            else operation.actor.removeprefix("user:")
        )
        role = operation.get_created_by_role_display() if operation.created_by_role else ""
        title = (
            _("%(name)s, %(role)s when the operation was created") % {"name": name, "role": role}
            if role
            else name
        )
        return ActorCell("user", name, role, title)
    return ActorCell("system", _("System"), "", _("Created by flownexus, not by a user"))


@dataclass(frozen=True)
class OperationRow:
    operation: EndpointOperation
    path: str
    wait: Wait | None
    value: Value | None
    actor: ActorCell


@dataclass(frozen=True)
class SortHeader:
    href: str
    direction: str
    icon: str


@dataclass(frozen=True)
class OperationList:
    page: CursorList
    rows: list[OperationRow]
    query: OperationQuery
    period: Period
    filtered: bool
    count: int
    reset_url: str
    sort: SortHeader
    show_endpoint: bool
    colspan: int
    show_site: bool = False
    endpoint: str = ""
    endpoint_options: tuple[str, ...] = ()
    status_options: tuple = STATUS_OPTIONS
    type_options: tuple = TYPE_OPTIONS


def operation_list(
    request,
    principal: Principal,
    *,
    endpoints: QuerySet[Endpoint],
    wait_for: Callable[[EndpointOperation], Wait | None] | None = None,
    show_endpoint: bool = False,
    show_site: bool = False,
    endpoint_options: tuple[str, ...] = (),
) -> OperationList:
    """One page of the operations of endpoints, filtered and sorted by the request query.

    Without wait_for, queued operations wait for what their endpoint's fleet state implies.
    With endpoint_options, the endpoint parameter narrows the list to one of them.
    """
    period = Period.for_request(request)
    query = operation_query(request.GET, period)
    endpoint = (request.GET.get("endpoint") or "").strip()
    if endpoint not in endpoint_options:
        endpoint = ""
    if endpoint:
        endpoints = endpoints.filter(endpoint=endpoint)
    listing = services.query_operations(principal, query, endpoints=endpoints)
    page = cursor_list(request, listing)
    if wait_for is None:
        queued = [
            op.endpoint_id for op in page.items if op.status == EndpointOperation.Status.QUEUED
        ]
        fleet_state = fleet_states(principal, queued)

        def wait_for(operation):
            return states.wait_for(fleet_state.get(operation.endpoint_id))

    rows = [
        OperationRow(
            operation=op,
            path=services.operation_path(op),
            wait=wait_for(op) if op.status == EndpointOperation.Status.QUEUED else None,
            value=None if op.is_read or op.operation_type == "execute" else display_value(op),
            actor=actor_cell(op),
        )
        for op in page.items
    ]
    filtered = bool(query.status or query.type or query.q or endpoint or period.key)
    ascending = query.sort == "created"
    return OperationList(
        page=page,
        rows=rows,
        query=query,
        period=period,
        filtered=filtered,
        count=listing.queryset.count(),
        reset_url=query_url(request, **dict.fromkeys(FILTER_KEYS)),
        sort=SortHeader(
            href=query_url(request, sort=None if ascending else "created"),
            direction="ascending" if ascending else "descending",
            icon="chevron-up" if ascending else "chevron-down",
        ),
        show_endpoint=show_endpoint,
        colspan=8 if show_endpoint else 7,
        show_site=show_site,
        endpoint=endpoint,
        endpoint_options=endpoint_options,
    )
