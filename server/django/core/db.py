#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import atexit

from django.conf import settings
from django.db import connections


def release_db_connections() -> None:
    """Return open DB connections to the pool when outside atomic blocks."""
    for conn in connections.all(initialized_only=True):
        if conn.connection is not None and not conn.in_atomic_block:
            conn.close()


def close_db_pools() -> None:
    """Close open backend connection pools before Python finalization."""
    if not settings.configured:
        return
    for conn in connections.all(initialized_only=False):
        pools = getattr(conn, "_connection_pools", None)
        if isinstance(pools, dict) and conn.alias in pools:
            conn.close_pool()


atexit.register(close_db_pools)
