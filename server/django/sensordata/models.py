#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models.lookups import LessThanOrEqual
from django.utils import timezone


class Site(models.Model):
    """Represents an internal organizational grouping within one deployment."""

    name = models.CharField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class SiteMembership(models.Model):
    """Links users to sites with specific roles and permissions."""

    PERMISSION_FIELDS = (
        "can_view_overview",
        "can_view_firmware",
        "can_view_data_analysis",
        "can_manage_firmware",
        "can_perform_operations",
        "can_manage_devices",
    )

    class Role(models.TextChoices):
        ADMIN = "ADMIN", "Site Admin"
        USER = "USER", "Site User"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="site_memberships"
    )
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=20, choices=Role, default=Role.USER)

    # Feature-based permissions
    can_view_overview = models.BooleanField(default=True)
    can_view_firmware = models.BooleanField(default=False)
    can_view_data_analysis = models.BooleanField(default=True)

    # Operational permissions
    can_manage_firmware = models.BooleanField(default=False)  # Upload/delete firmware
    can_perform_operations = models.BooleanField(default=False)  # Write/Execute on devices
    can_manage_devices = models.BooleanField(default=False)  # Transfer devices between sites

    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "site"],
                name="unique_site_membership",
                violation_error_message="This user already has a membership for the selected site.",
            )
        ]
        ordering = ["-joined_at"]

    def __str__(self):
        return f"{self.user.username} - {self.site.name} ({self.role})"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._explicit_permission_fields = {
            field_name for field_name in self.PERMISSION_FIELDS if field_name in kwargs
        }
        super().__init__(*args, **kwargs)

    def is_admin(self):
        return self.role == self.Role.ADMIN

    def is_global_admin(self):
        """Global admins are identified by is_superuser flag."""
        return self.user.is_superuser

    def apply_role_defaults(self, preserve_explicit: bool = False) -> None:
        """Apply the default permission set for the current role."""
        permission_defaults = {
            "can_view_overview": True,
            "can_view_data_analysis": True,
        }

        if self.role == self.Role.ADMIN:
            permission_defaults.update(
                {
                    "can_view_firmware": True,
                    "can_manage_firmware": True,
                    "can_perform_operations": True,
                    "can_manage_devices": False,
                }
            )
        else:
            permission_defaults.update(
                {
                    "can_view_firmware": False,
                    "can_manage_firmware": False,
                    "can_perform_operations": False,
                    "can_manage_devices": False,
                }
            )

        for field_name, default_value in permission_defaults.items():
            if preserve_explicit and field_name in self._explicit_permission_fields:
                continue
            setattr(self, field_name, default_value)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and kwargs.get("update_fields") is None:
            self.apply_role_defaults(preserve_explicit=True)
        super().save(*args, **kwargs)


class Endpoint(models.Model):
    """Represents a specific device in the IoT ecosystem."""

    endpoint = models.CharField(max_length=255, unique=True)
    registered = models.BooleanField(default=False)
    last_registration_event_at = models.DateTimeField(null=True, blank=True)
    lifetime = models.PositiveIntegerField(
        null=True, blank=True, help_text="Registration lifetime in seconds"
    )
    binding_mode = models.CharField(
        max_length=8,
        blank=True,
        default="",
        db_default="",
        help_text="LwM2M binding letters; Q = queue mode",
    )
    last_seen_at = models.DateTimeField(
        null=True, blank=True, help_text="Last registration or data received from the endpoint"
    )
    site = models.ForeignKey(
        Site, on_delete=models.PROTECT, related_name="endpoints", null=True, blank=True
    )

    @property
    def uses_queue_mode(self) -> bool:
        return "Q" in self.binding_mode

    def __str__(self):
        return Path(self.endpoint).name


class ResourceType(models.Model):
    """Map LwM2M object/resource IDs to human-readable names and data types."""

    TIME = "TIME"
    STRING = "STRING"
    OPAQUE = "OPAQUE"
    INTEGER = "INTEGER"
    FLOAT = "FLOAT"
    BOOLEAN = "BOOLEAN"

    TYPE_CHOICES = [
        (TIME, "int_value"),
        (STRING, "str_value"),
        (INTEGER, "int_value"),
        (FLOAT, "float_value"),
        (BOOLEAN, "int_value"),
        (OPAQUE, "binary_value"),
    ]

    object_id = models.IntegerField()
    resource_id = models.IntegerField()
    name = models.CharField(max_length=255)
    data_type = models.CharField(max_length=50, choices=TYPE_CHOICES)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["object_id", "resource_id"], name="unique_resource_type_path"
            )
        ]

    def __str__(self):
        return f"{self.object_id}/{self.resource_id} - {self.name}"

    def get_value_field(self):
        return dict(ResourceType.TYPE_CHOICES).get(self.data_type)


