#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

from collections.abc import Iterable
from operator import itemgetter

from django.db import connection, transaction

from .models import Endpoint, LatestResource, Resource
from .versions import version_key

COLUMNS = (
    "endpoint_id",
    "resource_type_id",
    "instance_id",
    "resource_instance_id",
    "int_value",
    "float_value",
    "str_value",
    "binary_value",
    "timestamp_created",
)
_KEY = COLUMNS[:4]

# Like Resource (first row wins), an equal timestamp keeps the stored value.
_UPSERT = """
    WITH changed AS (
        INSERT INTO sensordata_latestresource AS latest ({columns})
        VALUES {rows}
        ON CONFLICT ({key}) DO UPDATE SET {updates}
        WHERE excluded.timestamp_created > latest.timestamp_created
        RETURNING endpoint_id, resource_type_id, instance_id, resource_instance_id, str_value
    )
    SELECT changed.endpoint_id, changed.str_value FROM changed
    JOIN sensordata_resourcetype rt ON rt.id = changed.resource_type_id
    WHERE rt.object_id = 3 AND rt.resource_id = 3
        AND changed.instance_id = 0 AND changed.resource_instance_id = -1
"""


def prune_instances(endpoint, resource_type, instance_id: int, present: set[int], ts) -> None:
    """Drop resource instances a full multiResource report no longer lists.

    Only rows older than the report go, so a late cached report cannot remove newer
    instances. Resource keeps the history.
    """
    LatestResource.objects.filter(
        endpoint=endpoint,
        resource_type=resource_type,
        instance_id=instance_id,
        resource_instance_id__gte=0,
        timestamp_created__lt=ts,
    ).exclude(resource_instance_id__in=present).delete()


def record(resources: Iterable[Resource]) -> None:
    """Upsert the newest of the given resources into LatestResource."""
    with transaction.atomic(savepoint=False):
        record_rows(tuple(getattr(res, col) for col in COLUMNS) for res in resources)


def record_rows(resource_rows: Iterable[tuple]) -> None:
    """record() for tuples of COLUMNS; call inside a transaction."""
    newest: dict[tuple, tuple] = {}
    for row in resource_rows:
        key = row[: len(_KEY)]
        if key not in newest or row[-1] > newest[key][-1]:
            newest[key] = row
    if not newest:
        return
    rows = [row for _, row in sorted(newest.items())]
    placeholder = "(" + ", ".join(["%s"] * len(COLUMNS)) + ")"
    sql = _UPSERT.format(
        columns=", ".join(COLUMNS),
        rows=", ".join([placeholder] * len(rows)),
        key=", ".join(_KEY),
        updates=", ".join(f"{col} = excluded.{col}" for col in COLUMNS[4:]),
    )
    # The row lock on LatestResource orders the Endpoint updates of concurrent reports.
    with connection.cursor() as cursor:
        cursor.execute(sql, [value for row in rows for value in row])
        for endpoint_id, value in sorted(cursor.fetchall(), key=itemgetter(0)):
            version = (value or "").strip()
            Endpoint.objects.filter(pk=endpoint_id).update(
                firmware_version=version,
                firmware_version_key=version_key(version) if version else "",
            )
