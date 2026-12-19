#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import hashlib
import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from sensordata.models import Site
from sensordata.services import Capability, Principal

TOKEN_PREFIX = "fnx_"
# Characters after TOKEN_PREFIX that identify a token in lists and logs
VISIBLE_CHARS = 8


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class ApiToken(models.Model):
    """Bearer token of one site for /api/v1/; only the SHA-256 hash is stored."""

    class Scope(models.TextChoices):
        READ = "read", _("Read")
        READ_WRITE = "read+write", _("Read and write")
        READ_WRITE_FIRMWARE = "read+write+firmware", _("Read, write, and firmware")

    SUPERUSER_ONLY_SCOPES = frozenset({Scope.READ_WRITE_FIRMWARE})

    SCOPE_CAPABILITIES = {
        Scope.READ: frozenset({Capability.READ}),
        Scope.READ_WRITE: frozenset({Capability.READ, Capability.OPERATE}),
        Scope.READ_WRITE_FIRMWARE: frozenset(
            {Capability.READ, Capability.OPERATE, Capability.MANAGE_FIRMWARE}
        ),
    }

    @classmethod
    def allowed_scopes(cls, user) -> list[tuple[str, str]]:
        if getattr(user, "is_superuser", False):
            return list(cls.Scope.choices)
        return [
            choice for choice in cls.Scope.choices if choice[0] not in cls.SUPERUSER_ONLY_SCOPES
        ]

    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="api_tokens")
    name = models.CharField(max_length=100, help_text="What the token is used for")
    scope = models.CharField(max_length=32, choices=Scope, default=Scope.READ)
    prefix = models.CharField(max_length=20, editable=False)
    key_hash = models.CharField(max_length=64, unique=True, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, editable=False
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True, editable=False)
    last_used_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "API token"

    def __str__(self) -> str:
        return f"{self.prefix}… ({self.site.name}, {self.name})"

    def generate_key(self) -> str:
        """Set a new random key and return it; the caller shows it once."""
        raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
        self.prefix = raw[: len(TOKEN_PREFIX) + VISIBLE_CHARS]
        self.key_hash = hash_token(raw)
        return raw

    @property
    def actor(self) -> str:
        return f"token:{self.prefix}"

    def is_usable(self, now=None) -> bool:
        now = now or timezone.now()
        if self.revoked_at is not None or not self.site.is_active:
            return False
        return self.expires_at is None or now < self.expires_at

    def principal(self) -> Principal:
        return Principal.for_site_token(
            site_id=self.site_id,
            capabilities=self.SCOPE_CAPABILITIES[self.Scope(self.scope)],
            actor=self.actor,
            api_token_id=self.pk,
        )