class Event(models.Model):
    """
    Represents a significant event in the system that is associated with an
    endpoint and various resources.
    """

    endpoint = models.ForeignKey(Endpoint, on_delete=models.PROTECT)
    event_type = models.CharField(max_length=100)
    time = models.DateTimeField(auto_now_add=True, blank=True)

    def __str__(self):
        return f"{self.endpoint} - {self.event_type} - {self.time}"


class Resource(models.Model):
    """Stores individual resource data, such as sensor readings, from an endpoint."""

    pk = models.CompositePrimaryKey(
        "endpoint",
        "resource_type",
        "instance_id",
        "resource_instance_id",
        "timestamp_created",
    )
    endpoint = models.ForeignKey(Endpoint, on_delete=models.PROTECT, db_index=False)
    resource_type = models.ForeignKey(ResourceType, on_delete=models.PROTECT)
    instance_id = models.IntegerField(default=0)
    resource_instance_id = models.IntegerField(default=-1)
    event = models.ForeignKey(
        Event, on_delete=models.PROTECT, null=True, blank=True, related_name="resources"
    )
    int_value = models.BigIntegerField(null=True, blank=True)
    float_value = models.FloatField(null=True, blank=True)
    str_value = models.TextField(null=True, blank=True)
    binary_value = models.BinaryField(null=True, blank=True)
    timestamp_created = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(instance_id__gte=0, instance_id__lte=65534),
                name="resource_object_instance_id_range",
            ),
            models.CheckConstraint(
                condition=models.Q(resource_instance_id__gte=-1, resource_instance_id__lte=65534),
                name="resource_resource_instance_id_range",
            ),
            models.CheckConstraint(
                condition=LessThanOrEqual(
                    models.Func(
                        "int_value",
                        "float_value",
                        "str_value",
                        "binary_value",
                        function="num_nonnulls",
                        output_field=models.IntegerField(),
                    ),
                    models.Value(1),
                ),
                name="resource_at_most_one_value",
            ),
        ]

    def __str__(self):
        return f"{self.endpoint} - {self.resource_type} - {self.timestamp_created}"

    def get_value(self):
        value_field = self.resource_type.get_value_field()
        if value_field:
            return getattr(self, value_field)
        return None

    def get_binary_size(self) -> int | None:
        """Return the byte length of binary_value, or None if not set."""
        if self.binary_value is not None:
            return len(self.binary_value)
        return None


class EndpointOperation(models.Model):
    """Operation to be performed on an endpoint."""

    class Status(models.TextChoices):
        SENDING = "SENDING"
        QUEUED = "QUEUED"
        CONFIRMED = "CONFIRMED"
        FAILED = "FAILED"
        AMBIGUOUS = "AMBIGUOUS"
        CANCELLED = "CANCELLED"

    endpoint = models.ForeignKey(Endpoint, on_delete=models.PROTECT)
    resource_type = models.ForeignKey(ResourceType, on_delete=models.PROTECT)
    instance_id = models.IntegerField(default=0, help_text="Object instance the operation targets")
    int_value = models.BigIntegerField(null=True, blank=True)
    float_value = models.FloatField(null=True, blank=True)
    str_value = models.TextField(null=True, blank=True)
    binary_value = models.BinaryField(null=True, blank=True)
    operation_type = models.CharField(max_length=100)
    status = models.CharField(
        max_length=100,
        choices=Status,
        default=Status.QUEUED,
    )
    transmit_counter = models.IntegerField(default=0)
    timestamp_created = models.DateTimeField(auto_now_add=True, blank=True)
    last_attempt = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(instance_id__gte=0, instance_id__lte=65534),
                name="endpointoperation_instance_id_range",
            ),
            models.CheckConstraint(
                condition=LessThanOrEqual(
                    models.Func(
                        "int_value",
                        "float_value",
                        "str_value",
                        "binary_value",
                        function="num_nonnulls",
                        output_field=models.IntegerField(),
                    ),
                    models.Value(1),
                ),
                name="endpointoperation_at_most_one_value",
            ),
        ]

    def __str__(self):
        return f"{self.endpoint} - {self.resource_type} - {self.operation_type} - {self.status}"

    def get_value(self):
        value_field = self.resource_type.get_value_field()
        if value_field:
            return getattr(self, value_field)
        return None


