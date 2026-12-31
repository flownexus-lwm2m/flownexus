#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import math
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models.lookups import LessThanOrEqual
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.timezones import is_time_zone

DEFAULT_SITE_NAME = "Default"


class Site(models.Model):
    """Represents an internal organizational grouping within one deployment.

    Exactly one active site is the default site: new endpoints join it, and its
    members sort them into the other sites.
    """

    name = models.CharField(max_length=255, unique=True)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)
    is_default = models.BooleanField(
        default=False,
        db_default=False,
        editable=False,
        help_text="New endpoints join this site.",
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True),
                name="single_default_site",
            ),
            models.CheckConstraint(
                condition=models.Q(is_default=False) | models.Q(is_active=True),
                name="default_site_active",
                violation_error_message="The default site cannot be deactivated.",
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        if self.is_default and not self.is_active:
            raise ValidationError({"is_active": _("The default site cannot be deactivated.")})

    @classmethod
    def default(cls) -> Site:
        """Return the default site; a missing one is created, or adopted by its name."""
        site = cls.objects.filter(is_default=True).first()
        if site is None:
            site, _ = cls.objects.update_or_create(
                name=DEFAULT_SITE_NAME, defaults={"is_default": True, "is_active": True}
            )
        return site


class SiteMembership(models.Model):
    """Grants a user a role in a site and, optionally, access to the fleet UI."""

    class Role(models.TextChoices):
        VIEWER = "VIEWER", _("Viewer")
        OPERATOR = "OPERATOR", _("Operator")
        ADMIN = "ADMIN", _("Admin")

    ROLE_ORDER = (Role.VIEWER, Role.OPERATOR, Role.ADMIN)

    # Compatibility permission names mapped to roles for existing callers.
    LEGACY_PERMISSION_MIN_ROLE = {
        "can_view_overview": Role.VIEWER,
        "can_view_firmware": Role.VIEWER,
        "can_view_data_analysis": Role.VIEWER,
        "can_perform_operations": Role.OPERATOR,
        "can_manage_firmware": Role.ADMIN,
    }
    PERMISSION_FIELDS = tuple(LEGACY_PERMISSION_MIN_ROLE)

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="site_memberships"
    )
    site = models.ForeignKey(Site, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=20, choices=Role, default=Role.VIEWER)
    fleet_access = models.BooleanField(
        default=False,
        help_text="Use the fleet UI for this site; without it, only customer apps.",
    )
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

    @classmethod
    def roles_at_least(cls, role: str) -> list[str]:
        """Return the role and every role that includes its rights."""
        return [str(r) for r in cls.ROLE_ORDER[cls.ROLE_ORDER.index(role) :]]

    @classmethod
    def roles_with_permission(cls, permission_name: str) -> list[str]:
        return cls.roles_at_least(cls.LEGACY_PERMISSION_MIN_ROLE[permission_name])

    def has_role(self, role: str) -> bool:
        return self.role in self.roles_at_least(role)

    def is_admin(self) -> bool:
        return self.role == self.Role.ADMIN

    def is_global_admin(self):
        """Global admins are identified by is_superuser flag."""
        return self.user.is_superuser

    def has_legacy_permission(self, permission_name: str) -> bool:
        """Compatibility check mapping legacy permission names to fleet_access + role."""
        return self.fleet_access and self.role in self.roles_with_permission(permission_name)

    can_view_overview = property(lambda self: self.has_legacy_permission("can_view_overview"))
    can_view_firmware = property(lambda self: self.has_legacy_permission("can_view_firmware"))
    can_view_data_analysis = property(
        lambda self: self.has_legacy_permission("can_view_data_analysis")
    )
    can_perform_operations = property(
        lambda self: self.has_legacy_permission("can_perform_operations")
    )
    can_manage_firmware = property(lambda self: self.has_legacy_permission("can_manage_firmware"))


def language_choices():
    return settings.LANGUAGES


def validate_time_zone(value):
    if value and not is_time_zone(value):
        raise ValidationError(_("Choose a valid time zone."), code="invalid_time_zone")


