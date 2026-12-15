#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""SSE topics and URLs of the current fleet scope, shared by the fleet pages."""

from __future__ import annotations

from django.urls import reverse
from django.utils.http import urlencode

from ui.views import ALL_SITES_KEY

# Same cap as core.sse.MAX_TOPICS; a topic belongs to one site and kind.
MAX_TOPICS = 64


def _site_keys(request) -> list[str]:
    key = request.current_site_key
    if key == ALL_SITES_KEY:
        return [str(site.id) for site in getattr(request, "shell_sites", [])]
    site = getattr(request, "site", None)
    return [str(site.id)] if site is not None else []


def live_topics(request, *kinds: str) -> list[str]:
    """Return the topics of this scope, capped at the stream limit."""
    topics = [f"site.{key}.{kind}" for key in _site_keys(request) for kind in kinds]
    return topics[:MAX_TOPICS]


def live_url(request, *kinds: str) -> str:
    """Return the /events/ URL for the scope, or "" when there is nothing to watch."""
    topics = live_topics(request, *kinds)
    if not topics:
        return ""
    return f"{reverse('events')}?{urlencode({'topics': ','.join(topics)})}"


def site_live_url(site_id: int, *kinds: str) -> str:
    """Return the /events/ URL for a single site and kinds."""
    if not kinds:
        return ""
    topics = [f"site.{site_id}.{kind}" for kind in kinds][:MAX_TOPICS]
    return f"{reverse('events')}?{urlencode({'topics': ','.join(topics)})}"
