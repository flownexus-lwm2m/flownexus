#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet views, one module per area."""

from .diagnostics import issues, logs
from .endpoint import endpoint, endpoint_reboot
from .endpoints import endpoints, endpoints_export
from .overview import index
from .pending import firmware, operations, profile, settings

__all__ = [
    "endpoint",
    "endpoint_reboot",
    "endpoints",
    "endpoints_export",
    "firmware",
    "index",
    "issues",
    "logs",
    "operations",
    "profile",
    "settings",
]
