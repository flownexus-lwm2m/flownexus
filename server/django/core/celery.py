#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
import logging.config
import os
import time
import warnings
from contextvars import Token

from celery import Celery
from celery.exceptions import SecurityWarning
from celery.signals import (
    before_task_publish,
    setup_logging,
    task_failure,
    task_postrun,
    task_prerun,
    worker_shutdown,
)

from core.db import close_db_pools
from core.logging import (
    get_logger,
    get_request_id,
    reset_request_id,
    set_request_id,
    set_service_name,
    validate_request_id,
)

# Set the default Django settings module for the 'celery' program.
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")

# Rootless Podman maps container uid 0 to the unprivileged host user.
warnings.filterwarnings("ignore", category=SecurityWarning)

app = Celery("core")

app.conf.broker_connection_retry_on_startup = True
app.conf.worker_hijack_root_logger = False

# Using a string here means the worker doesn't have to serialize
# the configuration object to child processes.
# - namespace='CELERY' means all celery-related configuration keys
#   should have a `CELERY_` prefix.
app.config_from_object("django.conf:settings", namespace="CELERY")

# Load task modules from all registered Django apps.
app.autodiscover_tasks()

log = get_logger("core.celery")
_task_state: dict[str, tuple[float, Token[str | None] | None]] = {}


@setup_logging.connect
def _configure_celery_logging(**kwargs):
    from django.conf import settings

    set_service_name("celery")
    logging.config.dictConfig(settings.LOGGING)


@before_task_publish.connect
def _propagate_request_id(headers=None, **kwargs):
    if headers is None:
        return
    request_id = get_request_id()
    if request_id and "request_id" not in headers:
        headers["request_id"] = request_id


@task_prerun.connect
def _on_task_prerun(task_id=None, task=None, **extra):
    if not task_id:
        return
    task_req = getattr(task, "request", None)
    req_headers = getattr(task_req, "headers", None) or {}
    incoming = validate_request_id(
        req_headers.get("request_id") or getattr(task_req, "request_id", None)
    )
    is_eager = bool(getattr(task_req, "is_eager", False))
    # Eager tasks run in-process and inherit the caller's request_id unless a header overrides it;
    # worker tasks always reset request_id so reused greenlets cannot leak a prior request's ID.
    if is_eager and incoming is None:
        req_token = None
    else:
        req_token = set_request_id(incoming)
    _task_state[task_id] = (time.monotonic(), req_token)


@task_postrun.connect
def _on_task_postrun(task_id=None, task=None, state=None, **kwargs):
    started_at, req_token = _task_state.pop(task_id, (None, None)) if task_id else (None, None)
    duration_ms = (time.monotonic() - started_at) * 1000.0 if started_at is not None else None
    try:
        log.info(
            "celery.task_completed",
            f"Task {getattr(task, 'name', 'unknown')} finished ({state})",
            task_name=getattr(task, "name", None),
            task_id=task_id,
            state=state,
            duration_ms=duration_ms,
        )
    finally:
        if req_token is not None:
            reset_request_id(req_token)


@worker_shutdown.connect
def _on_worker_shutdown(**kwargs):
    close_db_pools()


@task_failure.connect
def _on_task_failure(task_id=None, exception=None, sender=None, **kwargs):
    exc_info = (type(exception), exception, exception.__traceback__) if exception else None
    log.error(
        "celery.task_failed",
        f"Task {getattr(sender, 'name', 'unknown')} failed: {exception}",
        task_name=getattr(sender, "name", None),
        task_id=task_id,
        exc_info=exc_info,
    )


@app.task(bind=True, ignore_result=True)
def debug_task(self):
    log.debug("celery.debug_task", f"Request: {self.request!r}")