class Firmware(models.Model):
    """Represents a firmware update file that can be downloaded by an endpoint."""

    version = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Upload to MEDIA_ROOT
    binary = models.FileField()
    is_deleted = models.BooleanField(default=False, help_text="Soft delete flag")

    # Limit the binary file size to 1 MB
    def clean(self):
        super().clean()
        max_size = 1 * 1024 * 1024

        if self.binary and self.binary.size > max_size:
            raise ValidationError("The file size must be under 1 MB.")

    def get_package_uri(self) -> str:
        """Build the LwM2M 5/0/1 Package URI using FIRMWARE_BASE_URL if set."""
        rel_url = self.binary.url
        base = getattr(settings, "FIRMWARE_BASE_URL", "").rstrip("/")
        if not base:
            return rel_url
        if not rel_url.startswith("/"):
            rel_url = f"/{rel_url}"
        return f"{base}{rel_url}"

    def __str__(self):
        return Path(self.version).name


class FirmwareUpdate(models.Model):
    """Represents a firmware update operation for an endpoint."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        URI_SENT = "URI_SENT", "URI Sent"
        DOWNLOADING = "DOWNLOADING", "Downloading"
        DOWNLOADED = "DOWNLOADED", "Downloaded"
        UPDATING = "UPDATING", "Updating"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled"

    ACTIVE_STATUSES = (
        Status.PENDING,
        Status.URI_SENT,
        Status.DOWNLOADING,
        Status.DOWNLOADED,
        Status.UPDATING,
    )
    TERMINAL_STATUSES = (
        Status.SUCCEEDED,
        Status.FAILED,
        Status.CANCELLED,
    )

    class State(models.IntegerChoices):
        STATE_IDLE = 0, "IDLE"
        STATE_DOWNLOADING = 1, "DOWNLOADING"
        STATE_DOWNLOADED = 2, "DOWNLOADED"
        STATE_UPDATING = 3, "UPDATING"

    class Result(models.IntegerChoices):
        RESULT_DEFAULT = 0, "DEFAULT"
        RESULT_SUCCESS = 1, "SUCCESS"
        RESULT_NO_STORAGE = 2, "NO STORAGE"
        RESULT_OUT_OF_MEM = 3, "OUT OF MEMORY"
        RESULT_CONNECTION_LOST = 4, "CONNECTION LOST"
        RESULT_INTEGRITY_FAILED = 5, "INTEGRITY FAILED"
        RESULT_UNSUP_FW = 6, "UNSUPPORTED FIRMWARE"
        RESULT_INVALID_URI = 7, "INVALID URI"
        RESULT_UPDATE_FAILED = 8, "UPDATE FAILED"
        RESULT_UNSUP_PROTO = 9, "UNSUPPORTED PROTOCOL"

    endpoint = models.ForeignKey(Endpoint, on_delete=models.PROTECT)
    firmware = models.ForeignKey(Firmware, on_delete=models.PROTECT)
    status = models.CharField(
        max_length=20,
        choices=Status,
        default=Status.PENDING,
    )
    state = models.IntegerField(choices=State, default=State.STATE_IDLE)
    result = models.IntegerField(choices=Result, default=Result.RESULT_DEFAULT)
    failure_reason = models.TextField(blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    timestamp_created = models.DateTimeField(auto_now_add=True, blank=True)
    timestamp_updated = models.DateTimeField(auto_now=True, blank=True)
    # The update is initiated with this resource (send URI)
    send_uri_operation = models.ForeignKey(
        EndpointOperation,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="send_uri_operation",
    )
    # Once the firmware is downloaded, the update is initiated with this resource
    execute_operation = models.ForeignKey(
        EndpointOperation,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="execute_operation",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["endpoint"],
                condition=models.Q(
                    status__in=[
                        "PENDING",
                        "URI_SENT",
                        "DOWNLOADING",
                        "DOWNLOADED",
                        "UPDATING",
                    ]
                ),
                name="unique_active_firmware_update_per_endpoint",
            )
        ]

    @property
    def is_active(self) -> bool:
        return self.status in self.ACTIVE_STATUSES

    def clean(self):
        super().clean()
        if self.firmware_id:
            if self.firmware.is_deleted:
                raise ValidationError("Cannot start an update with a deleted firmware.")
            if self.firmware.binary and len(self.firmware.get_package_uri()) > 255:
                raise ValidationError(
                    "Package URI length exceeds LwM2M 5/0/1 limit of 255 characters."
                )
        if not self.endpoint_id:
            return
        if self.status in self.ACTIVE_STATUSES:
            existing = FirmwareUpdate.objects.filter(
                endpoint_id=self.endpoint_id,
                status__in=self.ACTIVE_STATUSES,
            )
            if self.pk:
                existing = existing.exclude(pk=self.pk)
            if existing.exists():
                raise ValidationError("An active update with this endpoint already exists.")
