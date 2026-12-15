#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""IANA time zone names for user preferences and date filters."""

from functools import cache
from zoneinfo import ZoneInfo, available_timezones

LEGACY_PREFIXES = ("Etc/", "SystemV/", "US/", "Brazil/", "Canada/", "Chile/", "Mexico/")


@cache
def _available() -> frozenset[str]:
    return frozenset(available_timezones())


def is_time_zone(name: str | None) -> bool:
    return bool(name) and name in _available()


def get_zone(name: str | None) -> ZoneInfo | None:
    """Return the zone of a valid IANA name, else None."""
    return ZoneInfo(name) if is_time_zone(name) else None


@cache
def time_zone_names() -> tuple[str, ...]:
    """Return the canonical region zones and UTC, sorted; legacy aliases stay valid but unlisted."""
    names = {name for name in _available() if "/" in name and not name.startswith(LEGACY_PREFIXES)}
    return ("UTC", *sorted(names))


def profile_time_zone(request) -> str:
    """Return the valid profile time zone of the request user, or "" for the browser zone."""
    name = getattr(getattr(request, "user_profile", None), "time_zone", None)
    return name if is_time_zone(name) else ""
