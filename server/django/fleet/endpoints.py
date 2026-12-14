#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Endpoint helpers shared by the endpoint list, its CSV export, and the endpoint detail."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.db.models import QuerySet
from django.urls import reverse

from sensordata import services
from sensordata.models import Endpoint, FirmwareUpdate
from sensordata.services import Principal
from ui import states

# The list opens sorted by state (online first), like the approved sketch; /api/v1/ sorts by name.
DEFAULT_SORT = "status"
FILTER_KEYS = ("q", "state", "fw")


def endpoint_url(name: str, tab: str = "overview") -> str:
    """URL of a tab of the endpoint detail."""
    if tab == "overview":
        return reverse("fleet:endpoint", args=[name])
    return reverse("fleet:endpoint-tab", args=[name, tab])


def endpoint_query(params: Mapping[str, Any]) -> services.EndpointQuery:
    """Parse the shared query contract leniently: invalid state or sort values are ignored."""
    state = (params.get("state") or "").strip()
    sort = (params.get("sort") or "").strip()
    return services.EndpointQuery.from_params(
        {
            "q": params.get("q") or "",
            "fw": params.get("fw") or "",
            "state": state if state in services.STATE_FILTERS else "",
            "sort": sort if sort.removeprefix("-") in services.ENDPOINT_SORTS else DEFAULT_SORT,
        }
    )


def with_fota(endpoints: QuerySet[Endpoint]) -> QuerySet[Endpoint]:
    """Annotate the target version and failure reason of the newest firmware update."""
    return endpoints.annotate(
        fota_target=services.newest_update("firmware__version"),
        fota_reason=services.newest_update("failure_reason"),
    )


@dataclass(frozen=True)
class Fota:
    """A FOTA badge: a key of ui.states "fota" and its context."""

    key: str
    target: str
    reason: str = ""


def fota_badge(status: str | None, target: str, reason: str, fleet_state: str) -> Fota | None:
    """Return the badge of an endpoint's newest firmware update: active, or failed; else None."""
    if status in FirmwareUpdate.ACTIVE_STATUSES:
        waits = (
            status == FirmwareUpdate.Status.PENDING
            and states.wait_for(fleet_state) == states.Wait.WAKEUP
        )
        return Fota("queued" if waits else "updating", target)
    if status == FirmwareUpdate.Status.FAILED:
        return Fota("failed", target, reason)
    return None


def endpoint_fota(endpoint: Endpoint) -> Fota | None:
    """fota_badge() of an endpoint from fleet_endpoints() annotated by with_fota()."""
    return fota_badge(
        endpoint.newest_update_status,
        endpoint.fota_target or "",
        endpoint.fota_reason or "",
        endpoint.fleet_state,
    )


def firmware_options(scope: QuerySet[Endpoint]) -> list[str]:
    """Reported firmware versions in the scope, newest first; NOT_REPORTED last if any."""
    rows = list(scope.order_by().values_list("firmware_version", "firmware_version_key").distinct())
    versions = sorted((key, version) for version, key in rows if version)
    options = list(dict.fromkeys(version for _, version in reversed(versions)))
    if any(not version for version, _ in rows):
        options.append(services.NOT_REPORTED)
    return options


def fleet_states(principal: Principal, endpoint_ids) -> dict[int, str]:
    """The fleet state of each endpoint, by primary key, in one query."""
    ids = set(endpoint_ids)
    if not ids:
        return {}
    scope = Endpoint.objects.filter(pk__in=ids)
    return dict(services.fleet_endpoints(principal, scope=scope).values_list("pk", "fleet_state"))
