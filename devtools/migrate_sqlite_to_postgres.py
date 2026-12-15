#!/usr/bin/env python3
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Migrate a legacy flownexus SQLite database to PostgreSQL / TimescaleDB.

Applies the Plan 3 Step 6 schema transformation rules in a single PostgreSQL
transaction after pre-flight validation of the SQLite source database:

- Natural primary key collisions on ``sensordata_resource`` keep the first row
  (lowest legacy ``id``), matching ingest semantics, and report dropped rows
  per endpoint and LwM2M path (``object/instance/resource``).
- Telemetry ``Resource`` rows with ``NULL`` ``timestamp_created`` abort before
  any write with a detailed report.
- ``Resource`` rows referenced by ``EndpointOperation`` have their target and
  typed value transferred into ``EndpointOperation`` and are excluded from
  ``Resource`` telemetry.
- ``EventResource`` links become ``Resource.event_id``.
- Object ``10240`` registration lifecycle rows derive ``timestamp_created`` from
  ``int_value`` (epoch milliseconds -> UTC), and each ``Endpoint`` receives
  ``last_registration_event_at`` from its latest ``10240`` event.
- String ``Endpoint`` primary keys are deterministically remapped to integer
  ``BigAutoField`` IDs across all referencing tables.
- Data that ingest maintains is rebuilt: ``LatestResource`` and the reported
  firmware version of each ``Endpoint`` with its sort key.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql

VERSIONS_MODULE = Path(__file__).resolve().parents[1] / "server/django/sensordata/versions.py"

EPOCH_UTC = datetime(1970, 1, 1, tzinfo=UTC)
REGISTRATION_OBJECT_ID = 10240
MAX_LWM2M_INSTANCE_ID = 65534
SINGLE_RESOURCE_INSTANCE_ID = -1
MAX_SAMPLE_ITEMS = 20
MAX_SAMPLE_TIMESTAMPS = 5

REQUIRED_SQLITE_TABLES: tuple[str, ...] = (
    "django_content_type",
    "auth_permission",
    "auth_group",
    "auth_group_permissions",
    "auth_user",
    "auth_user_groups",
    "auth_user_user_permissions",
    "sensordata_site",
    "sensordata_sitemembership",
    "sensordata_resourcetype",
    "sensordata_endpoint",
    "sensordata_event",
    "sensordata_eventresource",
    "sensordata_resource",
    "sensordata_endpointoperation",
    "sensordata_firmware",
    "sensordata_firmwareupdate",
)

TARGET_DATA_TABLES: tuple[str, ...] = (
    "sensordata_latestresource",
    "sensordata_firmwareupdate",
    "sensordata_endpointoperation",
    "sensordata_resource",
    "sensordata_event",
    "sensordata_endpoint",
    "sensordata_sitemembership",
    "sensordata_site",
    "sensordata_resourcetype",
    "sensordata_firmware",
    "django_admin_log",
    "django_session",
    "auth_user_user_permissions",
    "auth_user_groups",
    "auth_group_permissions",
    "auth_user",
    "auth_group",
)

SEQUENCE_TABLES: tuple[str, ...] = (
    "auth_group",
    "auth_group_permissions",
    "auth_user",
    "auth_user_groups",
    "auth_user_user_permissions",
    "django_admin_log",
    "sensordata_site",
    "sensordata_sitemembership",
    "sensordata_resourcetype",
    "sensordata_endpoint",
    "sensordata_event",
    "sensordata_firmware",
    "sensordata_endpointoperation",
    "sensordata_firmwareupdate",
)


class MigrationError(RuntimeError):
    """Base error raised when migration cannot proceed."""


@dataclass(frozen=True)
class NullTimestampRow:
    resource_id: int
    endpoint: str
    path: str


class MigrationValidationError(MigrationError):
    """Raised during pre-flight SQLite validation before writing to Postgres."""

    def __init__(
        self,
        message: str,
        *,
        issues: list[str] | None = None,
        null_timestamp_rows: list[NullTimestampRow] | None = None,
    ) -> None:
        super().__init__(message)
        self.issues = issues or []
        self.null_timestamp_rows = null_timestamp_rows or []


class TargetNotEmptyError(MigrationError):
    """Raised when target Postgres tables already contain data without --truncate."""

    def __init__(self, non_empty_tables: dict[str, int]) -> None:
        self.non_empty_tables = non_empty_tables
        details = ", ".join(f"{name}={count}" for name, count in sorted(non_empty_tables.items()))
        super().__init__(
            f"Target PostgreSQL database is not empty ({details}). "
            "Pass --truncate to clear target application tables and re-import cleanly."
        )


@dataclass(frozen=True)
class PostgresConfig:
    dsn: str | None = None
    host: str = "127.0.0.1"
    port: int = 5432
    dbname: str = "flownexus"
    user: str = "flownexus"
    password: str = "flownexus"

    def connect(self, *, autocommit: bool = False) -> psycopg.Connection[Any]:
        if self.dsn:
            return psycopg.connect(self.dsn, autocommit=autocommit)
        return psycopg.connect(
            host=self.host,
            port=self.port,
            dbname=self.dbname,
            user=self.user,
            password=self.password,
            autocommit=autocommit,
        )


@dataclass(frozen=True)
class ResourceTypeInfo:
    id: int
    object_id: int
    resource_id: int
    name: str
    data_type: str

    def path(self, instance_id: int = 0) -> str:
        return f"{self.object_id}/{instance_id}/{self.resource_id}"


@dataclass(frozen=True)
class DroppedDuplicate:
    endpoint: str
    path: str
    dropped_count: int
    sample_timestamps: tuple[str, ...] = ()


