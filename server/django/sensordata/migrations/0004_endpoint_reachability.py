#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0003_timescaledb_optimization"),
    ]

    operations = [
        migrations.AddField(
            model_name="endpoint",
            name="binding_mode",
            field=models.CharField(
                blank=True,
                db_default="",
                default="",
                help_text="LwM2M binding letters; Q = queue mode",
                max_length=8,
            ),
        ),
        migrations.AddField(
            model_name="endpoint",
            name="last_seen_at",
            field=models.DateTimeField(
                blank=True,
                help_text="Last registration or data received from the endpoint",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="endpoint",
            name="lifetime",
            field=models.PositiveIntegerField(
                blank=True, help_text="Registration lifetime in seconds", null=True
            ),
        ),
    ]
