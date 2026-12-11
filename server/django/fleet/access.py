#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from functools import wraps

from django.core.exceptions import PermissionDenied


def fleet_access_required(view):
    """Allow only superusers until the fleet UI replaces the current pages."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped
