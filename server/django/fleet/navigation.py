#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Sidebar navigation of the fleet UI, defined once."""

from __future__ import annotations

from dataclasses import dataclass

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from .access import Capabilities


@dataclass(frozen=True)
class NavItem:
    id: str
    label: str
    icon: str
    url_name: str
    # Capability flag that shows the entry; empty: every fleet user.
    permission: str = ""
    group: str = ""
    soon: bool = False
    bottom: bool = False
    # URL names of the pages that mark this entry active, besides url_name.
    also_active: tuple[str, ...] = ()


DIAGNOSTICS = _("Diagnostics")

NAVIGATION = (
    NavItem("overview", _("Overview"), "layout-dashboard", "fleet:index"),
    NavItem(
        "endpoints",
        _("Endpoints"),
        "cpu",
        "fleet:endpoints",
        also_active=("fleet:endpoint", "fleet:endpoint-tab"),
    ),
    NavItem(
        "firmware",
        _("Firmware"),
        "package",
        "fleet:firmware",
        also_active=("fleet:firmware-updates", "fleet:firmware-rollouts"),
    ),
    NavItem("operations", _("Operations"), "arrow-bar-to-right", "fleet:operations"),
    NavItem("issues", _("Issues"), "bug", "fleet:issues", group=DIAGNOSTICS, soon=True),
    NavItem("logs", _("Logs & Metrics"), "chart-line", "fleet:logs", group=DIAGNOSTICS, soon=True),
    NavItem(
        "settings",
        _("Settings"),
        "settings",
        "fleet:settings",
        permission="can_view_settings",
        bottom=True,
        also_active=(
            "fleet:settings-tokens",
            "fleet:settings-sites",
            "fleet:settings-audit",
            "fleet:member-save",
            "fleet:token-create",
            "fleet:site-create",
            "fleet:site-edit",
            "fleet:user-create",
        ),
    ),
)


@dataclass(frozen=True)
class NavEntry:
    item: NavItem
    url: str
    active: bool
    group_heading: str


def navigation(request, caps: Capabilities) -> dict[str, list[NavEntry]]:
    """Return the visible entries for the top and bottom of the sidebar."""
    match = getattr(request, "resolver_match", None)
    current = match.view_name if match else ""
    sections: dict[str, list[NavEntry]] = {"top": [], "bottom": []}
    group = ""
    for item in NAVIGATION:
        if item.permission and not getattr(caps, item.permission):
            continue
        heading = item.group if item.group and item.group != group else ""
        group = item.group
        active = current == item.url_name or current in item.also_active
        entry = NavEntry(item, reverse(item.url_name), active, heading)
        sections["bottom" if item.bottom else "top"].append(entry)
    return sections
