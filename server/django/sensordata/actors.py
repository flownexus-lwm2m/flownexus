#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Who started an operation or a firmware update."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.logging import actor_from_user

from .models import ActorRole, SiteMembership

SYSTEM = "system"


@dataclass(frozen=True)
class Actor:
    """A user with the role at the time of the action, an API token, or the system."""

    user: Any = None
    role: str = ""
    api_token_id: int | None = None
    label: str = SYSTEM

    @classmethod
    def for_user(cls, user, site_id: int | None) -> Actor:
        if user.is_superuser:
            role = ActorRole.SUPERUSER
        else:
            role = (
                SiteMembership.objects.filter(user=user, site_id=site_id)
                .values_list("role", flat=True)
                .first()
            ) or ""
        return cls(user=user, role=role, label=actor_from_user(user))

    @classmethod
    def copied_from(cls, operation) -> Actor:
        if operation is None:
            return cls()
        return cls(
            user=operation.created_by,
            role=operation.created_by_role,
            api_token_id=operation.api_token_id,
            label=operation.actor or SYSTEM,
        )

    def operation_fields(self) -> dict[str, Any]:
        return {
            "created_by": self.user,
            "created_by_role": self.role,
            "api_token_id": self.api_token_id,
            "actor": self.label,
        }
