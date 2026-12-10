#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0005_modern_constraints_db_default"),
    ]

    operations = [
        migrations.AlterField(
            model_name="resource",
            name="int_value",
            field=models.BigIntegerField(blank=True, null=True),
        ),
    ]