@dataclass
class MigrationReport:
    dry_run: bool = False
    truncated: bool = False
    table_counts: dict[str, int] = field(default_factory=dict)
    endpoint_operation_resources_transferred: int = 0
    event_resource_links_migrated: int = 0
    event_resource_duplicate_links_skipped: int = 0
    registration_events_migrated: int = 0
    endpoints_with_registration_timestamp: int = 0
    dropped_duplicates: list[DroppedDuplicate] = field(default_factory=list)
    dropped_obsolete_permissions: dict[str, int] = field(default_factory=dict)
    nulled_admin_log_content_types: int = 0
    refreshed_continuous_aggregates: list[str] = field(default_factory=list)

    @property
    def total_dropped_duplicates(self) -> int:
        return sum(item.dropped_count for item in self.dropped_duplicates)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["total_dropped_duplicates"] = self.total_dropped_duplicates
        return data

    def format_text(self) -> str:
        mode = "DRY RUN (no writes to PostgreSQL)" if self.dry_run else "COMPLETED"
        lines = [f"SQLite -> PostgreSQL migration {mode}"]
        if self.truncated:
            lines.append("Target tables truncated prior to import.")

        lines.append("\nRow counts:")
        for table, count in self.table_counts.items():
            lines.append(f"  {table}: {count}")

        lines.append("\nTransformations:")
        lines.append(
            f"  EndpointOperation resources transferred (excluded from telemetry): "
            f"{self.endpoint_operation_resources_transferred}"
        )
        lines.append(
            f"  EventResource -> Resource.event_id links: {self.event_resource_links_migrated}"
        )
        if self.event_resource_duplicate_links_skipped:
            lines.append(
                f"  Duplicate EventResource links skipped: "
                f"{self.event_resource_duplicate_links_skipped}"
            )
        lines.append(
            f"  Object 10240 registration events migrated: {self.registration_events_migrated} "
            f"({self.endpoints_with_registration_timestamp} endpoints with "
            f"last_registration_event_at)"
        )

        if self.dropped_obsolete_permissions:
            parts = ", ".join(
                f"{table}={count}"
                for table, count in sorted(self.dropped_obsolete_permissions.items())
            )
            lines.append(f"  Obsolete permissions skipped: {parts}")
        if self.nulled_admin_log_content_types:
            lines.append(
                f"  Admin log entries with obsolete content_type set to NULL: "
                f"{self.nulled_admin_log_content_types}"
            )

        lines.append(f"\nDropped natural-PK duplicates: {self.total_dropped_duplicates}")
        if self.dropped_duplicates:
            for item in self.dropped_duplicates:
                samples = ", ".join(item.sample_timestamps)
                suffix = f" (e.g. {samples})" if samples else ""
                lines.append(
                    f"  {item.endpoint}  {item.path}: {item.dropped_count} dropped{suffix}"
                )

        if self.refreshed_continuous_aggregates:
            lines.append("\nRefreshed continuous aggregates:")
            for view in self.refreshed_continuous_aggregates:
                lines.append(f"  {view}")

        return "\n".join(lines)


@dataclass
class _PreFlightData:
    sqlite_tables: set[str]
    op_has_instance_id: bool
    resource_has_binary_value: bool
    resource_types: dict[int, ResourceTypeInfo]
    endpoints: list[sqlite3.Row]
    endpoint_id_map: dict[str, int]
    operation_resource_ids: set[int]
    operations: list[tuple[Any, ...]]
    event_resource_map: dict[int, int]
    event_resource_duplicate_links_skipped: int
    latest_10240_by_endpoint: dict[str, datetime]
    dropped_duplicates: list[DroppedDuplicate]
    telemetry_count: int
    registration_events_count: int
    event_resource_links_used: int


def parse_sqlite_datetime(value: Any, *, field_name: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, bytes):
        value = value.decode("utf-8")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid {field_name}: {value!r}")
    dt = datetime.fromisoformat(value.strip())
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def parse_optional_datetime(value: Any, *, field_name: str = "timestamp") -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return parse_sqlite_datetime(value, field_name=field_name)


def epoch_ms_to_utc(ms: Any, *, resource_id: int) -> datetime:
    if ms is None or isinstance(ms, bool):
        raise ValueError(f"Object 10240 resource id={resource_id} has invalid int_value={ms!r}")
    try:
        ms_int = int(ms)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Object 10240 resource id={resource_id} has non-integer int_value={ms!r}"
        ) from exc
    try:
        return EPOCH_UTC + timedelta(milliseconds=ms_int)
    except OverflowError as exc:
        raise ValueError(
            f"Object 10240 resource id={resource_id} has out-of-range int_value={ms_int}"
        ) from exc


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return bool(int(value))
    return bool(value)


def legacy_membership_role(row: Any) -> str:
    """Map a legacy role and permission flags to a role, as migration 0005 does."""
    if str(row["role"]) == "ADMIN":
        return "ADMIN"
    if to_bool(row["can_perform_operations"]):
        return "OPERATOR"
    return "VIEWER"


def to_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, memoryview):
        return value.tobytes()
    if isinstance(value, bytes):
        return value
    raise ValueError(f"Expected bytes/BLOB for binary_value, got {type(value).__name__}")


def count_non_null_values(
    int_value: Any,
    float_value: Any,
    str_value: Any,
    binary_value: Any,
) -> int:
    return sum(v is not None for v in (int_value, float_value, str_value, binary_value))


def _sqlite_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {row[0] for row in rows}


def _sqlite_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {row[1] for row in rows}


