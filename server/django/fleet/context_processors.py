#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from dataclasses import asdict

from .access import capabilities
from .navigation import navigation


def fleet(request):
    """Provide capability flags and navigation to the templates of the fleet UI only."""
    match = getattr(request, "resolver_match", None)
    user = getattr(request, "user", None)
    if (
        not match
        or match.namespaces[:1] != ["fleet"]
        or not getattr(user, "is_authenticated", False)
    ):
        return {}
    caps = capabilities(request)
    return {**asdict(caps), "fleet_nav": navigation(request, caps)}
