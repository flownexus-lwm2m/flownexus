#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import django.db.models.deletion
from django.db import migrations, models


# Separate from 0009: PostgreSQL does not alter a table with pending trigger events of
# the data migration in the same transaction.
class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0009_default_site"),
    ]

    operations = [
        migrations.AlterField(
            model_name="endpoint",
            name="site",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="endpoints",
                to="sensordata.site",
            ),
        ),
    ]
