#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet views, one module per area."""

from .diagnostics import issues, logs
from .endpoint import endpoint, endpoint_execute, endpoint_reboot, endpoint_write
from .endpoints import endpoints, endpoints_export
from .overview import index
from .pending import firmware, operations, profile, settings
from .updates import update_cancel, update_start

__all__ = [
    "endpoint",
    "endpoint_execute",
    "endpoint_reboot",
    "endpoint_write",
    "endpoints",
    "endpoints_export",
    "firmware",
    "index",
    "issues",
    "logs",
    "operations",
    "profile",
    "settings",
    "update_cancel",
    "update_start",
]
