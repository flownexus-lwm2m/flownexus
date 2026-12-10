#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0001_initial"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                "CREATE EXTENSION IF NOT EXISTS timescaledb;",
                "SELECT create_hypertable("
                "'sensordata_resource', "
                "by_range('timestamp_created', INTERVAL '7 days')"
                ");",
            ),
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
