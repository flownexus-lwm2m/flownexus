#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import json
from datetime import UTC, datetime, timedelta

import pytest
from django.db import connection
from django.urls import reverse
from django.utils import timezone

from sensordata.factories import EndpointFactory, ResourceFactory, ResourceTypeFactory
from sensordata.models import Resource, ResourceType
from sensordata.queries import (
    bucketed_resource_counts,
    endpoint_telemetry_summary,
    firmware_distribution,
    latest_device_resources,
)


def _parse_json_config(raw: str | dict) -> dict:
    return raw if isinstance(raw, dict) else json.loads(raw)


def _refresh_aggregates(start: datetime | None = None, end: datetime | None = None) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            "CALL refresh_continuous_aggregate('sensordata_resource_hourly', %s, %s)",
            [start, end],
        )
        cursor.execute(
            "CALL refresh_continuous_aggregate('sensordata_resource_daily', %s, %s)",
            [start, end],
        )


@pytest.mark.django_db
class TestTimescaleOptimizationConfig:
    def test_compression_settings_and_policy_without_retention(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT compression_enabled "
                "FROM timescaledb_information.hypertables "
                "WHERE hypertable_name = 'sensordata_resource'"
            )
            assert cursor.fetchone() == (True,)

            cursor.execute(
                "SELECT attname, segmentby_column_index, orderby_column_index, orderby_asc "
                "FROM timescaledb_information.compression_settings "
                "WHERE hypertable_name = 'sensordata_resource' "
                "ORDER BY segmentby_column_index NULLS LAST, orderby_column_index NULLS LAST"
            )
            settings_rows = cursor.fetchall()

            cursor.execute(
                "SELECT proc_name, config "
                "FROM timescaledb_information.jobs "
                "WHERE hypertable_name = 'sensordata_resource' "
                "AND proc_name IN ('policy_compression', 'policy_retention')"
            )
            policy_rows = cursor.fetchall()

        assert settings_rows == [
            ("endpoint_id", 1, None, None),
            ("resource_type_id", 2, None, None),
            ("instance_id", 3, None, None),
            ("resource_instance_id", 4, None, None),
            ("timestamp_created", None, 1, False),
        ]
        assert len(policy_rows) == 1
        proc_name, raw_config = policy_rows[0]
        assert proc_name == "policy_compression"
        assert _parse_json_config(raw_config)["compress_after"] == "2 days"

    def test_default_timestamp_created_index_is_kept_and_redundant_fk_indexes_omitted(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'sensordata_resource'"
            )
            indexes = dict(cursor.fetchall())
        assert "sensordata_resource_timestamp_created_idx" in indexes
        assert not any(name.startswith("sensordata_resource_endpoint_id_") for name in indexes)
        assert not any(name.startswith("sensordata_resource_resource_type_id_") for name in indexes)

    def test_continuous_aggregates_and_refresh_policies(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT view_name, materialized_only "
                "FROM timescaledb_information.continuous_aggregates "
                "WHERE view_name IN ('sensordata_resource_hourly', 'sensordata_resource_daily') "
                "ORDER BY view_name"
            )
            caggs = cursor.fetchall()

            cursor.execute(
                "SELECT hypertable_name, schedule_interval, config "
                "FROM timescaledb_information.jobs "
                "WHERE proc_name = 'policy_refresh_continuous_aggregate' "
                "AND hypertable_name IN ("
                "'sensordata_resource_hourly', 'sensordata_resource_daily'"
                ") "
                "ORDER BY hypertable_name"
            )
            jobs = cursor.fetchall()

        assert caggs == [
            ("sensordata_resource_daily", False),
            ("sensordata_resource_hourly", False),
        ]
        jobs_by_name = {name: (interval, _parse_json_config(cfg)) for name, interval, cfg in jobs}
        assert jobs_by_name["sensordata_resource_hourly"][0] == timedelta(minutes=15)
        assert jobs_by_name["sensordata_resource_hourly"][1].get("start_offset") is None
        assert jobs_by_name["sensordata_resource_hourly"][1]["end_offset"] == "01:00:00"
        assert jobs_by_name["sensordata_resource_daily"][0] == timedelta(hours=1)
        assert jobs_by_name["sensordata_resource_daily"][1].get("start_offset") is None
        assert jobs_by_name["sensordata_resource_daily"][1]["end_offset"] == "1 day"


