#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet views, one module per area."""

from .diagnostics import issues, logs
from .endpoint import (
    endpoint,
    endpoint_execute,
    endpoint_read,
    endpoint_reboot,
    endpoint_write,
    observation_cancel,
    observation_create,
)
from .endpoints import endpoints, endpoints_export
from .firmware import (
    firmware,
    firmware_delete,
    firmware_download,
    firmware_restore,
    firmware_rollouts,
    firmware_updates,
    firmware_upload,
)
from .operations import operations
from .overview import index
from .settings_page import (
    endpoints_move,
    member_remove,
    member_save,
    settings,
    settings_sites,
    settings_tokens,
    site_create,
    site_edit,
    token_create,
    token_revoke,
    user_create,
    user_superuser,
)
from .updates import update_cancel, update_start

__all__ = [
    "endpoint",
    "endpoint_execute",
    "endpoint_read",
    "endpoint_reboot",
    "endpoint_write",
    "endpoints",
    "endpoints_export",
    "endpoints_move",
    "firmware",
    "firmware_delete",
    "firmware_download",
    "firmware_restore",
    "firmware_rollouts",
    "firmware_updates",
    "firmware_upload",
    "index",
    "issues",
    "logs",
    "member_remove",
    "member_save",
    "observation_cancel",
    "observation_create",
    "operations",
    "settings",
    "settings_sites",
    "settings_tokens",
    "site_create",
    "site_edit",
    "token_create",
    "token_revoke",
    "update_cancel",
    "update_start",
    "user_create",
    "user_superuser",
]
