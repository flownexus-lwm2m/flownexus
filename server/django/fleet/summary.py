#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Summary tiles of the fleet state, shared by Overview (links) and Endpoints (filter toggles).

Group 1, connection state: All, Online, Sleeping, Offline, with a share strip. Group 2:
Anomalies, independent of the connection state. On All, "n never registered" is a separate
link to ?state=never.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from ui import states
from ui.formatting import percent

TILE_STATES = ("online", "sleeping", "offline")


@dataclass(frozen=True)
class FleetCounts:
    total: int = 0
    online: int = 0
    sleeping: int = 0
    offline: int = 0
    never: int = 0
    anomalies: int = 0
    failed_updates: int = 0


@dataclass(frozen=True)
class SubLink:
    href: str
    pressed: bool
    icon: str
    title: str


@dataclass(frozen=True)
class Tile:
    key: str
    label: str
    value: int
    href: str
    icon: str = ""
    tone: str = ""
    title: str = ""
    sub: str = ""
    sub_link: SubLink | None = None
    share: float | None = None
    pressed: bool = False
    go_icon: str = ""


@dataclass(frozen=True)
class SummaryTiles:
    mode: str
    states: list[Tile]
    anomaly: Tile


def _go_icon(key: str, pressed: bool, link: bool) -> str:
    if link:
        return "chevron-right"
    if key == "all":
        return "" if pressed else "filter-off"
    return "x" if pressed else "filter"


def summary_tiles(
    counts: FleetCounts,
    href_for: Callable[[str], str],
    *,
    mode: str = "link",
    active: str = "",
    all_sites: bool = False,
) -> SummaryTiles:
    """Build the tiles; href_for(state) returns the URL of a state filter ('' clears it).

    In filter mode the current tile links back to the unfiltered list.
    """
    link = mode == "link"

    def target(key: str) -> str:
        if link:
            return "" if key == "all" else key
        return "" if key == "all" or key == active else key

    def pressed(key: str) -> bool:
        return not link and (key == active or (key == "all" and not active))

    scope = _("all sites") if all_sites else _("this site")
    never = None
    if counts.never:
        never = SubLink(
            href=href_for("" if active == "never" and not link else "never"),
            pressed=not link and active == "never",
            icon="x" if not link and active == "never" else "filter",
            title=_("Show only endpoints that never registered"),
        )
    tiles = [
        Tile(
            key="all",
            label=_("All endpoints"),
            value=counts.total,
            href=href_for(target("all")),
            title=_("All endpoints in %(scope)s") % {"scope": scope},
            sub=(
                ngettext("%(count)s never registered", "%(count)s never registered", counts.never)
                % {"count": counts.never}
                if counts.never
                else ""
            ),
            sub_link=never,
            pressed=pressed("all"),
            go_icon=_go_icon("all", pressed("all"), link),
        )
    ]
    for key in TILE_STATES:
        state = states.resolve("reachability", key)
        value = getattr(counts, key)
        tiles.append(
            Tile(
                key=key,
                label=state.label,
                value=value,
                href=href_for(target(key)),
                icon=state.icon,
                tone=state.tone,
                title=state.help,
                sub=percent(value, counts.total),
                share=100 * value / counts.total if counts.total else 0.0,
                pressed=pressed(key),
                go_icon=_go_icon(key, pressed(key), link),
            )
        )
    has_anomalies = counts.anomalies > 0
    anomaly = Tile(
        key="anomalies",
        label=_("Anomalies"),
        value=counts.anomalies,
        href=href_for(target("anomalies")),
        icon="alert-triangle" if has_anomalies else "activity",
        tone=states.Tone.WARNING if has_anomalies else states.Tone.UNKNOWN,
        title=_(
            "Endpoints that need attention: failed firmware update. "
            "Independent of the connection state."
        ),
        sub=(
            ngettext("%(count)s failed update", "%(count)s failed updates", counts.failed_updates)
            % {"count": counts.failed_updates}
            if has_anomalies
            else _("None")
        ),
        pressed=pressed("anomalies"),
        go_icon=_go_icon("anomalies", pressed("anomalies"), link),
    )
    return SummaryTiles(mode=mode, states=tiles, anomaly=anomaly)
