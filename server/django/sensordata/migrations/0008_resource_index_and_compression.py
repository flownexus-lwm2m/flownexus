#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("sensordata", "0007_backfill_latest_resource"),
    ]

    operations = [
        migrations.AlterField(
            model_name="resource",
            name="resource_type",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.PROTECT,
                to="sensordata.resourcetype",
            ),
        ),
        migrations.RunSQL(
            sql=(
                "SELECT set_chunk_time_interval('sensordata_resource', INTERVAL '1 day');",
                "SELECT remove_compression_policy('sensordata_resource', if_exists => true);",
                "SELECT add_compression_policy("
                "'sensordata_resource', "
                "compress_after => INTERVAL '2 days', "
                "if_not_exists => true"
                ");",
            ),
            reverse_sql=(
                "SELECT set_chunk_time_interval('sensordata_resource', INTERVAL '7 days');",
                "SELECT remove_compression_policy('sensordata_resource', if_exists => true);",
                "SELECT add_compression_policy("
                "'sensordata_resource', "
                "compress_after => INTERVAL '7 days', "
                "if_not_exists => true"
                ");",
            ),
        ),
    ]
