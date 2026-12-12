#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Entry point discovery of customer apps; imported by the settings, so no Django imports."""

from importlib.metadata import entry_points

ENTRY_POINT_GROUP = "flownexus.apps"


def discover() -> list[str]:
    """Return the INSTALLED_APPS entries of the registered customer apps."""
    return sorted({ep.value.replace(":", ".") for ep in entry_points(group=ENTRY_POINT_GROUP)})
