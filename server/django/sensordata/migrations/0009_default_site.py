#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations, models



def assign_to_default_site(apps, schema_editor):
    """Adopt an existing site named Default, as Site.default() does."""
    Site = apps.get_model("sensordata", "Site")
    Endpoint = apps.get_model("sensordata", "Endpoint")
    site, _ = Site.objects.update_or_create(
        name="Default", defaults={"is_default": True, "is_active": True}
    )
    moved = Endpoint.objects.filter(site__isnull=True).update(site=site)
    if moved:
        print(f"\n  Assigned {moved} endpoints without a site to site {site.name!r}.")


class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0008_resource_index_and_compression"),
    ]

    operations = [
        migrations.AddField(
            model_name="site",
            name="is_default",
            field=models.BooleanField(
                db_default=False,
                default=False,
                editable=False,
                help_text="New endpoints join this site.",
            ),
        ),
        migrations.AddConstraint(
            model_name="site",
            constraint=models.UniqueConstraint(
                condition=models.Q(is_default=True),
                fields=("is_default",),
                name="single_default_site",
            ),
        ),
        migrations.AddConstraint(
            model_name="site",
            constraint=models.CheckConstraint(
                condition=models.Q(is_default=False) | models.Q(is_active=True),
                name="default_site_active",
                violation_error_message="The default site cannot be deactivated.",
            ),
        ),
        migrations.RunPython(assign_to_default_site, migrations.RunPython.noop),
    ]