class UserProfile(models.Model):
    """Per-user UI preferences; empty values follow the browser."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile"
    )
    language = models.CharField(
        max_length=10, choices=language_choices, null=True, blank=True, default=None
    )
    time_zone = models.CharField(
        max_length=64, null=True, blank=True, default=None, validators=[validate_time_zone]
    )

    def __str__(self):
        return f"{self.user.get_username()} profile"

    @classmethod
    def of(cls, user) -> UserProfile | None:
        """Return the stored profile without creating one."""
        return cls.objects.filter(user=user).first()


class Endpoint(models.Model):
    """Represents a specific device in the IoT ecosystem."""

    class TransportSecurity(models.TextChoices):
        DTLS_X509 = "dtls_x509", "DTLS (X.509)"
        PLAINTEXT = "plaintext", "Plaintext"

    endpoint = models.CharField(max_length=255, unique=True)
    registered = models.BooleanField(default=False)
    last_registration_event_at = models.DateTimeField(null=True, blank=True)
    last_registered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Last registration or registration update time",
    )
    last_unregistered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Last deregistration or expiry time",
    )
    last_unregistered_expired = models.BooleanField(
        null=True,
        blank=True,
        help_text="True if the last deregistration was a lifetime expiry, False for explicit "
        "deregistration, null if unknown",
    )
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
    transport_security = models.CharField(
        max_length=16,
        choices=TransportSecurity.choices,
        blank=True,
        default="",
        db_default="",
        help_text="Transport of the newest registration or Send; empty if unknown. "
        "Once dtls_x509, plaintext traffic of the endpoint is rejected.",
    )
    site = models.ForeignKey(Site, on_delete=models.PROTECT, related_name="endpoints")
    firmware_version = models.TextField(
        blank=True,
        default="",
        db_default="",
        editable=False,
        help_text="Newest reported 3/0/3",
    )
    firmware_version_key = models.TextField(
        blank=True,
        default="",
        db_default="",
        editable=False,
        help_text="Sort key of firmware_version",
    )
    device_object_read_at = models.DateTimeField(
        null=True, blank=True, editable=False, help_text="Last successful read of /3"
    )
    device_object_read_attempted_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="Start of the last read of /3; null if deferred",
    )
    device_object_read_queued_at = models.DateTimeField(
        null=True,
        blank=True,
        editable=False,
        help_text="Time read_device_object was enqueued; null once it has started",
    )
    device_object_read_owed = models.BooleanField(
        default=False,
        db_default=False,
        editable=False,
        help_text="True if /3 must be read at the next contact of the Queue Mode device",
    )

    @property
    def uses_queue_mode(self) -> bool:
        return "Q" in self.binding_mode

    @property
    def effective_last_registered_at(self):
        """Last registration or update time, falling back for legacy registered rows."""
        if self.last_registered_at is not None:
            return self.last_registered_at
        if self.registered:
            return self.last_registration_event_at
        return None

    def __str__(self):
        return Path(self.endpoint).name


class ResourceType(models.Model):
    """Map LwM2M object/resource IDs to human-readable names and data types."""

    TIME = "TIME"
    STRING = "STRING"
    OPAQUE = "OPAQUE"
    INTEGER = "INTEGER"
    UNSIGNED_INTEGER = "UNSIGNED_INTEGER"
    FLOAT = "FLOAT"
    BOOLEAN = "BOOLEAN"
    OBJLNK = "OBJLNK"
    CORELINK = "CORELINK"
    NONE = "NONE"

    # Value column per data type; NONE (executable resources) stores no value.
    VALUE_FIELDS = {
        TIME: "int_value",
        STRING: "str_value",
        INTEGER: "int_value",
        UNSIGNED_INTEGER: "int_value",
        FLOAT: "float_value",
        BOOLEAN: "int_value",
        OPAQUE: "binary_value",
        OBJLNK: "str_value",
        CORELINK: "str_value",
        NONE: None,
    }
    TYPE_CHOICES = [(data_type, data_type) for data_type in VALUE_FIELDS]

    object_id = models.IntegerField()
    resource_id = models.IntegerField()
    name = models.CharField(max_length=255)
    object_name = models.CharField(max_length=255, blank=True, default="", db_default="")
    data_type = models.CharField(max_length=50, choices=TYPE_CHOICES)
    operations = models.CharField(max_length=3, blank=True, default="", db_default="")
    units = models.CharField(max_length=50, blank=True, default="", db_default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["object_id", "resource_id"], name="unique_resource_type_path"
            )
        ]

    def __str__(self):
        return f"{self.object_id}/{self.resource_id} - {self.name}"

    def get_value_field(self):
        return ResourceType.VALUE_FIELDS.get(self.data_type)

    @property
    def readable(self) -> bool:
        return "R" in self.operations

    @property
    def writable(self) -> bool:
        return (
            "W" in self.operations
            and self.get_value_field() is not None
            and self.data_type not in (self.OBJLNK, self.CORELINK)
        )

    @property
    def executable(self) -> bool:
        return "E" in self.operations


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
    resource_type = models.ForeignKey(ResourceType, on_delete=models.PROTECT, db_index=False)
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
        indexes = [
            models.Index(
                fields=["endpoint", "-timestamp_created"], name="resource_endpoint_time_idx"
            )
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


class LatestResource(models.Model):
    """Newest Resource row per resource (instance), maintained by sensordata.latest."""

    pk = models.CompositePrimaryKey(
        "endpoint", "resource_type", "instance_id", "resource_instance_id"
    )
    endpoint = models.ForeignKey(Endpoint, on_delete=models.CASCADE, db_index=False)
    resource_type = models.ForeignKey(ResourceType, on_delete=models.PROTECT)
    instance_id = models.IntegerField(default=0)
    resource_instance_id = models.IntegerField(default=-1)
    int_value = models.BigIntegerField(null=True, blank=True)
    float_value = models.FloatField(null=True, blank=True)
    str_value = models.TextField(null=True, blank=True)
    binary_value = models.BinaryField(null=True, blank=True)
    timestamp_created = models.DateTimeField()

    get_value = Resource.get_value

    def __str__(self):
        return f"{self.endpoint} - {self.resource_type} - {self.timestamp_created}"


class FleetReachabilitySnapshot(models.Model):
    """Endpoint counts per fleet state of one site at one sample time (TimescaleDB hypertable)."""

    pk = models.CompositePrimaryKey("site", "captured_at")
    site = models.ForeignKey(Site, on_delete=models.CASCADE, db_index=False)
    captured_at = models.DateTimeField()
    total = models.PositiveIntegerField(default=0)
    online = models.PositiveIntegerField(default=0)
    sleeping = models.PositiveIntegerField(default=0)
    offline = models.PositiveIntegerField(default=0)
    never = models.PositiveIntegerField(default=0)
    anomalies = models.PositiveIntegerField(default=0)


class FleetFirmwareSnapshot(models.Model):
    """Endpoints per reported firmware version of one site at one sample time (hypertable).

    An empty firmware_version counts the endpoints that never reported 3/0/3.
    """

    pk = models.CompositePrimaryKey("site", "firmware_version", "captured_at")
    site = models.ForeignKey(Site, on_delete=models.CASCADE, db_index=False)
    firmware_version = models.TextField(blank=True, default="")
    captured_at = models.DateTimeField()
    endpoint_count = models.PositiveIntegerField(default=0)


class ActorRole(models.TextChoices):
    VIEWER = "VIEWER", _("Viewer")
    OPERATOR = "OPERATOR", _("Operator")
    ADMIN = "ADMIN", _("Admin")
    SUPERUSER = "SUPERUSER", _("Superuser")


class EndpointOperation(models.Model):
    """Operation to be performed on an endpoint."""

    class Status(models.TextChoices):
        SENDING = "SENDING"
        QUEUED = "QUEUED"
        CONFIRMED = "CONFIRMED"
        FAILED = "FAILED"
        AMBIGUOUS = "AMBIGUOUS"
        CANCELLED = "CANCELLED"

    READ = "read"

    endpoint = models.ForeignKey(Endpoint, on_delete=models.PROTECT)
    resource_type = models.ForeignKey(ResourceType, on_delete=models.PROTECT, null=True)
    object_id = models.IntegerField(
        null=True, editable=False, help_text="Object of a Read of a whole object instance"
    )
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
    failure_reason = models.TextField(default="", db_default="", blank=True)
    coap_code = models.CharField(max_length=16, default="", db_default="", blank=True)
    duration_ms = models.FloatField(null=True, blank=True)
    timestamp_created = models.DateTimeField(auto_now_add=True, blank=True)
    last_attempt = models.DateTimeField(null=True, blank=True)
    timestamp_confirmed = models.DateTimeField(null=True, blank=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_by_role = models.CharField(
        max_length=20, choices=ActorRole, default="", db_default="", editable=False
    )
    api_token = models.ForeignKey(
        "api.ApiToken", on_delete=models.SET_NULL, null=True, editable=False, related_name="+"
    )
    actor = models.CharField(max_length=255, default="", db_default="", editable=False)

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
            models.CheckConstraint(
                condition=models.Q(resource_type__isnull=False, object_id__isnull=True)
                | models.Q(
                    resource_type__isnull=True, object_id__isnull=False, operation_type="read"
                ),
                name="endpointoperation_one_target",
            ),
        ]

    def __str__(self):
        target = self.resource_type or self.target_path
        return f"{self.endpoint} - {target} - {self.operation_type} - {self.status}"

    @property
    def is_read(self) -> bool:
        return self.operation_type == self.READ

    @property
    def target_path(self) -> str:
        """LwM2M path without a leading slash: a resource, or the instance of an instance Read."""
        if self.resource_type is None:
            return f"{self.object_id}/{self.instance_id}"
        rt = self.resource_type
        return f"{rt.object_id}/{self.instance_id}/{rt.resource_id}"

    def get_value(self):
        value_field = self.resource_type.get_value_field() if self.resource_type else None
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
        VERIFYING = "VERIFYING", "Verifying"
        SUCCEEDED = "SUCCEEDED", "Succeeded"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled"

    ACTIVE_STATUSES = (
        Status.PENDING,
        Status.URI_SENT,
        Status.DOWNLOADING,
        Status.DOWNLOADED,
        Status.UPDATING,
        Status.VERIFYING,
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
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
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
                        "VERIFYING",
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


class Observation(models.Model):
    """An LwM2M observation a user or an API token wants active in Leshan."""

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        ACTIVE = "ACTIVE", "Active"
        FAILED = "FAILED", "Failed"

    PERIODS = ("pmin", "pmax")
    THRESHOLDS = ("gt", "lt", "st")

    endpoint = models.ForeignKey(Endpoint, on_delete=models.CASCADE, related_name="observations")
    path = models.CharField(max_length=32, help_text="Object instance or resource, /3303/0/5700")
    pmin = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    pmax = models.PositiveIntegerField(null=True, blank=True, validators=[MinValueValidator(1)])
    gt = models.FloatField(null=True, blank=True)
    lt = models.FloatField(null=True, blank=True)
    st = models.FloatField(null=True, blank=True)
    status = models.CharField(max_length=16, choices=Status, default=Status.PENDING)
    failure_reason = models.TextField(blank=True, default="")
    last_notification_at = models.DateTimeField(null=True, blank=True)
    timestamp_created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["endpoint", "path"], name="unique_observation_per_endpoint_path"
            )
        ]

    def __str__(self):
        return f"{self.endpoint} {self.path}"

    @property
    def attributes(self) -> dict[str, int | float | None]:
        """Notification attributes the path supports; thresholds need a resource."""
        is_resource = self.path.count("/") == 3
        names = self.PERIODS + self.THRESHOLDS if is_resource else self.PERIODS
        return {name: getattr(self, name) for name in names}

    def clean(self):
        super().clean()
        errors = {}
        for name in self.THRESHOLDS:
            value = getattr(self, name)
            if value is not None and not math.isfinite(value):
                errors[name] = _("Enter a number.")
        if self.pmin is not None and self.pmax is not None and self.pmin > self.pmax:
            errors["pmax"] = _("The maximum period is shorter than the minimum period.")
        if self.st is not None and self.st <= 0:
            errors["st"] = _("The step must be greater than 0.")
        elif self.lt is not None and self.gt is not None and not errors:
            if self.lt + 2 * (self.st or 0) >= self.gt:
                errors["gt"] = _("Must be greater than the lower threshold plus two steps.")
        if errors:
            raise ValidationError(errors)
