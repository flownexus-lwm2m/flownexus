#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations, models

LEGACY_FLAGS = (
    "can_view_overview",
    "can_view_firmware",
    "can_view_data_analysis",
    "can_manage_firmware",
    "can_perform_operations",
    "can_manage_devices",
)


def legacy_role(membership) -> str:
    """Map flags to the lowest role; firmware upload alone does not grant operations."""
    if membership.role == "ADMIN":
        return "ADMIN"
    if membership.can_perform_operations:
        return "OPERATOR"
    return "VIEWER"


def changed_rights(membership, role) -> bool:
    """Return whether the role grants or drops a right that the flags defined.

    Firmware read access is left out: every role reads firmware now.
    """
    granted = {
        "can_view_overview": True,
        "can_view_data_analysis": True,
        "can_perform_operations": role in ("OPERATOR", "ADMIN"),
        "can_manage_firmware": role == "ADMIN",
    }
    return any(getattr(membership, flag) != value for flag, value in granted.items())


def flags_to_roles(apps, schema_editor):
    SiteMembership = apps.get_model("sensordata", "SiteMembership")
    for membership in SiteMembership.objects.select_related("user", "site"):
        role = legacy_role(membership)
        if changed_rights(membership, role):
            print(
                f"\n  sensordata.0005: review {membership.user.username} in "
                f"{membership.site.name}: role {role}, rights differ from the old flags",
                end="",
            )
        membership.role = role
        membership.fleet_access = True
        membership.save(update_fields=["role", "fleet_access"])


def roles_to_flags(apps, schema_editor):
    SiteMembership = apps.get_model("sensordata", "SiteMembership")
    for membership in SiteMembership.objects.all():
        admin = membership.role == "ADMIN"
        operator = admin or membership.role == "OPERATOR"
        membership.role = "ADMIN" if admin else "USER"
        membership.can_view_overview = True
        membership.can_view_data_analysis = True
        membership.can_view_firmware = operator
        membership.can_manage_firmware = admin
        membership.can_perform_operations = operator
        membership.can_manage_devices = False
        membership.save()


class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0004_endpoint_reachability"),
    ]

    operations = [
        migrations.AddField(
            model_name="sitemembership",
            name="fleet_access",
            field=models.BooleanField(
                default=False,
                help_text="Use the fleet UI for this site; without it, only customer apps.",
            ),
        ),
        migrations.RunPython(flags_to_roles, roles_to_flags),
        *[
            migrations.RemoveField(model_name="sitemembership", name=flag)
            for flag in LEGACY_FLAGS
        ],
        migrations.AlterField(
            model_name="sitemembership",
            name="role",
            field=models.CharField(
                choices=[("VIEWER", "Viewer"), ("OPERATOR", "Operator"), ("ADMIN", "Admin")],
                default="VIEWER",
                max_length=20,
            ),
        ),
    ]
