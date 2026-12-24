#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
import re
import time

from django.utils import translation

from core.db import release_db_connections
from core.logging import (
    actor_from_user,
    client_ip,
    generate_request_id,
    get_logger,
    log_context,
    validate_request_id,
)
from sensordata.models import Site, SiteMembership, UserProfile

log = get_logger("core.request_logging")


class DbConnectionMiddleware:
    """Return DB connections to the pool in the thread that opened them.

    Django does this on request_finished, which can be skipped or run in another
    thread after a client disconnect or on a reused keep-alive connection.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            return self.get_response(request)
        finally:
            release_db_connections()


class RequestLoggingMiddleware:
    """Bind X-Request-ID correlation context and emit structured HTTP summaries."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.debug_patterns = [
            re.compile(r"^/\?view="),
            re.compile(r"^/flownexus/ingest/"),
        ]

    def __call__(self, request):
        request_id = (
            validate_request_id(request.META.get("HTTP_X_REQUEST_ID")) or generate_request_id()
        )
        request.request_id = request_id
        start_time = time.monotonic()

        with log_context(request_id=request_id):
            response = self.get_response(request)
            duration_ms = (time.monotonic() - start_time) * 1000.0
            response["X-Request-ID"] = request_id

            status_code = response.status_code
            user = getattr(request, "user", None)
            token_actor = getattr(getattr(request, "auth", None), "actor", None)
            if getattr(user, "is_authenticated", False):
                actor = actor_from_user(user)
            else:
                actor = token_actor
            req_log = log.bind(method=request.method, path=request.path, status_code=status_code)

            if status_code == 403:
                req_log.audit(
                    "auth.permission_denied",
                    f"Permission denied for {request.method} {request.path}",
                    outcome="denied",
                    actor=token_actor or actor_from_user(user),
                    remote_addr=client_ip(request),
                )

            if request.path == "/healthz" and status_code == 200:
                req_log.debug("http.healthz", "GET /healthz 200", duration_ms=duration_ms)
                return response

            response_bytes = None if response.streaming else len(response.content)

            is_debug_endpoint = any(
                pattern.match(request.get_full_path()) for pattern in self.debug_patterns
            )

            if status_code >= 500:
                level = logging.ERROR
            elif status_code >= 400:
                level = logging.WARNING
            elif is_debug_endpoint:
                level = logging.DEBUG
            else:
                level = logging.INFO

            req_log.log(
                level,
                "http.request",
                f"{request.method} {request.path} {status_code}",
                actor=actor,
                response_bytes=response_bytes,
                duration_ms=duration_ms,
            )
            return response


class UserPreferencesMiddleware:
    """Activate the profile language of a signed-in user over LocaleMiddleware's choice.

    Sets request.user_profile (or None) for the time zone of the UI and date filters.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.user_profile = None
        if request.user.is_authenticated:
            profile = UserProfile.of(request.user)
            request.user_profile = profile
            if profile and profile.language and translation.check_for_language(profile.language):
                translation.activate(profile.language)
                request.LANGUAGE_CODE = translation.get_language()
        return self.get_response(request)


class SiteContextMiddleware:
    """Middleware to manage request-scoped site context within one deployment."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            return self.get_response(request)
        with log_context(actor=actor_from_user(request.user)):
            # Set site context
            site_id = request.session.get("current_site_id")
            request.current_site_key = None

            # Global admins can access all sites
            if request.user.is_superuser:
                request.is_global_admin = True
                request.available_sites = list(Site.objects.filter(is_active=True))
                request.available_site_memberships = []
            else:
                request.is_global_admin = False
                # Get sites this user has access to
                memberships = list(
                    SiteMembership.objects.filter(
                        user=request.user,
                        site__is_active=True,
                    ).select_related("site")
                )
                request.available_site_memberships = memberships
                request.available_sites = [m.site for m in memberships]

            # Set current site
            if site_id:
                # Handle "all" site selection (show all devices user has access to)
                if site_id == "all":
                    request.site = None
                    request.site_membership = None
                    request.current_site_key = "all"
                # Sessions of older releases can hold keys that are no site ID.
                elif not str(site_id).isdigit():
                    request.site = self._get_default_site(request)
                elif request.is_global_admin:
                    try:
                        request.site = Site.objects.get(id=site_id, is_active=True)
                        request.site_membership = None
                        request.current_site_key = str(request.site.id)
                    except Site.DoesNotExist:
                        request.site = self._get_default_site(request)
                else:
                    try:
                        membership = SiteMembership.objects.get(
                            user=request.user, site_id=site_id, site__is_active=True
                        )
                        request.site = membership.site
                        request.site_membership = membership
                        request.current_site_key = str(membership.site.id)
                    except SiteMembership.DoesNotExist:
                        request.site = self._get_default_site(request)
            else:
                # No site selected, use default
                request.site = self._get_default_site(request)

            return self.get_response(request)

    def _get_default_site(self, request):
        """Get the first available site for the user."""
        if request.is_global_admin:
            # Global admin can use any active site
            site = Site.objects.filter(is_active=True).first()
            if site:
                request.session["current_site_id"] = site.id
                request.current_site_key = str(site.id)
            return site

        # Regular user - get first site they have access to
        membership = (
            SiteMembership.objects.filter(user=request.user, site__is_active=True)
            .select_related("site")
            .first()
        )
        if membership:
            request.site_membership = membership
            request.session["current_site_id"] = membership.site.id
            request.current_site_key = str(membership.site.id)
            return membership.site
        return None
