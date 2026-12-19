#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta

from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission

from core import audit
from core.logging import client_ip
from sensordata.services import Capability

from .models import TOKEN_PREFIX, ApiToken, hash_token

# Skip the last_used_at write while the stored value is this fresh
LAST_USED_RESOLUTION = timedelta(minutes=1)


class ApiTokenAuthentication(BaseAuthentication):
    """Authorization: Bearer fnx_... ; sets request.auth to the ApiToken."""

    keyword = "Bearer"

    def authenticate(self, request):
        parts = get_authorization_header(request).split()
        if not parts or parts[0].lower() != self.keyword.lower().encode():
            return None
        if len(parts) != 2:
            self._reject(request, "malformed_header", None)
        try:
            raw = parts[1].decode()
        except UnicodeDecodeError:
            self._reject(request, "malformed_header", None)
        if not raw.startswith(TOKEN_PREFIX):
            self._reject(request, "malformed_token", None)

        token = ApiToken.objects.select_related("site").filter(key_hash=hash_token(raw)).first()
        if token is None:
            self._reject(request, "unknown_token", None)
        now = timezone.now()
        if not token.is_usable(now):
            self._reject(request, "revoked_or_expired", token)
        if token.last_used_at is None or token.last_used_at < now - LAST_USED_RESOLUTION:
            ApiToken.objects.filter(pk=token.pk).update(last_used_at=now)
        return (AnonymousUser(), token)

    def authenticate_header(self, request) -> str:
        return f'{self.keyword} realm="api"'

    @staticmethod
    def _reject(request, reason: str, token: ApiToken | None):
        audit.api_token_rejected(reason, token=token, remote_addr=client_ip(request))
        raise AuthenticationFailed("Invalid or expired API token.")


class HasApiToken(BasePermission):
    def has_permission(self, request, view) -> bool:
        return isinstance(request.auth, ApiToken)


def require_capability(
    capability: Capability,
    *,
    methods: tuple[str, ...] = ("POST", "PUT", "PATCH", "DELETE"),
) -> type[BasePermission]:
    """Enforce a token capability on mutating methods before parsing the request body."""

    class HasCapability(BasePermission):
        def has_permission(self, request, view) -> bool:
            if request.method not in methods:
                return True
            return (
                isinstance(request.auth, ApiToken)
                and capability in request.auth.principal().capabilities
            )

    return HasCapability