def _open_sqlite_readonly(sqlite_path: Path) -> sqlite3.Connection:
    if not sqlite_path.is_file():
        raise MigrationError(f"SQLite database file not found: {sqlite_path}")
    resolved = sqlite_path.resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _validate_and_analyze_sqlite(sqlite_conn: sqlite3.Connection) -> _PreFlightData:
    tables = _sqlite_tables(sqlite_conn)
    missing_tables = [t for t in REQUIRED_SQLITE_TABLES if t not in tables]
    if missing_tables:
        raise MigrationValidationError(
            f"SQLite database is missing required legacy tables: {', '.join(missing_tables)}",
            issues=[f"Missing table: {t}" for t in missing_tables],
        )

    op_columns = _sqlite_columns(sqlite_conn, "sensordata_endpointoperation")
    res_columns = _sqlite_columns(sqlite_conn, "sensordata_resource")
    fu_columns = _sqlite_columns(sqlite_conn, "sensordata_firmwareupdate")
    missing_fu_cols = sorted({"status", "failure_reason", "completed_at"} - fu_columns)
    if missing_fu_cols:
        raise MigrationValidationError(
            "SQLite 'sensordata_firmwareupdate' is missing columns "
            f"({', '.join(missing_fu_cols)}). Apply all legacy SQLite migrations "
            "through 0005_modern_constraints_db_default before migrating to PostgreSQL.",
            issues=[f"Missing column sensordata_firmwareupdate.{c}" for c in missing_fu_cols],
        )
    op_has_instance_id = "instance_id" in op_columns
    resource_has_binary_value = "binary_value" in res_columns

    resource_types: dict[int, ResourceTypeInfo] = {}
    for row in sqlite_conn.execute(
        "SELECT id, object_id, resource_id, name, data_type "
        "FROM sensordata_resourcetype ORDER BY id ASC"
    ):
        rt = ResourceTypeInfo(
            id=int(row["id"]),
            object_id=int(row["object_id"]),
            resource_id=int(row["resource_id"]),
            name=str(row["name"]),
            data_type=str(row["data_type"]),
        )
        resource_types[rt.id] = rt

    endpoints = sqlite_conn.execute(
        "SELECT endpoint, registered, site_id FROM sensordata_endpoint ORDER BY endpoint ASC"
    ).fetchall()
    endpoint_id_map = {str(row["endpoint"]): idx for idx, row in enumerate(endpoints, start=1)}

    issues: list[str] = []

    op_instance_expr = "op.instance_id" if op_has_instance_id else "0 AS instance_id"
    res_binary_expr = "r.binary_value" if resource_has_binary_value else "NULL AS binary_value"
    op_rows = sqlite_conn.execute(
        f"""
        SELECT
            op.id,
            op.resource_id,
            op.operation_type,
            {op_instance_expr},
            op.status,
            op.transmit_counter,
            op.timestamp_created,
            op.last_attempt,
            r.id AS matched_resource_id,
            r.endpoint_id AS res_endpoint_id,
            r.resource_type_id AS res_resource_type_id,
            r.int_value AS res_int_value,
            r.float_value AS res_float_value,
            r.str_value AS res_str_value,
            {res_binary_expr} AS res_binary_value
        FROM sensordata_endpointoperation op
        LEFT JOIN sensordata_resource r ON r.id = op.resource_id
        ORDER BY op.id ASC
        """
    ).fetchall()

    operation_resource_ids: set[int] = set()
    operations: list[tuple[Any, ...]] = []
    for row in op_rows:
        op_id = int(row["id"])
        res_id = row["resource_id"]
        if row["matched_resource_id"] is None:
            issues.append(f"EndpointOperation id={op_id} references missing Resource id={res_id}")
            continue
        operation_resource_ids.add(int(res_id))

        ep_str = str(row["res_endpoint_id"])
        new_ep_id = endpoint_id_map.get(ep_str)
        if new_ep_id is None:
            issues.append(f"EndpointOperation id={op_id} references unknown Endpoint {ep_str!r}")
            continue

        rt_id = int(row["res_resource_type_id"])
        if rt_id not in resource_types:
            issues.append(
                f"EndpointOperation id={op_id} references unknown ResourceType id={rt_id}"
            )
            continue

        instance_id = int(row["instance_id"]) if row["instance_id"] is not None else 0
        if not 0 <= instance_id <= MAX_LWM2M_INSTANCE_ID:
            issues.append(
                f"EndpointOperation id={op_id} has out-of-range instance_id={instance_id}"
            )
            continue

        int_val = row["res_int_value"]
        float_val = row["res_float_value"]
        str_val = row["res_str_value"]
        try:
            bin_val = to_bytes(row["res_binary_value"])
        except ValueError as exc:
            issues.append(f"EndpointOperation id={op_id}: {exc}")
            continue

        if count_non_null_values(int_val, float_val, str_val, bin_val) > 1:
            issues.append(
                f"EndpointOperation id={op_id} (Resource id={res_id}) has multiple non-null values"
            )
            continue

        try:
            ts_created = parse_sqlite_datetime(
                row["timestamp_created"], field_name=f"EndpointOperation({op_id}).timestamp_created"
            )
            last_attempt = parse_optional_datetime(
                row["last_attempt"], field_name=f"EndpointOperation({op_id}).last_attempt"
            )
        except ValueError as exc:
            issues.append(str(exc))
            continue

        operations.append(
            (
                op_id,
                new_ep_id,
                rt_id,
                instance_id,
                int_val,
                float_val,
                str_val,
                bin_val,
                str(row["operation_type"]),
                str(row["status"]),
                int(row["transmit_counter"]),
                ts_created,
                last_attempt,
            )
        )

    null_ts_query = sqlite_conn.execute(
        """
        SELECT r.id, r.endpoint_id, r.resource_type_id
        FROM sensordata_resource r
        WHERE NOT EXISTS (
            SELECT 1 FROM sensordata_endpointoperation op WHERE op.resource_id = r.id
        )
          AND (r.timestamp_created IS NULL OR TRIM(CAST(r.timestamp_created AS TEXT)) = '')
        ORDER BY r.id ASC
        """
    ).fetchall()

    if null_ts_query:
        null_rows: list[NullTimestampRow] = []
        per_key_counts: Counter[tuple[str, str]] = Counter()
        for row in null_ts_query:
            ep_str = str(row["endpoint_id"])
            rt = resource_types.get(int(row["resource_type_id"]))
            path = rt.path(0) if rt is not None else f"unknown_rt:{row['resource_type_id']}"
            null_rows.append(
                NullTimestampRow(resource_id=int(row["id"]), endpoint=ep_str, path=path)
            )
            per_key_counts[(ep_str, path)] += 1

        report_lines = [
            f"Aborting migration: found {len(null_rows)} telemetry Resource row(s) with "
            "NULL or empty timestamp_created.",
            "Breakdown by endpoint and path:",
        ]
        for (ep_str, path), count in sorted(per_key_counts.items()):
            report_lines.append(f"  {ep_str}  {path}: {count}")
        report_lines.append("Sample offending legacy Resource IDs:")
        for sample in null_rows[:MAX_SAMPLE_ITEMS]:
            report_lines.append(
                f"  id={sample.resource_id}  endpoint={sample.endpoint}  path={sample.path}"
            )
        if len(null_rows) > MAX_SAMPLE_ITEMS:
            report_lines.append(f"  ... and {len(null_rows) - MAX_SAMPLE_ITEMS} more")
        raise MigrationValidationError(
            "\n".join(report_lines),
            issues=report_lines,
            null_timestamp_rows=null_rows,
        )

    valid_event_ids: set[int] = set()
    for row in sqlite_conn.execute(
        "SELECT id, endpoint_id, time FROM sensordata_event ORDER BY id ASC"
    ):
        valid_event_ids.add(int(row["id"]))
        ep_str = str(row["endpoint_id"])
        if ep_str not in endpoint_id_map:
            issues.append(f"Event id={row['id']} references unknown Endpoint {ep_str!r}")
        try:
            parse_sqlite_datetime(row["time"], field_name=f"Event({row['id']}).time")
        except ValueError as exc:
            issues.append(str(exc))

    event_resource_map: dict[int, int] = {}
    event_resource_duplicate_links_skipped = 0
    for row in sqlite_conn.execute(
        "SELECT id, event_id, resource_id FROM sensordata_eventresource ORDER BY id ASC"
    ):
        res_id = int(row["resource_id"])
        ev_id = int(row["event_id"])
        if ev_id not in valid_event_ids:
            issues.append(f"EventResource id={row['id']} references unknown Event id={ev_id}")
            continue
        if res_id in event_resource_map:
            event_resource_duplicate_links_skipped += 1
            continue
        event_resource_map[res_id] = ev_id

    for row in sqlite_conn.execute(
        "SELECT id, endpoint_id, timestamp_created, timestamp_updated, completed_at "
        "FROM sensordata_firmwareupdate ORDER BY id ASC"
    ):
        ep_str = str(row["endpoint_id"])
        if ep_str not in endpoint_id_map:
            issues.append(f"FirmwareUpdate id={row['id']} references unknown Endpoint {ep_str!r}")
        try:
            parse_sqlite_datetime(
                row["timestamp_created"],
                field_name=f"FirmwareUpdate({row['id']}).timestamp_created",
            )
            parse_sqlite_datetime(
                row["timestamp_updated"],
                field_name=f"FirmwareUpdate({row['id']}).timestamp_updated",
            )
            parse_optional_datetime(
                row["completed_at"],
                field_name=f"FirmwareUpdate({row['id']}).completed_at",
            )
        except ValueError as exc:
            issues.append(str(exc))

    latest_10240_by_endpoint: dict[str, datetime] = {}
    dropped_counts: Counter[tuple[str, str]] = Counter()
    dropped_samples: dict[tuple[str, str], list[str]] = defaultdict(list)
    telemetry_count = 0
    registration_events_count = 0
    event_resource_links_used = 0

    current_series: tuple[str, int] | None = None
    seen_timestamps: set[datetime] = set()

    telemetry_cursor = sqlite_conn.execute(
        f"""
        SELECT
            r.id,
            r.endpoint_id,
            r.resource_type_id,
            r.int_value,
            r.float_value,
            r.str_value,
            {res_binary_expr} AS binary_value,
            r.timestamp_created
        FROM sensordata_resource r
        WHERE NOT EXISTS (
            SELECT 1 FROM sensordata_endpointoperation op WHERE op.resource_id = r.id
        )
        ORDER BY r.endpoint_id ASC, r.resource_type_id ASC, r.id ASC
        """
    )

    for row in telemetry_cursor:
        res_id = int(row["id"])
        ep_str = str(row["endpoint_id"])
        rt_id = int(row["resource_type_id"])

        if ep_str not in endpoint_id_map:
            issues.append(f"Resource id={res_id} references unknown Endpoint {ep_str!r}")
            continue
        rt = resource_types.get(rt_id)
        if rt is None:
            issues.append(f"Resource id={res_id} references unknown ResourceType id={rt_id}")
            continue

        int_val = row["int_value"]
        float_val = row["float_value"]
        str_val = row["str_value"]
        try:
            bin_val = to_bytes(row["binary_value"])
        except ValueError as exc:
            issues.append(f"Resource id={res_id}: {exc}")
            continue

        if count_non_null_values(int_val, float_val, str_val, bin_val) > 1:
            issues.append(
                f"Resource id={res_id} ({ep_str} {rt.path(0)}) has multiple non-null value columns"
            )
            continue

        if rt.object_id == REGISTRATION_OBJECT_ID:
            try:
                effective_ts = epoch_ms_to_utc(int_val, resource_id=res_id)
            except ValueError as exc:
                issues.append(str(exc))
                continue
            prev_latest = latest_10240_by_endpoint.get(ep_str)
            if prev_latest is None or effective_ts > prev_latest:
                latest_10240_by_endpoint[ep_str] = effective_ts
        else:
            try:
                effective_ts = parse_sqlite_datetime(
                    row["timestamp_created"], field_name=f"Resource({res_id}).timestamp_created"
                )
            except ValueError as exc:
                issues.append(str(exc))
                continue

        series_key = (ep_str, rt_id)
        if series_key != current_series:
            current_series = series_key
            seen_timestamps.clear()

        if effective_ts in seen_timestamps:
            dup_key = (ep_str, rt.path(0))
            dropped_counts[dup_key] += 1
            if len(dropped_samples[dup_key]) < MAX_SAMPLE_TIMESTAMPS:
                dropped_samples[dup_key].append(effective_ts.isoformat())
            continue

        seen_timestamps.add(effective_ts)
        telemetry_count += 1
        if rt.object_id == REGISTRATION_OBJECT_ID:
            registration_events_count += 1
        if res_id in event_resource_map:
            event_resource_links_used += 1

    if issues:
        header = f"Aborting migration: SQLite validation failed with {len(issues)} issue(s):"
        shown = issues[:MAX_SAMPLE_ITEMS]
        if len(issues) > MAX_SAMPLE_ITEMS:
            shown.append(f"... and {len(issues) - MAX_SAMPLE_ITEMS} more")
        raise MigrationValidationError(
            "\n".join([header, *(f"  - {item}" for item in shown)]),
            issues=issues,
        )

    dropped_duplicates = [
        DroppedDuplicate(
            endpoint=ep_str,
            path=path,
            dropped_count=count,
            sample_timestamps=tuple(dropped_samples[(ep_str, path)]),
        )
        for (ep_str, path), count in sorted(dropped_counts.items())
    ]

    return _PreFlightData(
        sqlite_tables=tables,
        op_has_instance_id=op_has_instance_id,
        resource_has_binary_value=resource_has_binary_value,
        resource_types=resource_types,
        endpoints=endpoints,
        endpoint_id_map=endpoint_id_map,
        operation_resource_ids=operation_resource_ids,
        operations=operations,
        event_resource_map=event_resource_map,
        event_resource_duplicate_links_skipped=event_resource_duplicate_links_skipped,
        latest_10240_by_endpoint=latest_10240_by_endpoint,
        dropped_duplicates=dropped_duplicates,
        telemetry_count=telemetry_count,
        registration_events_count=registration_events_count,
        event_resource_links_used=event_resource_links_used,
    )