@pytest.mark.django_db(transaction=True)
class TestTimescaleCompressedChunksAndAggregates:
    def test_cached_send_inserts_into_compressed_chunk_and_deduplicates(self, leshan_client):
        ep = EndpointFactory(endpoint="urn:imei:compressed-cached-01")
        temp_rt = ResourceTypeFactory(
            object_id=3303, resource_id=5700, name="temperature", data_type=ResourceType.FLOAT
        )
        old_ts = datetime(2025, 6, 15, 10, 0, 0, tzinfo=UTC)
        cached_ts = old_ts + timedelta(minutes=30)

        try:
            ResourceFactory(
                endpoint=ep,
                resource_type=temp_rt,
                float_value=20.0,
                timestamp_created=old_ts,
            )

            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT show_chunks('sensordata_resource', older_than => %s::timestamptz)",
                    [old_ts + timedelta(days=14)],
                )
                chunks = [row[0] for row in cursor.fetchall()]
                assert chunks
                for chunk in chunks:
                    cursor.execute("SELECT compress_chunk(%s::regclass)", [chunk])

                cursor.execute(
                    "SELECT is_compressed FROM timescaledb_information.chunks "
                    "WHERE hypertable_name = 'sensordata_resource' "
                    "AND range_start <= %s AND range_end > %s",
                    [cached_ts, cached_ts],
                )
                assert cursor.fetchone() == (True,)

            ts_iso = cached_ts.isoformat().replace("+00:00", "Z")
            payload = {
                "ep": ep.endpoint,
                "transport_security": "plaintext",
                "val": [
                    {
                        ts_iso: {
                            "nodes": {
                                "/3303/0/5700": {
                                    "kind": "singleResource",
                                    "id": 5700,
                                    "type": "FLOAT",
                                    "value": "23.5",
                                }
                            }
                        }
                    }
                ],
            }
            url = reverse("post-timestamped-resource")
            res1 = leshan_client.post(url, data=payload, content_type="application/json")
            assert res1.status_code == 201

            # Duplicate retry with a different value at the same timestamp: first value wins
            dup_payload = {
                "ep": ep.endpoint,
                "transport_security": "plaintext",
                "val": [
                    {
                        ts_iso: {
                            "nodes": {
                                "/3303/0/5700": {
                                    "kind": "singleResource",
                                    "id": 5700,
                                    "type": "FLOAT",
                                    "value": "99.9",
                                }
                            }
                        }
                    }
                ],
            }
            res2 = leshan_client.post(url, data=dup_payload, content_type="application/json")
            assert res2.status_code == 201

            stored = Resource.objects.get(
                endpoint=ep,
                resource_type=temp_rt,
                instance_id=0,
                resource_instance_id=-1,
                timestamp_created=cached_ts,
            )
            assert stored.float_value == pytest.approx(23.5)
            assert Resource.objects.filter(endpoint=ep, resource_type=temp_rt).count() == 2
        finally:
            Resource.objects.filter(endpoint=ep).delete()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT drop_chunks('sensordata_resource', older_than => %s::timestamptz)",
                    [old_ts + timedelta(days=14)],
                )

    def test_continuous_aggregates_refresh_and_compressed_latest_lookup_plan(self):
        ep1 = EndpointFactory(endpoint="urn:imei:cagg-ep-1")
        ep2 = EndpointFactory(endpoint="urn:imei:cagg-ep-2")
        fw_rt = ResourceTypeFactory(
            object_id=3, resource_id=3, name="firmware_version", data_type=ResourceType.STRING
        )
        mfr_rt = ResourceTypeFactory(
            object_id=3, resource_id=0, name="manufacturer", data_type=ResourceType.STRING
        )
        temp_rt = ResourceTypeFactory(
            object_id=3303, resource_id=5700, name="temperature", data_type=ResourceType.FLOAT
        )

        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        old_ts = now - timedelta(days=40)
        mid_ts = now - timedelta(hours=10)
        live_ts = now + timedelta(minutes=5)

        try:
            # Old boot-time /3 values (will live in a compressed chunk)
            ResourceFactory(
                endpoint=ep1, resource_type=mfr_rt, str_value="Acme", timestamp_created=old_ts
            )
            ResourceFactory(
                endpoint=ep1, resource_type=fw_rt, str_value="1.0.0", timestamp_created=old_ts
            )
            ResourceFactory(
                endpoint=ep2, resource_type=fw_rt, str_value="1.0.0", timestamp_created=old_ts
            )
            # Newer firmware update for ep1 + temperature readings
            ResourceFactory(
                endpoint=ep1, resource_type=fw_rt, str_value="2.0.0", timestamp_created=mid_ts
            )
            ResourceFactory(
                endpoint=ep1,
                resource_type=temp_rt,
                float_value=21.0,
                timestamp_created=mid_ts + timedelta(minutes=5),
            )
            ResourceFactory(
                endpoint=ep1, resource_type=temp_rt, float_value=22.0, timestamp_created=live_ts
            )

            # Compress the 40-day-old chunk
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT show_chunks('sensordata_resource', older_than => %s::timestamptz)",
                    [now - timedelta(days=14)],
                )
                for (chunk,) in cursor.fetchall():
                    cursor.execute("SELECT compress_chunk(%s::regclass)", [chunk])

            # Refresh continuous aggregates up to 1h / 1d ago (leaving live_ts in real-time tail)
            _refresh_aggregates(now - timedelta(days=60), now - timedelta(hours=1))

            # Out-of-order cached Send into an already-materialized hour + older firmware row
            cached_ts = mid_ts + timedelta(minutes=15)
            ResourceFactory(
                endpoint=ep1,
                resource_type=temp_rt,
                float_value=19.5,
                timestamp_created=cached_ts,
            )
            ResourceFactory(
                endpoint=ep1,
                resource_type=fw_rt,
                str_value="0.9.0",
                timestamp_created=old_ts - timedelta(days=1),
            )

            # Refresh aggregates to pick up the out-of-order cached rows
            _refresh_aggregates(now - timedelta(days=60), now - timedelta(hours=1))

            ep_qs = type(ep1).objects.filter(pk__in=[ep1.pk, ep2.pk])
            hourly = bucketed_resource_counts(
                ep_qs,
                start_date=now - timedelta(hours=24),
                end_date=now + timedelta(hours=1),
                mode="hourly",
            )
            assert hourly.get(mid_ts.astimezone(UTC)) == 3
            assert hourly.get(now.astimezone(UTC)) == 1

            summary = endpoint_telemetry_summary([ep1.pk, ep2.pk])
            assert summary[ep1.pk] == (live_ts, 7)
            assert summary[ep2.pk] == (old_ts, 1)

            # Latest /3 values across compressed + uncompressed chunks ignore out-of-order 0.9.0
            latest = latest_device_resources([ep1.pk, ep2.pk], [mfr_rt, fw_rt])
            assert latest[(ep1.pk, mfr_rt.id)] == "Acme"
            assert latest[(ep1.pk, fw_rt.id)] == "2.0.0"
            assert latest[(ep2.pk, fw_rt.id)] == "1.0.0"

            fw_dist = firmware_distribution(ep_qs, fw_rt.id)
            assert fw_dist == [("1.0.0", 1), ("2.0.0", 1)]

            # Verify EXPLAIN ANALYZE uses compressed ColumnarScan + segmentby index
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    EXPLAIN ANALYZE
                    SELECT r.str_value
                    FROM sensordata_resource AS r
                    WHERE r.endpoint_id = %s
                      AND r.resource_type_id = %s
                      AND r.instance_id = 0
                      AND r.resource_instance_id = -1
                    ORDER BY r.timestamp_created DESC
                    LIMIT 1
                    """,
                    [ep1.pk, mfr_rt.id],
                )
                plan_text = "\n".join(row[0] for row in cursor.fetchall())
            assert "ColumnarScan" in plan_text
            assert "Index Scan" in plan_text
        finally:
            Resource.objects.filter(endpoint__in=[ep1, ep2]).delete()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT drop_chunks('sensordata_resource', older_than => %s::timestamptz)",
                    [now - timedelta(days=14)],
                )
            _refresh_aggregates(None, None)

    def test_policy_jobs_refresh_late_cached_send_older_than_30_days(self):
        ep = EndpointFactory(endpoint="urn:imei:cagg-late-policy")
        temp_rt = ResourceTypeFactory(
            object_id=3303, resource_id=5700, name="temperature", data_type=ResourceType.FLOAT
        )
        now = timezone.now().replace(minute=0, second=0, microsecond=0)
        recent_ts = now - timedelta(days=2, minutes=30)
        late_ts = now - timedelta(days=45, minutes=30)

        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT hypertable_name, job_id "
                    "FROM timescaledb_information.jobs "
                    "WHERE proc_name = 'policy_refresh_continuous_aggregate' "
                    "AND hypertable_name IN ("
                    "'sensordata_resource_hourly', 'sensordata_resource_daily'"
                    ")"
                )
                job_ids = dict(cursor.fetchall())

            # First materialize a recent bucket so the cagg watermarks advance past late_ts.
            ResourceFactory(
                endpoint=ep,
                resource_type=temp_rt,
                float_value=20.0,
                timestamp_created=recent_ts,
            )
            with connection.cursor() as cursor:
                cursor.execute("CALL run_job(%s)", [job_ids["sensordata_resource_hourly"]])
                cursor.execute("CALL run_job(%s)", [job_ids["sensordata_resource_daily"]])

            # Now insert a late cached reading >30 days old behind the watermark.
            ResourceFactory(
                endpoint=ep,
                resource_type=temp_rt,
                float_value=17.5,
                timestamp_created=late_ts,
            )

            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT SUM(value_count)::bigint FROM sensordata_resource_hourly "
                    "WHERE endpoint_id = %s",
                    [ep.pk],
                )
                assert cursor.fetchone() == (1,)

                cursor.execute("CALL run_job(%s)", [job_ids["sensordata_resource_hourly"]])
                cursor.execute("CALL run_job(%s)", [job_ids["sensordata_resource_daily"]])

                cursor.execute(
                    "SELECT SUM(value_count)::bigint, MAX(last_seen) "
                    "FROM sensordata_resource_hourly "
                    "WHERE endpoint_id = %s",
                    [ep.pk],
                )
                assert cursor.fetchone() == (2, recent_ts)

                cursor.execute(
                    "SELECT SUM(value_count)::bigint, MAX(last_seen) "
                    "FROM sensordata_resource_daily "
                    "WHERE endpoint_id = %s",
                    [ep.pk],
                )
                assert cursor.fetchone() == (2, recent_ts)

            summary = endpoint_telemetry_summary([ep.pk])
            assert summary[ep.pk] == (recent_ts, 2)
        finally:
            Resource.objects.filter(endpoint=ep).delete()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT drop_chunks('sensordata_resource', older_than => %s::timestamptz)",
                    [now - timedelta(days=14)],
                )
            _refresh_aggregates(None, None)
