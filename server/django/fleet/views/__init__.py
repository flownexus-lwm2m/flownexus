#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet views, one module per area."""

from .diagnostics import issues, logs
from .endpoint import endpoint, endpoint_execute, endpoint_reboot, endpoint_write
from .endpoints import endpoints, endpoints_export
from .firmware import (
    firmware,
    firmware_delete,
    firmware_restore,
    firmware_rollouts,
    firmware_updates,
    firmware_upload,
)
from .operations import operations
from .overview import index
from .pending import profile, settings
from .updates import update_cancel, update_start

__all__ = [
    "endpoint",
    "endpoint_execute",
    "endpoint_reboot",
    "endpoint_write",
    "endpoints",
    "endpoints_export",
    "firmware",
    "firmware_delete",
    "firmware_restore",
    "firmware_rollouts",
    "firmware_updates",
    "firmware_upload",
    "index",
    "issues",
    "logs",
    "operations",
    "profile",
    "settings",
    "update_cancel",
    "update_start",
]
