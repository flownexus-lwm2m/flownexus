#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet views, one module per area."""

from .diagnostics import issues, logs
from .overview import index
from .pending import endpoints, firmware, operations, profile, settings

__all__ = ["endpoints", "firmware", "index", "issues", "logs", "operations", "profile", "settings"]
