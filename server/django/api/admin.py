#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from core import audit
from core.logging import actor_from_user

from .models import ApiToken


@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ("prefix", "name", "site", "scope", "created_at", "expires_at", "revoked_at")
    list_filter = ("site", "scope")
    search_fields = ("prefix", "name", "site__name")
    readonly_fields = ("prefix", "created_at", "created_by", "revoked_at", "last_used_at")
    actions = ["revoke"]

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return self.readonly_fields
        return (*self.readonly_fields, "site", "scope", "expires_at")

    def has_delete_permission(self, request, obj=None) -> bool:
        return False

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        if db_field.name == "scope":
            kwargs["choices"] = ApiToken.allowed_scopes(request.user)
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    def save_model(self, request, obj, form, change):
        if change:
            super().save_model(request, obj, form, change)
            return
        if obj.scope in ApiToken.SUPERUSER_ONLY_SCOPES and not request.user.is_superuser:
            raise PermissionDenied("Only superusers can grant the firmware management scope.")
        raw = obj.generate_key()
        obj.created_by = request.user
        super().save_model(request, obj, form, change)
        audit.api_token_created(obj, actor=actor_from_user(request.user))
        messages.warning(request, f"Copy the token now, it is not shown again: {raw}")

    @admin.action(description="Revoke selected tokens")
    def revoke(self, request, queryset):
        for token in queryset.filter(revoked_at__isnull=True).select_related("site"):
            token.revoked_at = timezone.now()
            token.save(update_fields=["revoked_at"])
            audit.api_token_revoked(token, actor=actor_from_user(request.user))
