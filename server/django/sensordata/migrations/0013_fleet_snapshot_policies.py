#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("sensordata", "0012_fleet_snapshots"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE sensordata_fleetreachabilitysnapshot SET ("
                "timescaledb.compress, "
                "timescaledb.compress_segmentby = 'site_id', "
                "timescaledb.compress_orderby = 'captured_at DESC'"
                ");",
                "SELECT add_compression_policy("
                "'sensordata_fleetreachabilitysnapshot', compress_after => INTERVAL '7 days', if_not_exists => true"
                ");",
                "SELECT add_retention_policy("
                "'sensordata_fleetreachabilitysnapshot', drop_after => INTERVAL '90 days', if_not_exists => true"
                ");",
                "ALTER TABLE sensordata_fleetfirmwaresnapshot SET ("
                "timescaledb.compress, "
                "timescaledb.compress_segmentby = 'site_id, firmware_version', "
                "timescaledb.compress_orderby = 'captured_at DESC'"
                ");",
                "SELECT add_compression_policy("
                "'sensordata_fleetfirmwaresnapshot', compress_after => INTERVAL '7 days', if_not_exists => true"
                ");",
                "SELECT add_retention_policy("
                "'sensordata_fleetfirmwaresnapshot', drop_after => INTERVAL '90 days', if_not_exists => true"
                ");",
            ),
            reverse_sql=(
                "SELECT remove_retention_policy('sensordata_fleetreachabilitysnapshot', if_exists => true);",
                "SELECT remove_compression_policy('sensordata_fleetreachabilitysnapshot', if_exists => true);",
                "ALTER TABLE sensordata_fleetreachabilitysnapshot SET (timescaledb.compress = false);",
                "SELECT remove_retention_policy('sensordata_fleetfirmwaresnapshot', if_exists => true);",
                "SELECT remove_compression_policy('sensordata_fleetfirmwaresnapshot', if_exists => true);",
                "ALTER TABLE sensordata_fleetfirmwaresnapshot SET (timescaledb.compress = false);",
            ),
        ),
    ]
