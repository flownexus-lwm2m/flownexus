#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import logging
from pathlib import Path

from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils import timezone

from core import audit
from core.audit import firmware_audit_metadata
from core.logging import actor_from_user

from .fota import cancel_firmware_update, start_firmware_update
from .models import (
    Endpoint,
    EndpointOperation,
    Event,
    EventResource,
    Firmware,
    FirmwareUpdate,
    Resource,
    ResourceType,
    Site,
    SiteMembership,
)
from .tasks import process_pending_operations

log = logging.getLogger("sensordata")


@admin.register(Endpoint)
class EndpointAdmin(admin.ModelAdmin):
    list_display = ("endpoint", "registered")
    search_fields = ("endpoint", "registered")
    readonly_fields = ("endpoint", "registered")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ResourceType)
class ResourceTypeAdmin(admin.ModelAdmin):
    list_display = ("object_id", "resource_id", "name", "data_type")
    search_fields = ("object_id", "resource_id", "name")

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class EventResourceInline(admin.TabularInline):
    model = EventResource
    extra = 0
    can_delete = False
    readonly_fields = ("resource",)


@admin.register(Resource)
class ResourceAdmin(admin.ModelAdmin):
    list_display = ("endpoint", "resource_type", "timestamp_created")
    search_fields = ("endpoint__endpoint", "resource_type__name")
    list_filter = ("endpoint__endpoint", "resource_type", "timestamp_created")
    readonly_fields = ("timestamp_created",)


@admin.register(Event)
class EventAdmin(admin.ModelAdmin):
    list_display = ("endpoint", "event_type", "time")
    search_fields = ("endpoint", "event_type")
    list_filter = ("endpoint", "event_type")
    readonly_fields = ("endpoint", "event_type", "time")
    inlines = [EventResourceInline]


@admin.register(EventResource)
class EventResourceAdmin(admin.ModelAdmin):
    list_display = ("event", "resource")
    search_fields = ("event__event_type", "resource__resource_type__name")
    list_filter = ("event", "resource__resource_type")
    readonly_fields = ("event", "resource")


@admin.register(EndpointOperation)
class EndpointOperationAdmin(admin.ModelAdmin):
    list_display = (
        "resource",
        "operation_type",
        "status",
        "timestamp_created",
        "transmit_counter",
        "last_attempt",
    )
    search_fields = ("resource__endpoint__endpoint", "operation_type", "status")
    list_filter = ("resource__resource_type", "operation_type", "status", "timestamp_created")
    readonly_fields = (
        "status",
        "timestamp_created",
        "transmit_counter",
        "last_attempt",
        "operation_type",
    )

    # "sesource" has to be setup during create, make read-only after that
    def get_readonly_fields(self, request, obj=None):
        if obj is not None:
            return ("resource",) + self.readonly_fields
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        # Update created timestamp, as we handle a manual entry.
        obj.timestamp_created = timezone.now()
        super().save_model(request, obj, form, change)

        if not change:
            audit.command_queued(obj, actor=actor_from_user(request.user))

        # Trigger the async task to process the operation
        process_pending_operations.delay(obj.resource.endpoint.endpoint)


@admin.register(Firmware)
class FirmwareAdmin(admin.ModelAdmin):
    list_display = ("version", "file_name", "file_link", "is_deleted", "created_at")
    list_filter = ("is_deleted", "created_at")
    search_fields = ("version",)

    @admin.display(description="File Name")
    def file_name(self, obj):
        return Path(obj.binary.name).name

    @admin.display(description="Relative DL-Link")
    def file_link(self, obj):
        return obj.binary.url

    # Override the get_form method to make the binary field read-only when
    # editing an existing record
    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if obj:
            form.base_fields["binary"].disabled = True
        form.base_fields["version"].help_text = (
            "The version field must match the binary firmware version."
            "that is reported to LwM2M Firmware Version field (3/0/3).<br>"
            "This identifier is used to confirm the new firmware after a reboot of the endpoint."
        )
        return form

    def save_model(self, request, obj, form, change):
        was_deleted = (
            Firmware.objects.filter(pk=obj.pk, is_deleted=True).exists() if change else False
        )
        super().save_model(request, obj, form, change)
        actor = actor_from_user(request.user)
        if not change:
            audit.firmware_uploaded(obj, actor=actor)
        elif obj.is_deleted and not was_deleted:
            audit.firmware_deleted(obj, soft=True, actor=actor)

    def delete_model(self, request, obj):
        meta = firmware_audit_metadata(obj)
        super().delete_model(request, obj)
        audit.firmware_deleted(meta, actor=actor_from_user(request.user))

    def delete_queryset(self, request, queryset):
        metas = [firmware_audit_metadata(obj) for obj in queryset]
        super().delete_queryset(request, queryset)
        actor = actor_from_user(request.user)
        for meta in metas:
            audit.firmware_deleted(meta, actor=actor)