def _verify_postgres_schema(cur: psycopg.Cursor[Any]) -> None:
    cur.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = current_schema()
        """
    )
    pg_tables = {row[0] for row in cur.fetchall()}
    required_pg_tables = set(TARGET_DATA_TABLES) | {"django_content_type", "auth_permission"}
    missing = sorted(required_pg_tables - pg_tables)
    if missing:
        raise MigrationError(
            "Target PostgreSQL database does not have the migrated flownexus schema "
            f"(missing tables: {', '.join(missing)}). Run 'manage.py migrate' first."
        )

    cur.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'sensordata_endpoint'
        """
    )
    ep_cols = {row[0] for row in cur.fetchall()}
    if not {"id", "endpoint", "last_registration_event_at"}.issubset(ep_cols):
        raise MigrationError(
            "Target PostgreSQL 'sensordata_endpoint' schema is outdated. "
            "Run 'manage.py migrate' first."
        )


def _find_non_empty_target_tables(cur: psycopg.Cursor[Any]) -> dict[str, int]:
    """Count rows of the target tables; the default site of 'manage.py migrate' is no data."""
    non_empty: dict[str, int] = {}
    for table in TARGET_DATA_TABLES:
        query = sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(table))
        if table == "sensordata_site":
            query += sql.SQL(" WHERE NOT is_default")
        cur.execute(query)
        count = int(cur.fetchone()[0])
        if count > 0:
            non_empty[table] = count
    return non_empty


