#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from django.core.exceptions import EmptyResultSet
from django.db import connection
from django.db.models import QuerySet

from .models import Endpoint, ResourceType


def _compile_endpoint_subquery(
    endpoints_qs: QuerySet[Endpoint],
) -> tuple[str, tuple[Any, ...]] | None:
    try:
        return endpoints_qs.values("pk").query.sql_with_params()
    except EmptyResultSet:
        return None


def bucketed_resource_counts(
    endpoints_qs: QuerySet[Endpoint],
    *,
    start_date: datetime,
    end_date: datetime,
    mode: str,
    width: timedelta = timedelta(minutes=5),
) -> dict[datetime, int]:
    """Return {utc_bucket_start: count} across site-filtered endpoints.

    mode "daily" and "hourly" read the continuous aggregates; any other mode buckets the raw
    values by width.
    """
    compiled = _compile_endpoint_subquery(endpoints_qs)
    if compiled is None:
        return {}
    ep_sql, ep_params = compiled
    params = [start_date, end_date, *ep_params]

    if mode == "daily":
        sql = f"""
            SELECT agg.bucket, SUM(agg.value_count)::bigint
            FROM sensordata_resource_daily AS agg
            WHERE agg.bucket >= %s
              AND agg.bucket < %s
              AND agg.endpoint_id IN ({ep_sql})
            GROUP BY agg.bucket
        """
    elif mode == "hourly":
        sql = f"""
            SELECT agg.bucket, SUM(agg.value_count)::bigint
            FROM sensordata_resource_hourly AS agg
            WHERE agg.bucket >= %s
              AND agg.bucket < %s
              AND agg.endpoint_id IN ({ep_sql})
            GROUP BY agg.bucket
        """
    else:
        sql = f"""
            SELECT time_bucket(%s, r.timestamp_created) AS bucket, COUNT(*)
            FROM sensordata_resource AS r
            WHERE r.timestamp_created >= %s
              AND r.timestamp_created < %s
              AND r.endpoint_id IN ({ep_sql})
            GROUP BY bucket
        """
        params = [width, *params]

    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return {bucket.astimezone(UTC): int(count) for bucket, count in cursor.fetchall()}


def endpoint_telemetry_summary(
    endpoint_ids: Sequence[int],
) -> dict[int, tuple[datetime | None, int]]:
    """Return {endpoint_id: (last_seen, telemetry_count)} via the daily continuous aggregate."""
    if not endpoint_ids:
        return {}

    sql = """
        SELECT endpoint_id, MAX(last_seen), SUM(value_count)::bigint
        FROM sensordata_resource_daily
        WHERE endpoint_id = ANY(%s::bigint[])
        GROUP BY endpoint_id
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, [list(endpoint_ids)])
        return {
            int(endpoint_id): (last_seen, int(count))
            for endpoint_id, last_seen, count in cursor.fetchall()
        }


def latest_device_resources(
    endpoint_ids: Sequence[int],
    resource_types: Sequence[ResourceType],
) -> dict[tuple[int, int], Any]:
    """Return {(endpoint_id, resource_type_id): value} for the newest single-instance reading."""
    if not endpoint_ids or not resource_types:
        return {}

    field_by_rt_id = {rt.id: rt.get_value_field() for rt in resource_types}
    rt_ids = list(field_by_rt_id)

    sql = """
        SELECT
            e.id,
            rt.id,
            latest.int_value,
            latest.float_value,
            latest.str_value,
            latest.binary_value
        FROM unnest(%s::bigint[]) AS e(id)
        CROSS JOIN unnest(%s::bigint[]) AS rt(id)
        CROSS JOIN LATERAL (
            SELECT r.int_value, r.float_value, r.str_value, r.binary_value
            FROM sensordata_resource AS r
            WHERE r.endpoint_id = e.id
              AND r.resource_type_id = rt.id
              AND r.instance_id = 0
              AND r.resource_instance_id = -1
            ORDER BY r.timestamp_created DESC
            LIMIT 1
        ) AS latest
    """
    col_index = {
        "int_value": 2,
        "float_value": 3,
        "str_value": 4,
        "binary_value": 5,
    }

    results: dict[tuple[int, int], Any] = {}
    with connection.cursor() as cursor:
        cursor.execute(sql, [list(endpoint_ids), rt_ids])
        for row in cursor.fetchall():
            endpoint_id = int(row[0])
            rt_id = int(row[1])
            value_field = field_by_rt_id.get(rt_id)
            if not value_field:
                continue
            value = row[col_index[value_field]]
            if isinstance(value, memoryview):
                value = bytes(value)
            results[(endpoint_id, rt_id)] = None if value in (None, "") else value
    return results


def firmware_distribution(
    endpoints_qs: QuerySet[Endpoint],
    fw_resource_type_id: int,
) -> list[tuple[str, int]]:
    """Return [(firmware_version, endpoint_count)] ordered by count desc."""
    compiled = _compile_endpoint_subquery(endpoints_qs)
    if compiled is None:
        return []
    ep_sql, ep_params = compiled

    sql = f"""
        SELECT latest.str_value, COUNT(*)
        FROM ({ep_sql}) AS ep(id)
        CROSS JOIN LATERAL (
            SELECT r.str_value
            FROM sensordata_resource AS r
            WHERE r.endpoint_id = ep.id
              AND r.resource_type_id = %s
              AND r.instance_id = 0
              AND r.resource_instance_id = -1
            ORDER BY r.timestamp_created DESC
            LIMIT 1
        ) AS latest
        WHERE latest.str_value IS NOT NULL
        GROUP BY latest.str_value
        ORDER BY COUNT(*) DESC, latest.str_value ASC
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, [*ep_params, fw_resource_type_id])
        return [(str_value, int(count)) for str_value, count in cursor.fetchall()]