@admin.register(FirmwareUpdate)
class FirmwareUpdateAdmin(admin.ModelAdmin):
    list_display = (
        "endpoint",
        "display_firmware",
        "status",
        "state",
        "result",
        "timestamp_created",
        "timestamp_updated",
    )
    search_fields = (
        "endpoint__endpoint",
        "firmware__version",
        "status",
        "state",
        "result",
    )
    list_filter = ("status", "state", "result", "timestamp_created", "timestamp_updated")
    readonly_fields = (
        "timestamp_created",
        "timestamp_updated",
        "completed_at",
        "status",
        "result",
        "state",
        "failure_reason",
        "send_uri_operation",
        "execute_operation",
    )
    actions = ["cancel_selected_updates"]

    @admin.action(description="Cancel selected active firmware updates")
    def cancel_selected_updates(self, request, queryset):
        cancelled = 0
        for fw_update in queryset.filter(status__in=FirmwareUpdate.ACTIVE_STATUSES):
            cancel_firmware_update(fw_update, reason=f"Cancelled by {request.user.username}")
            cancelled += 1
        self.message_user(request, f"Cancelled {cancelled} active firmware update(s).")

    @admin.display(description="Firmware")
    def display_firmware(self, obj):
        if obj.firmware.is_deleted:
            return f"{obj.firmware.version} (deleted)"
        return obj.firmware.version

    def save_model(self, request, obj, form, change):
        if not change:
            try:
                created = start_firmware_update(obj.endpoint, obj.firmware)
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
                return
            obj.pk = created.pk
            obj.send_uri_operation = created.send_uri_operation
            obj.status = created.status
        else:
            super().save_model(request, obj, form, change)

    def log_addition(self, request, obj, message):
        if obj.pk is None:
            return None
        return super().log_addition(request, obj, message)

    def response_add(self, request, obj, post_url_continue=None):
        if obj.pk is None:
            return HttpResponseRedirect(reverse("admin:sensordata_firmwareupdate_changelist"))
        return super().response_add(request, obj, post_url_continue=post_url_continue)


class SiteMembershipInline(admin.TabularInline):
    model = SiteMembership
    extra = 0
    autocomplete_fields = ["user"]
    readonly_fields = ("joined_at",)


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ("name", "is_active", "member_count", "endpoint_count", "created_at")
    search_fields = ("name", "description")
    list_filter = ("is_active", "created_at")
    inlines = [SiteMembershipInline]
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                member_count=Count("memberships", distinct=True),
                endpoint_count=Count("endpoints", distinct=True),
            )
        )

    @admin.display(description="Members", ordering="member_count")
    def member_count(self, obj):
        return obj.member_count

    @admin.display(description="Endpoints", ordering="endpoint_count")
    def endpoint_count(self, obj):
        return obj.endpoint_count

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if not change:
            audit.site_created(obj, actor=actor_from_user(request.user))

    def save_formset(self, request, form, formset, change):
        super().save_formset(request, form, formset, change)
        if formset.model is not SiteMembership:
            return
        actor = actor_from_user(request.user)
        for obj in formset.new_objects:
            audit.membership_event("created", obj, actor=actor)
        for obj, _ in formset.changed_objects:
            audit.membership_event("updated", obj, actor=actor)
        for obj in formset.deleted_objects:
            audit.membership_event("revoked", obj, actor=actor)


@admin.register(SiteMembership)
class SiteMembershipAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "site",
        "role",
        "can_view_overview",
        "can_view_firmware",
        "can_view_data_analysis",
        "can_manage_firmware",
        "can_perform_operations",
        "joined_at",
    )
    search_fields = ("user__username", "user__email", "site__name")
    list_filter = (
        "role",
        "site",
        "can_view_overview",
        "can_view_firmware",
        "can_view_data_analysis",
        "can_manage_firmware",
        "can_perform_operations",
    )
    autocomplete_fields = ["user", "site"]
    readonly_fields = ("joined_at",)
    fieldsets = (
        (None, {"fields": ("user", "site", "role")}),
        (
            "Feature Permissions",
            {"fields": ("can_view_overview", "can_view_firmware", "can_view_data_analysis")},
        ),
        (
            "Operational Permissions",
            {"fields": ("can_manage_firmware", "can_perform_operations", "can_manage_devices")},
        ),
        ("Metadata", {"fields": ("joined_at",)}),
    )

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        audit.membership_event(
            "updated" if change else "created", obj, actor=actor_from_user(request.user)
        )

    def delete_model(self, request, obj):
        super().delete_model(request, obj)
        audit.membership_event("revoked", obj, actor=actor_from_user(request.user))

    def delete_queryset(self, request, queryset):
        memberships = list(queryset.select_related("user", "site"))
        super().delete_queryset(request, queryset)
        actor = actor_from_user(request.user)
        for membership in memberships:
            audit.membership_event("revoked", membership, actor=actor)
