#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Read-only visitor login: the configured demo user and its fail-closed checks."""

import logging

from django.conf import settings
from django.contrib.auth import get_user_model

from core.logging import get_logger
from sensordata.models import SiteMembership

log = get_logger("core.demo")


def is_demo_user(user) -> bool:
    return bool(
        settings.DEMO_USER
        and user is not None
        and user.is_authenticated
        and user.get_username() == settings.DEMO_USER
    )


def _reject(username: str, reason: str, *, warn: bool) -> None:
    level = logging.WARNING if warn else logging.DEBUG
    log.log(
        level,
        "demo.login_disabled",
        f"Demo login disabled for {username}: {reason}",
        target_user=username,
        reason=reason,
    )


def resolve_demo_user(*, warn: bool = True):
    """Return the demo user if it may log in without a password, else None."""
    username = settings.DEMO_USER
    if not username:
        return None
    user_model = get_user_model()
    try:
        user = user_model._default_manager.get_by_natural_key(username)
    except user_model.DoesNotExist:
        _reject(username, "user does not exist", warn=warn)
        return None
    if not user.is_active:
        _reject(username, "user is inactive", warn=warn)
        return None
    if user.is_superuser or user.is_staff:
        _reject(username, "user is staff or superuser", warn=True)
        return None
    memberships = SiteMembership.objects.filter(user=user, site__is_active=True)
    if not memberships.filter(fleet_access=True).exists():
        _reject(username, "no active site membership with fleet access", warn=warn)
        return None
    if memberships.exclude(role=SiteMembership.Role.VIEWER).exists():
        _reject(username, "a site membership grants more than Viewer", warn=True)
        return None
    return user