def _build_content_type_and_permission_maps(
    sqlite_conn: sqlite3.Connection,
    pg_cur: psycopg.Cursor[Any],
) -> tuple[dict[int, int], dict[int, int]]:
    pg_cur.execute("SELECT id, app_label, model FROM django_content_type")
    pg_ct_by_key = {(row[1], row[2]): int(row[0]) for row in pg_cur.fetchall()}

    sqlite_ct_by_id: dict[int, tuple[str, str]] = {}
    ct_id_map: dict[int, int] = {}
    for row in sqlite_conn.execute("SELECT id, app_label, model FROM django_content_type"):
        old_id = int(row["id"])
        key = (str(row["app_label"]), str(row["model"]))
        sqlite_ct_by_id[old_id] = key
        if key in pg_ct_by_key:
            ct_id_map[old_id] = pg_ct_by_key[key]

    pg_cur.execute(
        """
        SELECT p.id, ct.app_label, ct.model, p.codename
        FROM auth_permission p
        JOIN django_content_type ct ON ct.id = p.content_type_id
        """
    )
    pg_perm_by_key = {(row[1], row[2], row[3]): int(row[0]) for row in pg_cur.fetchall()}

    perm_id_map: dict[int, int] = {}
    for row in sqlite_conn.execute("SELECT id, content_type_id, codename FROM auth_permission"):
        old_perm_id = int(row["id"])
        ct_key = sqlite_ct_by_id.get(int(row["content_type_id"]))
        if ct_key is None:
            continue
        perm_key = (ct_key[0], ct_key[1], str(row["codename"]))
        if perm_key in pg_perm_by_key:
            perm_id_map[old_perm_id] = pg_perm_by_key[perm_key]

    return ct_id_map, perm_id_map


def _create_default_site(cur: psycopg.Cursor[Any]) -> int:
    """Create the default site, or adopt a copied site named Default, as Django does."""
    cur.execute(
        "INSERT INTO sensordata_site (id, name, description, created_at, is_active, is_default) "
        "SELECT COALESCE(MAX(id), 0) + 1, 'Default', '', now(), TRUE, TRUE FROM sensordata_site "
        "ON CONFLICT (name) DO UPDATE SET is_default = TRUE, is_active = TRUE RETURNING id"
    )
    return int(cur.fetchone()[0])


def _copy_rows(
    cur: psycopg.Cursor[Any],
    table: str,
    columns: tuple[str, ...],
    rows: Any,
) -> int:
    stmt = sql.SQL("COPY {} ({}) FROM STDIN").format(
        sql.Identifier(table),
        sql.SQL(", ").join(sql.Identifier(col) for col in columns),
    )
    count = 0
    with cur.copy(stmt) as copy:
        for row in rows:
            copy.write_row(row)
            count += 1
    return count


