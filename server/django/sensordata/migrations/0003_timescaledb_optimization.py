#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("sensordata", "0002_resource_hypertable"),
    ]

    operations = [
        migrations.RunSQL(
            sql=(
                "ALTER TABLE sensordata_resource SET ("
                "timescaledb.compress, "
                "timescaledb.compress_segmentby = "
                "'endpoint_id, resource_type_id, instance_id, resource_instance_id', "
                "timescaledb.compress_orderby = 'timestamp_created DESC'"
                ");",
                "SELECT add_compression_policy("
                "'sensordata_resource', "
                "compress_after => INTERVAL '7 days', "
                "if_not_exists => true"
                ");",
                "CREATE MATERIALIZED VIEW IF NOT EXISTS sensordata_resource_hourly "
                "WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS "
                "SELECT "
                "time_bucket(INTERVAL '1 hour', timestamp_created) AS bucket, "
                "endpoint_id, "
                "COUNT(*) AS value_count, "
                "MAX(timestamp_created) AS last_seen "
                "FROM sensordata_resource "
                "GROUP BY bucket, endpoint_id "
                "WITH NO DATA;",
                "SELECT add_continuous_aggregate_policy("
                "'sensordata_resource_hourly', "
                "start_offset => NULL, "
                "end_offset => INTERVAL '1 hour', "
                "schedule_interval => INTERVAL '15 minutes', "
                "if_not_exists => true"
                ");",
                "CREATE MATERIALIZED VIEW IF NOT EXISTS sensordata_resource_daily "
                "WITH (timescaledb.continuous, timescaledb.materialized_only = false) AS "
                "SELECT "
                "time_bucket(INTERVAL '1 day', bucket) AS bucket, "
                "endpoint_id, "
                "SUM(value_count)::bigint AS value_count, "
                "MAX(last_seen) AS last_seen "
                "FROM sensordata_resource_hourly "
                "GROUP BY 1, endpoint_id "
                "WITH NO DATA;",
                "SELECT add_continuous_aggregate_policy("
                "'sensordata_resource_daily', "
                "start_offset => NULL, "
                "end_offset => INTERVAL '1 day', "
                "schedule_interval => INTERVAL '1 hour', "
                "if_not_exists => true"
                ");",
            ),
            reverse_sql=(
                "SELECT remove_continuous_aggregate_policy("
                "'sensordata_resource_daily', if_exists => true"
                ");",
                "SELECT remove_continuous_aggregate_policy("
                "'sensordata_resource_hourly', if_exists => true"
                ");",
                "DROP MATERIALIZED VIEW IF EXISTS sensordata_resource_daily;",
                "DROP MATERIALIZED VIEW IF EXISTS sensordata_resource_hourly;",
                "SELECT remove_compression_policy('sensordata_resource', if_exists => true);",
                "ALTER TABLE sensordata_resource SET (timescaledb.compress = false);",
            ),
        ),
    ]
