#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Firmware version order (doc/source/devices/fota.rst); no Django imports for devtools."""

from __future__ import annotations

import re

_DIRTY = re.compile(r"-dirty$")
_DESCRIBE = re.compile(r"-(\d+)-g[0-9a-f]{4,40}$")
_BUILD = re.compile(r"\+([0-9a-z.\-]*)$")
_CORE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9a-z.\-]+))?$")
_TOKENS = re.compile(r"\d+|[a-z]+")
_WIDTH = 10
_MAX_NUMBER = 10**_WIDTH - 1


def normalize_version(version: str) -> str:
    """Zephyr may report 'v0.9.13_dev1' for the stored 'v0.9.13-dev1'."""
    return version.strip().replace("_", "-").lower()


def _number(text: str | None) -> str:
    return f"{min(int(text or 0), _MAX_NUMBER):0{_WIDTH}d}"


def version_key(version: str) -> str:
    """Return a string whose byte order (SQL COLLATE "C") is the version order."""
    rest = normalize_version(version)
    dirty = bool(_DIRTY.search(rest))
    rest = _DIRTY.sub("", rest)
    commits = 0
    if match := _DESCRIBE.search(rest):
        commits = int(match.group(1))
        rest = rest[: match.start()]
    tweak = None
    if match := _BUILD.search(rest):
        if match.group(1).isdigit():
            tweak = match.group(1)
        rest = rest[: match.start()]
    match = _CORE.match(rest)
    if match is None:
        return "0" + normalize_version(version)
    major, minor, patch, fourth, pre = match.groups()
    key = "1" + "".join(_number(n) for n in (major, minor, patch, fourth or tweak))
    if pre:
        # "-" < "." < "0" < "1" < "a": shorter prerelease first, digits before letters.
        tokens = _TOKENS.findall(pre)
        key += "0" + "".join("0" + _number(t) if t.isdigit() else "1" + t + "." for t in tokens)
        key += "-"
    else:
        key += "1"
    return key + _number(str(commits)) + ("1" if dirty else "0")