def _load_version_key() -> Any:
    """Load the version sort key of sensordata; the module does not import Django."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("flownexus_versions", VERSIONS_MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.version_key


_LATEST_KEY = "endpoint_id, resource_type_id, instance_id, resource_instance_id"
_LATEST_COLUMNS = (
    f"{_LATEST_KEY}, int_value, float_value, str_value, binary_value, timestamp_created"
)


def _rebuild_derived_data(cur: psycopg.Cursor[Any]) -> int:
    """Rebuild what ingest maintains; return the number of LatestResource rows."""
    cur.execute(
        f"INSERT INTO sensordata_latestresource ({_LATEST_COLUMNS}) "
        f"SELECT DISTINCT ON ({_LATEST_KEY}) {_LATEST_COLUMNS} FROM sensordata_resource "
        f"ORDER BY {_LATEST_KEY}, timestamp_created DESC"
    )
    latest_rows = cur.rowcount
    version_key = _load_version_key()
    cur.execute(
        "SELECT lr.endpoint_id, TRIM(lr.str_value) FROM sensordata_latestresource lr "
        "JOIN sensordata_resourcetype rt ON rt.id = lr.resource_type_id "
        "WHERE rt.object_id = 3 AND rt.resource_id = 3 "
        "AND lr.instance_id = 0 AND lr.resource_instance_id = -1 "
        "AND COALESCE(TRIM(lr.str_value), '') <> ''"
    )
    cur.executemany(
        "UPDATE sensordata_endpoint SET firmware_version = %s, firmware_version_key = %s "
        "WHERE id = %s",
        [(version, version_key(version), ep_id) for ep_id, version in cur.fetchall()],
    )
    return latest_rows


def _reset_sequences(cur: psycopg.Cursor[Any]) -> None:
    for table in SEQUENCE_TABLES:
        cur.execute(
            sql.SQL(
                "SELECT setval("
                "pg_get_serial_sequence(%s, 'id'), "
                "COALESCE((SELECT MAX(id) FROM {}), 1), "
                "(SELECT COUNT(*) > 0 FROM {})"
                ")"
            ).format(sql.Identifier(table), sql.Identifier(table)),
            (table,),
        )


def _toposort_continuous_aggregates(
    rows: list[tuple[str, str, str, str, str, str]],
) -> list[tuple[str, str]]:
    """Order continuous aggregates so parent aggregates refresh before hierarchical children."""
    by_view: dict[tuple[str, str], tuple[str, str]] = {}
    view_by_mat_ht: dict[tuple[str, str], tuple[str, str]] = {}
    for view_schema, view_name, ht_schema, ht_name, mat_schema, mat_name in rows:
        view_key = (view_schema, view_name)
        by_view[view_key] = (ht_schema, ht_name)
        view_by_mat_ht[(mat_schema, mat_name)] = view_key

    ordered: list[tuple[str, str]] = []
    visited: set[tuple[str, str]] = set()
    visiting: set[tuple[str, str]] = set()

    def _visit(view_key: tuple[str, str]) -> None:
        if view_key in visited or view_key in visiting:
            return
        visiting.add(view_key)
        parent_view = view_by_mat_ht.get(by_view[view_key])
        if parent_view is not None and parent_view != view_key:
            _visit(parent_view)
        visiting.remove(view_key)
        visited.add(view_key)
        ordered.append(view_key)

    for view_key in sorted(by_view):
        _visit(view_key)
    return ordered


def _refresh_continuous_aggregates(
    pg_config: PostgresConfig,
    explicit_views: list[str] | None,
) -> list[str]:
    refreshed: list[str] = []
    with pg_config.connect(autocommit=True) as conn, conn.cursor() as cur:
        if explicit_views:
            targets: list[tuple[str | None, str]] = [(None, name) for name in explicit_views]
        else:
            cur.execute(
                """
                SELECT to_regclass('timescaledb_information.continuous_aggregates') IS NOT NULL
                """
            )
            has_cagg_view = bool(cur.fetchone()[0])
            if not has_cagg_view:
                return refreshed
            cur.execute(
                """
                SELECT
                    view_schema,
                    view_name,
                    hypertable_schema,
                    hypertable_name,
                    materialization_hypertable_schema,
                    materialization_hypertable_name
                FROM timescaledb_information.continuous_aggregates
                WHERE view_schema = current_schema()
                ORDER BY view_name ASC
                """
            )
            cagg_rows = [
                (str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]), str(r[5]))
                for r in cur.fetchall()
            ]
            targets = [
                (schema, name) for schema, name in _toposort_continuous_aggregates(cagg_rows)
            ]

        for schema, view_name in targets:
            if schema is not None:
                qualified = (
                    f"{sql.Identifier(schema).as_string(conn)}."
                    f"{sql.Identifier(view_name).as_string(conn)}"
                )
                label = f"{schema}.{view_name}"
            else:
                qualified = view_name
                label = view_name
            cur.execute(
                "CALL refresh_continuous_aggregate(%s::regclass, NULL, NULL)",
                (qualified,),
            )
            refreshed.append(label)

    return refreshed


def migrate_sqlite_to_postgres(
    sqlite_path: Path | str,
    pg_config: PostgresConfig | None = None,
    *,
    truncate: bool = False,
    dry_run: bool = False,
    skip_refresh: bool = False,
    refresh_aggregates: list[str] | None = None,
) -> MigrationReport:
    """Validate and migrate a legacy flownexus SQLite DB into PostgreSQL/TimescaleDB."""
    sqlite_file = Path(sqlite_path)
    sqlite_conn = _open_sqlite_readonly(sqlite_file)
    try:
        preflight = _validate_and_analyze_sqlite(sqlite_conn)

        report = MigrationReport(
            dry_run=dry_run,
            truncated=truncate and not dry_run,
            endpoint_operation_resources_transferred=len(preflight.operation_resource_ids),
            event_resource_links_migrated=preflight.event_resource_links_used,
            event_resource_duplicate_links_skipped=preflight.event_resource_duplicate_links_skipped,
            registration_events_migrated=preflight.registration_events_count,
            endpoints_with_registration_timestamp=len(preflight.latest_10240_by_endpoint),
            dropped_duplicates=preflight.dropped_duplicates,
        )

        if dry_run:
            for table in (
                "auth_group",
                "auth_group_permissions",
                "auth_user",
                "auth_user_groups",
                "auth_user_user_permissions",
                "django_admin_log",
                "django_session",
                "sensordata_site",
                "sensordata_sitemembership",
                "sensordata_resourcetype",
                "sensordata_endpoint",
                "sensordata_event",
                "sensordata_firmware",
                "sensordata_endpointoperation",
                "sensordata_firmwareupdate",
            ):
                if table in preflight.sqlite_tables:
                    report.table_counts[table] = int(
                        sqlite_conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                    )
                else:
                    report.table_counts[table] = 0
            report.table_counts["sensordata_resource"] = preflight.telemetry_count
            return report

        config = pg_config or PostgresConfig()
        with config.connect(autocommit=False) as pg_conn:
            with pg_conn.cursor() as cur:
                _verify_postgres_schema(cur)
                if not truncate:
                    non_empty = _find_non_empty_target_tables(cur)
                    if non_empty:
                        raise TargetNotEmptyError(non_empty)

                ct_id_map, perm_id_map = _build_content_type_and_permission_maps(sqlite_conn, cur)
            pg_conn.rollback()

            with pg_conn.transaction(), pg_conn.cursor() as cur:
                if truncate:
                    cur.execute(
                        sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY CASCADE").format(
                            sql.SQL(", ").join(sql.Identifier(t) for t in TARGET_DATA_TABLES)
                        )
                    )

                report.table_counts["auth_group"] = _copy_rows(
                    cur,
                    "auth_group",
                    ("id", "name"),
                    (
                        (int(r["id"]), str(r["name"]))
                        for r in sqlite_conn.execute(
                            "SELECT id, name FROM auth_group ORDER BY id ASC"
                        )
                    ),
                )

                dropped_group_perms = 0

                def _iter_group_permissions():
                    nonlocal dropped_group_perms
                    for r in sqlite_conn.execute(
                        "SELECT id, group_id, permission_id "
                        "FROM auth_group_permissions ORDER BY id ASC"
                    ):
                        new_perm = perm_id_map.get(int(r["permission_id"]))
                        if new_perm is None:
                            dropped_group_perms += 1
                            continue
                        yield (int(r["id"]), int(r["group_id"]), new_perm)

                report.table_counts["auth_group_permissions"] = _copy_rows(
                    cur,
                    "auth_group_permissions",
                    ("id", "group_id", "permission_id"),
                    _iter_group_permissions(),
                )
                if dropped_group_perms:
                    report.dropped_obsolete_permissions["auth_group_permissions"] = (
                        dropped_group_perms
                    )

                report.table_counts["auth_user"] = _copy_rows(
                    cur,
                    "auth_user",
                    (
                        "id",
                        "password",
                        "last_login",
                        "is_superuser",
                        "username",
                        "first_name",
                        "last_name",
                        "email",
                        "is_staff",
                        "is_active",
                        "date_joined",
                    ),
                    (
                        (
                            int(r["id"]),
                            str(r["password"]),
                            parse_optional_datetime(r["last_login"], field_name="last_login"),
                            to_bool(r["is_superuser"]),
                            str(r["username"]),
                            str(r["first_name"]),
                            str(r["last_name"]),
                            str(r["email"]),
                            to_bool(r["is_staff"]),
                            to_bool(r["is_active"]),
                            parse_sqlite_datetime(r["date_joined"], field_name="date_joined"),
                        )
                        for r in sqlite_conn.execute(
                            "SELECT id, password, last_login, is_superuser, username, "
                            "first_name, last_name, email, is_staff, is_active, date_joined "
                            "FROM auth_user ORDER BY id ASC"
                        )
                    ),
                )

                report.table_counts["auth_user_groups"] = _copy_rows(
                    cur,
                    "auth_user_groups",
                    ("id", "user_id", "group_id"),
                    (
                        (int(r["id"]), int(r["user_id"]), int(r["group_id"]))
                        for r in sqlite_conn.execute(
                            "SELECT id, user_id, group_id FROM auth_user_groups ORDER BY id ASC"
                        )
                    ),
                )

                dropped_user_perms = 0

                def _iter_user_permissions():
                    nonlocal dropped_user_perms
                    for r in sqlite_conn.execute(
                        "SELECT id, user_id, permission_id "
                        "FROM auth_user_user_permissions ORDER BY id ASC"
                    ):
                        new_perm = perm_id_map.get(int(r["permission_id"]))
                        if new_perm is None:
                            dropped_user_perms += 1
                            continue
                        yield (int(r["id"]), int(r["user_id"]), new_perm)

                report.table_counts["auth_user_user_permissions"] = _copy_rows(
                    cur,
                    "auth_user_user_permissions",
                    ("id", "user_id", "permission_id"),
                    _iter_user_permissions(),
                )
                if dropped_user_perms:
                    report.dropped_obsolete_permissions["auth_user_user_permissions"] = (
                        dropped_user_perms
                    )

                if "django_admin_log" in preflight.sqlite_tables:
                    nulled_ct = 0

                    def _iter_admin_log():
                        nonlocal nulled_ct
                        for r in sqlite_conn.execute(
                            "SELECT id, action_time, object_id, object_repr, action_flag, "
                            "change_message, content_type_id, user_id "
                            "FROM django_admin_log ORDER BY id ASC"
                        ):
                            old_ct = r["content_type_id"]
                            if old_ct is None:
                                new_ct = None
                            else:
                                new_ct = ct_id_map.get(int(old_ct))
                                if new_ct is None:
                                    nulled_ct += 1
                            yield (
                                int(r["id"]),
                                parse_sqlite_datetime(r["action_time"], field_name="action_time"),
                                r["object_id"],
                                str(r["object_repr"]),
                                int(r["action_flag"]),
                                str(r["change_message"]),
                                new_ct,
                                int(r["user_id"]),
                            )

                    report.table_counts["django_admin_log"] = _copy_rows(
                        cur,
                        "django_admin_log",
                        (
                            "id",
                            "action_time",
                            "object_id",
                            "object_repr",
                            "action_flag",
                            "change_message",
                            "content_type_id",
                            "user_id",
                        ),
                        _iter_admin_log(),
                    )
                    report.nulled_admin_log_content_types = nulled_ct
                else:
                    report.table_counts["django_admin_log"] = 0

                if "django_session" in preflight.sqlite_tables:
                    report.table_counts["django_session"] = _copy_rows(
                        cur,
                        "django_session",
                        ("session_key", "session_data", "expire_date"),
                        (
                            (
                                str(r["session_key"]),
                                str(r["session_data"]),
                                parse_sqlite_datetime(r["expire_date"], field_name="expire_date"),
                            )
                            for r in sqlite_conn.execute(
                                "SELECT session_key, session_data, expire_date "
                                "FROM django_session ORDER BY session_key ASC"
                            )
                        ),
                    )
                else:
                    report.table_counts["django_session"] = 0

                cur.execute("DELETE FROM sensordata_site WHERE is_default")
                report.table_counts["sensordata_site"] = _copy_rows(
                    cur,
                    "sensordata_site",
                    ("id", "name", "description", "created_at", "is_active"),
                    (
                        (
                            int(r["id"]),
                            str(r["name"]),
                            str(r["description"]),
                            parse_sqlite_datetime(r["created_at"], field_name="created_at"),
                            to_bool(r["is_active"]),
                        )
                        for r in sqlite_conn.execute(
                            "SELECT id, name, description, created_at, is_active "
                            "FROM sensordata_site ORDER BY id ASC"
                        )
                    ),
                )

                default_site_id = _create_default_site(cur)

                report.table_counts["sensordata_sitemembership"] = _copy_rows(
                    cur,
                    "sensordata_sitemembership",
                    ("id", "role", "fleet_access", "joined_at", "site_id", "user_id"),
                    (
                        (
                            int(r["id"]),
                            legacy_membership_role(r),
                            True,
                            parse_sqlite_datetime(r["joined_at"], field_name="joined_at"),
                            int(r["site_id"]),
                            int(r["user_id"]),
                        )
                        for r in sqlite_conn.execute(
                            "SELECT id, role, can_perform_operations, "
                            "joined_at, site_id, user_id "
                            "FROM sensordata_sitemembership ORDER BY id ASC"
                        )
                    ),
                )

                report.table_counts["sensordata_resourcetype"] = _copy_rows(
                    cur,
                    "sensordata_resourcetype",
                    ("id", "object_id", "resource_id", "name", "data_type"),
                    (
                        (rt.id, rt.object_id, rt.resource_id, rt.name, rt.data_type)
                        for rt in preflight.resource_types.values()
                    ),
                )

                report.table_counts["sensordata_endpoint"] = _copy_rows(
                    cur,
                    "sensordata_endpoint",
                    ("id", "endpoint", "registered", "last_registration_event_at", "site_id"),
                    (
                        (
                            preflight.endpoint_id_map[str(r["endpoint"])],
                            str(r["endpoint"]),
                            to_bool(r["registered"]),
                            preflight.latest_10240_by_endpoint.get(str(r["endpoint"])),
                            int(r["site_id"]) if r["site_id"] is not None else default_site_id,
                        )
                        for r in preflight.endpoints
                    ),
                )

                report.table_counts["sensordata_event"] = _copy_rows(
                    cur,
                    "sensordata_event",
                    ("id", "event_type", "time", "endpoint_id"),
                    (
                        (
                            int(r["id"]),
                            str(r["event_type"]),
                            parse_sqlite_datetime(r["time"], field_name="Event.time"),
                            preflight.endpoint_id_map[str(r["endpoint_id"])],
                        )
                        for r in sqlite_conn.execute(
                            "SELECT id, event_type, time, endpoint_id "
                            "FROM sensordata_event ORDER BY id ASC"
                        )
                    ),
                )

                report.table_counts["sensordata_firmware"] = _copy_rows(
                    cur,
                    "sensordata_firmware",
                    ("id", "version", "created_at", "binary", "is_deleted"),
                    (
                        (
                            int(r["id"]),
                            str(r["version"]),
                            parse_sqlite_datetime(
                                r["created_at"], field_name="Firmware.created_at"
                            ),
                            str(r["binary"]),
                            to_bool(r["is_deleted"]),
                        )
                        for r in sqlite_conn.execute(
                            "SELECT id, version, created_at, binary, is_deleted "
                            "FROM sensordata_firmware ORDER BY id ASC"
                        )
                    ),
                )

                report.table_counts["sensordata_endpointoperation"] = _copy_rows(
                    cur,
                    "sensordata_endpointoperation",
                    (
                        "id",
                        "endpoint_id",
                        "resource_type_id",
                        "instance_id",
                        "int_value",
                        "float_value",
                        "str_value",
                        "binary_value",
                        "operation_type",
                        "status",
                        "transmit_counter",
                        "timestamp_created",
                        "last_attempt",
                    ),
                    preflight.operations,
                )

                report.table_counts["sensordata_firmwareupdate"] = _copy_rows(
                    cur,
                    "sensordata_firmwareupdate",
                    (
                        "id",
                        "status",
                        "state",
                        "result",
                        "failure_reason",
                        "completed_at",
                        "timestamp_created",
                        "timestamp_updated",
                        "endpoint_id",
                        "execute_operation_id",
                        "firmware_id",
                        "send_uri_operation_id",
                    ),
                    (
                        (
                            int(r["id"]),
                            str(r["status"]),
                            int(r["state"]),
                            int(r["result"]),
                            str(r["failure_reason"] or ""),
                            parse_optional_datetime(r["completed_at"], field_name="completed_at"),
                            parse_sqlite_datetime(
                                r["timestamp_created"], field_name="timestamp_created"
                            ),
                            parse_sqlite_datetime(
                                r["timestamp_updated"], field_name="timestamp_updated"
                            ),
                            preflight.endpoint_id_map[str(r["endpoint_id"])],
                            int(r["execute_operation_id"])
                            if r["execute_operation_id"] is not None
                            else None,
                            int(r["firmware_id"]),
                            int(r["send_uri_operation_id"])
                            if r["send_uri_operation_id"] is not None
                            else None,
                        )
                        for r in sqlite_conn.execute(
                            "SELECT id, status, state, result, failure_reason, completed_at, "
                            "timestamp_created, timestamp_updated, endpoint_id, "
                            "execute_operation_id, firmware_id, send_uri_operation_id "
                            "FROM sensordata_firmwareupdate ORDER BY id ASC"
                        )
                    ),
                )

                res_binary_expr = (
                    "r.binary_value" if preflight.resource_has_binary_value else "NULL"
                )

                def _iter_telemetry_resources():
                    current_series: tuple[str, int] | None = None
                    seen_timestamps: set[datetime] = set()
                    rows = sqlite_conn.execute(
                        f"""
                        SELECT
                            r.id,
                            r.endpoint_id,
                            r.resource_type_id,
                            r.int_value,
                            r.float_value,
                            r.str_value,
                            {res_binary_expr} AS binary_value,
                            r.timestamp_created
                        FROM sensordata_resource r
                        WHERE NOT EXISTS (
                            SELECT 1 FROM sensordata_endpointoperation op
                            WHERE op.resource_id = r.id
                        )
                        ORDER BY r.endpoint_id ASC, r.resource_type_id ASC, r.id ASC
                        """
                    )
                    for r in rows:
                        res_id = int(r["id"])
                        ep_str = str(r["endpoint_id"])
                        rt_id = int(r["resource_type_id"])
                        rt = preflight.resource_types[rt_id]

                        if rt.object_id == REGISTRATION_OBJECT_ID:
                            effective_ts = epoch_ms_to_utc(r["int_value"], resource_id=res_id)
                        else:
                            effective_ts = parse_sqlite_datetime(
                                r["timestamp_created"], field_name="Resource.timestamp_created"
                            )

                        series_key = (ep_str, rt_id)
                        if series_key != current_series:
                            current_series = series_key
                            seen_timestamps.clear()

                        if effective_ts in seen_timestamps:
                            continue
                        seen_timestamps.add(effective_ts)

                        yield (
                            preflight.endpoint_id_map[ep_str],
                            rt_id,
                            0,
                            SINGLE_RESOURCE_INSTANCE_ID,
                            preflight.event_resource_map.get(res_id),
                            r["int_value"],
                            r["float_value"],
                            r["str_value"],
                            to_bytes(r["binary_value"]),
                            effective_ts,
                        )

                report.table_counts["sensordata_resource"] = _copy_rows(
                    cur,
                    "sensordata_resource",
                    (
                        "endpoint_id",
                        "resource_type_id",
                        "instance_id",
                        "resource_instance_id",
                        "event_id",
                        "int_value",
                        "float_value",
                        "str_value",
                        "binary_value",
                        "timestamp_created",
                    ),
                    _iter_telemetry_resources(),
                )

                report.table_counts["sensordata_latestresource"] = _rebuild_derived_data(cur)
                _reset_sequences(cur)

        if not skip_refresh:
            report.refreshed_continuous_aggregates = _refresh_continuous_aggregates(
                config, refresh_aggregates
            )

        return report
    finally:
        sqlite_conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_sqlite_to_postgres.py",
        description=(
            "Migrate a legacy flownexus SQLite database into a migrated "
            "PostgreSQL / TimescaleDB database. Repeatability: without --truncate, "
            "the script aborts if any target application table already contains rows; "
            "with --truncate, target application tables are cleared and re-imported "
            "atomically inside a single transaction (only after SQLite validation passes), "
            "producing identical deterministic IDs on every run."
        ),
    )
    parser.add_argument(
        "sqlite_path",
        type=Path,
        help="Path to the legacy SQLite database file (opened read-only).",
    )
    parser.add_argument(
        "--postgres-dsn",
        default=None,
        help="PostgreSQL connection URI/DSN (overrides --postgres-* flags and POSTGRES_* env).",
    )
    parser.add_argument(
        "--postgres-host",
        default=os.getenv("POSTGRES_HOST") or "127.0.0.1",
        help="PostgreSQL host (default: $POSTGRES_HOST or 127.0.0.1).",
    )
    parser.add_argument(
        "--postgres-port",
        type=int,
        default=int(os.getenv("POSTGRES_PORT") or "5432"),
        help="PostgreSQL port (default: $POSTGRES_PORT or 5432).",
    )
    parser.add_argument(
        "--postgres-db",
        default=os.getenv("POSTGRES_DB") or "flownexus",
        help="PostgreSQL database name (default: $POSTGRES_DB or flownexus).",
    )
    parser.add_argument(
        "--postgres-user",
        default=os.getenv("POSTGRES_USER") or "flownexus",
        help="PostgreSQL user (default: $POSTGRES_USER or flownexus).",
    )
    parser.add_argument(
        "--postgres-password",
        default=os.getenv("POSTGRES_PASSWORD") or "flownexus",
        help="PostgreSQL password (default: $POSTGRES_PASSWORD or flownexus).",
    )
    parser.add_argument(
        "--truncate",
        action="store_true",
        help=(
            "Truncate target application tables (preserving django_migrations, "
            "django_content_type, and auth_permission) inside the migration transaction "
            "before importing. Safe for clean repeated runs."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Run full SQLite validation and duplicate-collision analysis without "
            "connecting to or modifying PostgreSQL."
        ),
    )
    parser.add_argument(
        "--skip-refresh",
        action="store_true",
        help="Skip refreshing TimescaleDB continuous aggregates after commit.",
    )
    parser.add_argument(
        "--refresh-aggregate",
        action="append",
        dest="refresh_aggregates",
        default=None,
        metavar="VIEW",
        help=(
            "Refresh only the specified continuous aggregate view(s) (repeatable). "
            "By default, all continuous aggregates in the current schema are refreshed."
        ),
    )
    parser.add_argument(
        "--json-report",
        type=Path,
        default=None,
        help="Optional path to write the migration report as JSON.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    pg_config = PostgresConfig(
        dsn=args.postgres_dsn,
        host=args.postgres_host,
        port=args.postgres_port,
        dbname=args.postgres_db,
        user=args.postgres_user,
        password=args.postgres_password,
    )
    try:
        report = migrate_sqlite_to_postgres(
            args.sqlite_path,
            pg_config,
            truncate=args.truncate,
            dry_run=args.dry_run,
            skip_refresh=args.skip_refresh,
            refresh_aggregates=args.refresh_aggregates,
        )
    except MigrationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(report.format_text())
    if args.json_report is not None:
        args.json_report.write_text(
            json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
