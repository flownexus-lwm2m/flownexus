#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import os
from pathlib import Path

from celery import bootsteps

from core.logging import get_logger

HEARTBEAT_INTERVAL_SECONDS = 10.0

log = get_logger("core.worker_heartbeat")


def heartbeat_path() -> Path:
    """Path that ``django_start.sh worker-healthcheck`` checks."""
    return Path(os.getenv("TMPDIR") or "/tmp") / "flownexus-celery-heartbeat"


def touch_heartbeat() -> None:
    try:
        heartbeat_path().touch()
    except OSError as exc:
        log.error("celery.heartbeat_failed", f"Cannot touch the heartbeat file: {exc}")


class HeartbeatFile(bootsteps.StartStopStep):
    """Touch a file from the worker's event loop as a liveness signal."""

    requires = {"celery.worker.components:Timer"}

    def start(self, worker):
        touch_heartbeat()
        worker.timer.call_repeatedly(HEARTBEAT_INTERVAL_SECONDS, touch_heartbeat)
