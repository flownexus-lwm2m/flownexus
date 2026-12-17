#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations, models


def normalize_objlnk(apps, schema_editor):
    ResourceType = apps.get_model("sensordata", "ResourceType")
    ResourceType.objects.filter(data_type="objlnk").update(data_type="OBJLNK")


class Migration(migrations.Migration):

    dependencies = [
        ("sensordata", "0013_fleet_snapshot_policies"),
    ]

    operations = [
        migrations.AddField(
            model_name="resourcetype",
            name="object_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=255),
        ),
        migrations.AddField(
            model_name="resourcetype",
            name="operations",
            field=models.CharField(blank=True, db_default="", default="", max_length=3),
        ),
        migrations.AddField(
            model_name="resourcetype",
            name="units",
            field=models.CharField(blank=True, db_default="", default="", max_length=50),
        ),
        migrations.AlterField(
            model_name="resourcetype",
            name="data_type",
            field=models.CharField(
                choices=[
                    ("TIME", "TIME"),
                    ("STRING", "STRING"),
                    ("INTEGER", "INTEGER"),
                    ("UNSIGNED_INTEGER", "UNSIGNED_INTEGER"),
                    ("FLOAT", "FLOAT"),
                    ("BOOLEAN", "BOOLEAN"),
                    ("OPAQUE", "OPAQUE"),
                    ("OBJLNK", "OBJLNK"),
                    ("CORELINK", "CORELINK"),
                    ("NONE", "NONE"),
                ],
                max_length=50,
            ),
        ),
        migrations.RunPython(normalize_objlnk, migrations.RunPython.noop),
    ]
