#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

import importlib.util
import json
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Group, User
from django.contrib.contenttypes.models import ContentType
from django.contrib.sessions.models import Session
from django.db import connection

from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Event,
    Firmware,
    FirmwareUpdate,
    LatestResource,
    Resource,
    ResourceType,
    Site,
    SiteMembership,
)
from sensordata.versions import version_key

REPO_ROOT = Path(__file__).resolve().parents[4]
SCRIPT_PATH = REPO_ROOT / "devtools" / "migrate_sqlite_to_postgres.py"


def _load_migration_module():
    module_name = "flownexus_migrate_sqlite_to_postgres"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


mig = _load_migration_module()


def _pg_config_from_django():
    settings_dict = connection.settings_dict
    return mig.PostgresConfig(
        host=str(settings_dict.get("HOST") or "127.0.0.1"),
        port=int(settings_dict.get("PORT") or 5432),
        dbname=str(settings_dict["NAME"]),
        user=str(settings_dict["USER"]),
        password=str(settings_dict["PASSWORD"]),
    )


def _create_legacy_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE django_content_type (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_label VARCHAR(100) NOT NULL,
            model VARCHAR(100) NOT NULL,
            UNIQUE(app_label, model)
        );
        CREATE TABLE auth_permission (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            content_type_id INTEGER NOT NULL,
            codename VARCHAR(100) NOT NULL,
            name VARCHAR(255) NOT NULL
        );
        CREATE TABLE auth_group (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(150) NOT NULL UNIQUE
        );
        CREATE TABLE auth_group_permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            group_id INTEGER NOT NULL,
            permission_id INTEGER NOT NULL
        );
        CREATE TABLE auth_user (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            password VARCHAR(128) NOT NULL,
            last_login DATETIME NULL,
            is_superuser BOOL NOT NULL,
            username VARCHAR(150) NOT NULL UNIQUE,
            first_name VARCHAR(150) NOT NULL,
            last_name VARCHAR(150) NOT NULL,
            email VARCHAR(254) NOT NULL,
            is_staff BOOL NOT NULL,
            is_active BOOL NOT NULL,
            date_joined DATETIME NOT NULL
        );
        CREATE TABLE auth_user_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            group_id INTEGER NOT NULL
        );
        CREATE TABLE auth_user_user_permissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            permission_id INTEGER NOT NULL
        );
        CREATE TABLE django_admin_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action_time DATETIME NOT NULL,
            object_id TEXT NULL,
            object_repr VARCHAR(200) NOT NULL,
            action_flag SMALLINT UNSIGNED NOT NULL,
            change_message TEXT NOT NULL,
            content_type_id INTEGER NULL,
            user_id INTEGER NOT NULL
        );
        CREATE TABLE django_session (
            session_key VARCHAR(40) NOT NULL PRIMARY KEY,
            session_data TEXT NOT NULL,
            expire_date DATETIME NOT NULL
        );
        CREATE TABLE sensordata_site (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name VARCHAR(255) NOT NULL UNIQUE,
            description TEXT NOT NULL,
            created_at DATETIME NOT NULL,
            is_active BOOL NOT NULL
        );
        CREATE TABLE sensordata_sitemembership (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            role VARCHAR(20) NOT NULL,
            can_view_overview BOOL NOT NULL,
            can_view_firmware BOOL NOT NULL,
            can_view_data_analysis BOOL NOT NULL,
            can_manage_firmware BOOL NOT NULL,
            can_perform_operations BOOL NOT NULL,
            can_manage_devices BOOL NOT NULL,
            joined_at DATETIME NOT NULL,
            site_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL
        );
        CREATE TABLE sensordata_resourcetype (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            object_id INTEGER NOT NULL,
            resource_id INTEGER NOT NULL,
            name VARCHAR(255) NOT NULL,
            data_type VARCHAR(50) NOT NULL,
            UNIQUE(object_id, resource_id)
        );
        CREATE TABLE sensordata_endpoint (
            endpoint VARCHAR(255) NOT NULL PRIMARY KEY,
            registered BOOL NOT NULL,
            site_id INTEGER NULL
        );
        CREATE TABLE sensordata_event (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type VARCHAR(100) NOT NULL,
            time DATETIME NOT NULL,
            endpoint_id VARCHAR(255) NOT NULL
        );
        CREATE TABLE sensordata_resource (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            int_value INTEGER NULL,
            float_value REAL NULL,
            str_value VARCHAR(512) NULL,
            binary_value BLOB NULL,
            timestamp_created DATETIME NULL,
            endpoint_id VARCHAR(255) NOT NULL,
            resource_type_id INTEGER NOT NULL
        );
        CREATE TABLE sensordata_eventresource (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            resource_id INTEGER NOT NULL,
            UNIQUE(event_id, resource_id)
        );
        CREATE TABLE sensordata_endpointoperation (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_type VARCHAR(100) NOT NULL,
            instance_id INTEGER UNSIGNED NOT NULL DEFAULT 0,
            status VARCHAR(100) NOT NULL,
            transmit_counter INTEGER NOT NULL,
            timestamp_created DATETIME NOT NULL,
            last_attempt DATETIME NULL,
            resource_id INTEGER NOT NULL
        );
        CREATE TABLE sensordata_firmware (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            version VARCHAR(100) NOT NULL UNIQUE,
            created_at DATETIME NOT NULL,
            binary VARCHAR(100) NOT NULL,
            is_deleted BOOL NOT NULL
        );
        CREATE TABLE sensordata_firmwareupdate (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            status VARCHAR(20) NOT NULL,
            state INTEGER NOT NULL,
            result INTEGER NOT NULL,
            failure_reason TEXT NOT NULL,
            completed_at DATETIME NULL,
            timestamp_created DATETIME NOT NULL,
            timestamp_updated DATETIME NOT NULL,
            endpoint_id VARCHAR(255) NOT NULL,
            execute_operation_id INTEGER NULL,
            firmware_id INTEGER NOT NULL,
            send_uri_operation_id INTEGER NULL
        );
        """
    )


def _populate_realistic_legacy_db(db_path: Path) -> dict[str, object]:
    """Populate a legacy SQLite DB covering every Plan 3 Step 6 rule."""
    admin_pw = make_password("admin-secret-pw")
    operator_pw = make_password("operator-secret-pw")
    long_str = ("line1\tcol2\\slash\n" + "x" * 600) + "-\u00b0C"
    opaque_payload = b"\x00\x01\xfe\xff\xde\xad\xbe\xef"
    op_opaque_payload = b"\xca\xfe\xba\xbe\x00\x42"

    reg_t1_ms = int(datetime(2026, 2, 10, 8, 0, 0, 250000, tzinfo=UTC).timestamp() * 1000)
    reg_t2_ms = int(datetime(2026, 2, 10, 9, 30, 15, 500000, tzinfo=UTC).timestamp() * 1000)
    reg_t3_ms = int(datetime(2026, 2, 10, 9, 0, 0, tzinfo=UTC).timestamp() * 1000)
    zeta_reg_ms = int(datetime(2026, 2, 9, 23, 59, 59, 123000, tzinfo=UTC).timestamp() * 1000)

    conn = sqlite3.connect(db_path)
    try:
        _create_legacy_schema(conn)

        # Intentionally offset content_type & permission IDs from Postgres defaults.
        conn.executemany(
            "INSERT INTO django_content_type (id, app_label, model) VALUES (?, ?, ?)",
            [
                (501, "sensordata", "endpoint"),
                (502, "sensordata", "firmware"),
                (503, "sensordata", "eventresource"),
            ],
        )
        conn.executemany(
            "INSERT INTO auth_permission (id, content_type_id, codename, name) VALUES (?, ?, ?, ?)",
            [
                (901, 501, "view_endpoint", "Can view endpoint"),
                (902, 502, "change_firmware", "Can change firmware"),
                (903, 503, "view_eventresource", "Can view event resource"),
                (904, 503, "add_eventresource", "Can add event resource"),
            ],
        )
        conn.execute("INSERT INTO auth_group (id, name) VALUES (10, 'Field Operators')")
        conn.executemany(
            "INSERT INTO auth_group_permissions (id, group_id, permission_id) VALUES (?, ?, ?)",
            [
                (1, 10, 901),
                (2, 10, 903),
            ],
        )
        conn.executemany(
            "INSERT INTO auth_user "
            "(id, password, last_login, is_superuser, username, first_name, last_name, "
            "email, is_staff, is_active, date_joined) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    admin_pw,
                    "2026-02-10 10:00:00.123456",
                    1,
                    "admin",
                    "Ada",
                    "Admin",
                    "admin@example.com",
                    1,
                    1,
                    "2025-01-01 00:00:00",
                ),
                (
                    2,
                    operator_pw,
                    None,
                    0,
                    "operator",
                    "Otto",
                    "Ops",
                    "ops@example.com",
                    0,
                    1,
                    "2025-06-15 12:30:00",
                ),
            ],
        )
        conn.execute("INSERT INTO auth_user_groups (id, user_id, group_id) VALUES (1, 2, 10)")
        conn.executemany(
            "INSERT INTO auth_user_user_permissions (id, user_id, permission_id) VALUES (?, ?, ?)",
            [
                (1, 2, 902),
                (2, 2, 904),
            ],
        )
        conn.executemany(
            "INSERT INTO django_admin_log "
            "(id, action_time, object_id, object_repr, action_flag, change_message, "
            "content_type_id, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    1,
                    "2026-02-01 11:00:00",
                    "urn:imei:alpha-01",
                    "alpha-01",
                    1,
                    "Added endpoint",
                    501,
                    1,
                ),
                (
                    2,
                    "2026-02-02 12:00:00",
                    "99",
                    "EventResource(99)",
                    3,
                    "Deleted legacy link",
                    503,
                    1,
                ),
            ],
        )
        conn.execute(
            "INSERT INTO django_session (session_key, session_data, expire_date) "
            "VALUES ('sess-key-01', 'encoded-session-data', '2026-12-31 23:59:59')"
        )

        conn.executemany(
            "INSERT INTO sensordata_site (id, name, description, created_at, is_active) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, "Site Alpha", "Primary plant", "2025-01-01 00:00:00", 1),
                (2, "Site Beta", "Remote lab", "2025-03-01 00:00:00", 0),
            ],
        )
        conn.executemany(
            "INSERT INTO sensordata_sitemembership "
            "(id, role, can_view_overview, can_view_firmware, can_view_data_analysis, "
            "can_manage_firmware, can_perform_operations, can_manage_devices, "
            "joined_at, site_id, user_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "USER", 1, 0, 1, 0, 0, 1, "2025-07-01 08:00:00", 1, 2),
                (2, "ADMIN", 1, 0, 1, 1, 1, 0, "2025-07-02 09:00:00", 2, 2),
                (3, "USER", 1, 1, 1, 0, 1, 0, "2025-07-03 10:00:00", 1, 1),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_resourcetype (id, object_id, resource_id, name, data_type) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, 3303, 5700, "temperature", "FLOAT"),
                (2, 3304, 5700, "humidity", "FLOAT"),
                (3, 3, 3, "firmware_version", "STRING"),
                (4, 5, 1, "package_uri", "STRING"),
                (5, 5, 2, "update", "NONE"),
                (6, 3, 13, "current_time", "INTEGER"),
                (7, 3303, 5701, "raw_blob", "OPAQUE"),
                (8, 10240, 0, "ep_registered", "INTEGER"),
                (9, 10240, 1, "ep_unregistered", "INTEGER"),
                (10, 10240, 2, "ep_registration_update", "INTEGER"),
            ],
        )

        # Insert endpoints out of alphabetical order to verify deterministic remapping.
        conn.executemany(
            "INSERT INTO sensordata_endpoint (endpoint, registered, site_id) VALUES (?, ?, ?)",
            [
                ("urn:imei:zeta-02", 0, 2),
                ("urn:imei:alpha-01", 1, 1),
                ("urn:imei:unassigned-03", 0, None),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_event (id, event_type, time, endpoint_id) VALUES (?, ?, ?, ?)",
            [
                (10, "3303", "2026-02-10 10:00:05", "urn:imei:alpha-01"),
                (11, "3303", "2026-02-10 10:05:00", "urn:imei:zeta-02"),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_firmware (id, version, created_at, binary, is_deleted) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (1, "1.0.0", "2026-01-10 00:00:00", "fw_1_0_0.bin", 0),
                (2, "0.9.0", "2025-12-01 00:00:00", "fw_0_9_0.bin", 1),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_resource "
            "(id, int_value, float_value, str_value, binary_value, timestamp_created, "
            "endpoint_id, resource_type_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # Cached temperature series + duplicates on natural PK (first row wins)
                (1, None, 21.5, None, None, "2026-02-10 10:00:00", "urn:imei:alpha-01", 1),
                (2, None, 99.9, None, None, "2026-02-10 10:00:00", "urn:imei:alpha-01", 1),
                (
                    3,
                    None,
                    88.8,
                    None,
                    None,
                    "2026-02-10T12:00:00+02:00",
                    "urn:imei:alpha-01",
                    1,
                ),
                (4, None, 22.0, None, None, "2026-02-10 10:00:01", "urn:imei:alpha-01", 1),
                # Humidity linked to same Event 10
                (5, None, 55.2, None, None, "2026-02-10 10:00:00", "urn:imei:alpha-01", 2),
                # Long string (> 512 chars) with newlines/tabs/backslashes/unicode
                (6, None, None, long_str, None, "2026-02-10 10:01:00", "urn:imei:alpha-01", 3),
                # 64-bit integer (> 2^31)
                (7, 5_000_000_123, None, None, None, "2026-02-10 10:02:00", "urn:imei:alpha-01", 6),
                # OPAQUE binary payload
                (
                    8,
                    None,
                    None,
                    None,
                    opaque_payload,
                    "2026-02-10 10:03:00",
                    "urn:imei:alpha-01",
                    7,
                ),
                # Object 10240 events for alpha-01:
                # id=9 is t1, id=10 is t2 (latest!), id=11 is stale out-of-order t3,
                # id=12 is a retry duplicate of t1 with a different SQLite receive timestamp.
                (9, reg_t1_ms, None, None, None, "2026-02-10 08:00:05", "urn:imei:alpha-01", 8),
                (10, reg_t2_ms, None, None, None, "2026-02-10 09:30:20", "urn:imei:alpha-01", 10),
                (11, reg_t3_ms, None, None, None, "2026-02-10 09:31:00", "urn:imei:alpha-01", 9),
                (12, reg_t1_ms, None, None, None, "2026-02-10 08:00:12", "urn:imei:alpha-01", 8),
                # Object 10240 event for zeta-02 + telemetry linked to Event 11
                (13, zeta_reg_ms, None, None, None, "2026-02-10 00:00:05", "urn:imei:zeta-02", 9),
                (14, None, 18.2, None, None, "2026-02-10 10:05:00", "urn:imei:zeta-02", 1),
                (15, None, 19.9, None, None, "2026-02-10 10:05:00", "urn:imei:zeta-02", 1),
                # Operation-referenced Resource rows (must NOT land in telemetry Resource!)
                (
                    100,
                    None,
                    None,
                    "https://fw.example/binaries/fw_1_0_0.bin",
                    None,
                    "2026-02-10 10:10:00",
                    "urn:imei:alpha-01",
                    4,
                ),
                (101, None, None, None, None, "2026-02-10 10:11:00", "urn:imei:alpha-01", 5),
                (
                    102,
                    None,
                    None,
                    None,
                    op_opaque_payload,
                    "2026-02-10 10:12:00",
                    "urn:imei:zeta-02",
                    7,
                ),
                (103, None, 25.5, None, None, "2026-02-10 10:13:00", "urn:imei:zeta-02", 1),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_eventresource (id, event_id, resource_id) VALUES (?, ?, ?)",
            [
                (1, 10, 1),
                (2, 10, 4),
                (3, 10, 5),
                (4, 11, 14),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_endpointoperation "
            "(id, operation_type, instance_id, status, transmit_counter, "
            "timestamp_created, last_attempt, resource_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    50,
                    "WRITE",
                    0,
                    "CONFIRMED",
                    1,
                    "2026-02-10 10:10:00",
                    "2026-02-10 10:10:02",
                    100,
                ),
                (51, "EXECUTE", 0, "QUEUED", 0, "2026-02-10 10:11:00", None, 101),
                (
                    52,
                    "WRITE",
                    2,
                    "FAILED",
                    3,
                    "2026-02-10 10:12:00",
                    "2026-02-10 10:12:30",
                    102,
                ),
                (53, "WRITE", 1, "SENDING", 1, "2026-02-10 10:13:00", None, 103),
            ],
        )

        conn.executemany(
            "INSERT INTO sensordata_firmwareupdate "
            "(id, status, state, result, failure_reason, completed_at, "
            "timestamp_created, timestamp_updated, endpoint_id, "
            "execute_operation_id, firmware_id, send_uri_operation_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    70,
                    "DOWNLOADING",
                    1,
                    0,
                    "",
                    None,
                    "2026-02-10 10:10:00",
                    "2026-02-10 10:10:05",
                    "urn:imei:alpha-01",
                    51,
                    1,
                    50,
                ),
                (
                    71,
                    "SUCCEEDED",
                    0,
                    1,
                    "",
                    "2026-02-01 12:00:00",
                    "2026-02-01 11:00:00",
                    "2026-02-01 12:00:00",
                    "urn:imei:alpha-01",
                    None,
                    2,
                    None,
                ),
            ],
        )

        conn.commit()
    finally:
        conn.close()

    return {
        "long_str": long_str,
        "opaque_payload": opaque_payload,
        "op_opaque_payload": op_opaque_payload,
        "reg_t1_ms": reg_t1_ms,
        "reg_t2_ms": reg_t2_ms,
        "reg_t3_ms": reg_t3_ms,
        "zeta_reg_ms": zeta_reg_ms,
    }


@pytest.mark.django_db(transaction=True)
class TestSqliteToPostgresMigration:
    def test_full_rehearsal_migration_end_to_end(self, tmp_path: Path):
        sqlite_path = tmp_path / "legacy.sqlite3"
        expected = _populate_realistic_legacy_db(sqlite_path)

        report = mig.migrate_sqlite_to_postgres(
            sqlite_path,
            _pg_config_from_django(),
            truncate=True,
        )

        # 1. Dropped duplicates report per endpoint and path
        assert report.total_dropped_duplicates == 4
        assert [(d.endpoint, d.path, d.dropped_count) for d in report.dropped_duplicates] == [
            ("urn:imei:alpha-01", "10240/0/0", 1),
            ("urn:imei:alpha-01", "3303/0/5700", 2),
            ("urn:imei:zeta-02", "3303/0/5700", 1),
        ]
        rendered = report.format_text()
        assert "urn:imei:alpha-01  3303/0/5700: 2 dropped" in rendered
        assert "urn:imei:alpha-01  10240/0/0: 1 dropped" in rendered
        assert "urn:imei:zeta-02  3303/0/5700: 1 dropped" in rendered

        assert report.endpoint_operation_resources_transferred == 4
        assert report.event_resource_links_migrated == 4
        assert report.registration_events_migrated == 4
        assert report.endpoints_with_registration_timestamp == 2
        assert report.dropped_obsolete_permissions == {
            "auth_group_permissions": 1,
            "auth_user_user_permissions": 1,
        }
        assert report.nulled_admin_log_content_types == 1

        # 2. Deterministic string -> integer Endpoint PK remapping + last_registration_event_at
        endpoints = list(Endpoint.objects.select_related("site").order_by("id"))
        assert [(e.id, e.endpoint, e.registered, e.site_id) for e in endpoints] == [
            (1, "urn:imei:alpha-01", True, 1),
            (2, "urn:imei:unassigned-03", False, 3),
            (3, "urn:imei:zeta-02", False, 2),
        ]
        alpha, unassigned, zeta = endpoints
        assert unassigned.site == Site.default()
        assert unassigned.site.name == "Default"
        assert Site.objects.filter(is_default=True).count() == 1
        assert alpha.last_registration_event_at == datetime(
            2026, 2, 10, 9, 30, 15, 500000, tzinfo=UTC
        )
        assert unassigned.last_registration_event_at is None
        assert zeta.last_registration_event_at == datetime(
            2026, 2, 9, 23, 59, 59, 123000, tzinfo=UTC
        )

        # 3. Telemetry Resource rows: duplicates dropped (first wins), operations excluded
        # Total legacy rows = 19; minus 4 operation rows; minus 4 duplicates = 11 telemetry rows.
        assert Resource.objects.count() == 11
        assert report.table_counts["sensordata_resource"] == 11
        keys = ("endpoint_id", "resource_type_id", "instance_id", "resource_instance_id")
        assert LatestResource.objects.count() == Resource.objects.values(*keys).distinct().count()
        assert report.table_counts["sensordata_latestresource"] == LatestResource.objects.count()
        for row in LatestResource.objects.filter(
            resource_type__object_id=3, resource_type__resource_id=3, instance_id=0
        ).select_related("endpoint"):
            version = row.str_value.strip()
            assert (row.endpoint.firmware_version, row.endpoint.firmware_version_key) == (
                version,
                version_key(version),
            )

        # Verify zero operation-only ResourceType rows (5/1, 5/2) leaked into Resource
        assert not Resource.objects.filter(resource_type__object_id=5).exists()
        assert not Resource.objects.filter(
            endpoint=zeta, resource_type__object_id=3303, resource_type__resource_id=5701
        ).exists()
        assert not Resource.objects.filter(endpoint=zeta, float_value=25.5).exists()

        # Verify first-row-wins on natural PK collisions and EventResource -> Resource.event_id
        alpha_temps = list(
            Resource.objects.filter(
                endpoint=alpha, resource_type__object_id=3303, resource_type__resource_id=5700
            ).order_by("timestamp_created")
        )
        assert [
            (r.float_value, r.event_id, r.instance_id, r.resource_instance_id) for r in alpha_temps
        ] == [
            (21.5, 10, 0, -1),
            (22.0, 10, 0, -1),
        ]

        zeta_temps = list(
            Resource.objects.filter(
                endpoint=zeta, resource_type__object_id=3303, resource_type__resource_id=5700
            )
        )
        assert len(zeta_temps) == 1
        assert zeta_temps[0].float_value == 18.2
        assert zeta_temps[0].event_id == 11

        # Verify EventResource link on humidity as well
        humidity = Resource.objects.get(endpoint=alpha, resource_type__object_id=3304)
        assert humidity.event_id == 10
        assert humidity.float_value == 55.2

        # Verify long string (>512), 64-bit integer, and OPAQUE binary round-trip
        fw_ver = Resource.objects.get(
            endpoint=alpha, resource_type__object_id=3, resource_type__resource_id=3
        )
        assert fw_ver.str_value == expected["long_str"]
        assert fw_ver.event_id is None

        big_int = Resource.objects.get(
            endpoint=alpha, resource_type__object_id=3, resource_type__resource_id=13
        )
        assert big_int.int_value == 5_000_000_123

        opaque = Resource.objects.get(
            endpoint=alpha, resource_type__object_id=3303, resource_type__resource_id=5701
        )
        assert bytes(opaque.binary_value) == expected["opaque_payload"]

        # Verify object 10240 timestamp_created derived from int_value (epoch ms -> UTC)
        alpha_regs = list(
            Resource.objects.filter(endpoint=alpha, resource_type__object_id=10240).order_by(
                "timestamp_created"
            )
        )
        assert [
            (r.resource_type.resource_id, r.int_value, r.timestamp_created) for r in alpha_regs
        ] == [
            (0, expected["reg_t1_ms"], datetime(2026, 2, 10, 8, 0, 0, 250000, tzinfo=UTC)),
            (1, expected["reg_t3_ms"], datetime(2026, 2, 10, 9, 0, 0, tzinfo=UTC)),
            (2, expected["reg_t2_ms"], datetime(2026, 2, 10, 9, 30, 15, 500000, tzinfo=UTC)),
        ]

        # 4. EndpointOperation target & typed value transfer
        ops = {
            op.id: op
            for op in EndpointOperation.objects.select_related("endpoint", "resource_type")
        }
        assert set(ops) == {50, 51, 52, 53}

        assert ops[50].endpoint_id == alpha.id
        assert (ops[50].resource_type.object_id, ops[50].resource_type.resource_id) == (5, 1)
        assert ops[50].instance_id == 0
        assert ops[50].str_value == "https://fw.example/binaries/fw_1_0_0.bin"
        assert ops[50].status == EndpointOperation.Status.CONFIRMED
        assert ops[50].last_attempt == datetime(2026, 2, 10, 10, 10, 2, tzinfo=UTC)

        assert ops[51].endpoint_id == alpha.id
        assert (ops[51].resource_type.object_id, ops[51].resource_type.resource_id) == (5, 2)
        assert ops[51].get_value() is None
        assert ops[51].last_attempt is None

        assert ops[52].endpoint_id == zeta.id
        assert ops[52].instance_id == 2
        assert bytes(ops[52].binary_value) == expected["op_opaque_payload"]
        assert ops[52].transmit_counter == 3

        assert ops[53].endpoint_id == zeta.id
        assert ops[53].instance_id == 1
        assert ops[53].float_value == 25.5

        # 5. Event, Firmware, FirmwareUpdate remapping
        ev10 = Event.objects.get(id=10)
        assert ev10.endpoint_id == alpha.id
        ev11 = Event.objects.get(id=11)
        assert ev11.endpoint_id == zeta.id

        fw_updates = {fu.id: fu for fu in FirmwareUpdate.objects.all()}
        assert fw_updates[70].endpoint_id == alpha.id
        assert fw_updates[70].send_uri_operation_id == 50
        assert fw_updates[70].execute_operation_id == 51
        assert fw_updates[70].firmware_id == 1
        assert fw_updates[71].status == FirmwareUpdate.Status.SUCCEEDED
        assert fw_updates[71].completed_at == datetime(2026, 2, 1, 12, 0, 0, tzinfo=UTC)
        assert Firmware.objects.get(id=2).is_deleted is True

        # 6. Auth, permissions, SiteMembership, admin log, sessions
        admin_user = User.objects.get(username="admin")
        assert admin_user.is_superuser is True
        assert admin_user.check_password("admin-secret-pw")

        operator = User.objects.get(username="operator")
        assert operator.check_password("operator-secret-pw")
        assert operator.has_perm("sensordata.view_endpoint")
        assert operator.has_perm("sensordata.change_firmware")
        assert not operator.has_perm("sensordata.delete_firmware")

        roles = {m.id: (m.role, m.fleet_access) for m in SiteMembership.objects.all()}
        assert roles == {
            1: (SiteMembership.Role.VIEWER, True),
            2: (SiteMembership.Role.ADMIN, True),
            3: (SiteMembership.Role.OPERATOR, True),
        }

        endpoint_ct = ContentType.objects.get_for_model(Endpoint)
        log1 = LogEntry.objects.get(id=1)
        assert log1.content_type_id == endpoint_ct.id
        assert log1.object_id == "urn:imei:alpha-01"
        log2 = LogEntry.objects.get(id=2)
        assert log2.content_type_id is None

        assert Session.objects.filter(session_key="sess-key-01").exists()

        # 7. Sequences reset cleanly so subsequent inserts allocate IDs > MAX(id)
        new_site = Site.objects.create(name="Site Gamma")
        assert new_site.id > 3
        new_ep = Endpoint.objects.create(endpoint="urn:imei:new-04", site=new_site)
        assert new_ep.id > 3
        new_group = Group.objects.create(name="Auditors")
        assert new_group.id > 10
        new_user = User.objects.create_user(username="fresh-user", password="pw")
        assert new_user.id > 2
        new_rt = ResourceType.objects.create(
            object_id=3315, resource_id=5700, name="barometer", data_type="FLOAT"
        )
        assert new_rt.id > 10
        new_op = EndpointOperation.objects.create(
            endpoint=new_ep, resource_type=new_rt, operation_type="READ"
        )
        assert new_op.id > 53
        new_fw = Firmware.objects.create(version="2.0.0", binary="fw_2_0_0.bin")
        assert new_fw.id > 2
        new_fu = FirmwareUpdate.objects.create(endpoint=new_ep, firmware=new_fw)
        assert new_fu.id > 71

    def test_null_timestamp_created_aborts_before_writing(self, tmp_path: Path):
        sqlite_path = tmp_path / "null_ts.sqlite3"
        _populate_realistic_legacy_db(sqlite_path)

        conn = sqlite3.connect(sqlite_path)
        try:
            conn.executemany(
                "INSERT INTO sensordata_resource "
                "(id, int_value, float_value, str_value, binary_value, timestamp_created, "
                "endpoint_id, resource_type_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (200, None, 12.3, None, None, None, "urn:imei:alpha-01", 1),
                    (201, None, 14.5, None, None, "   ", "urn:imei:zeta-02", 2),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        # Seed a marker row in Postgres to prove --truncate does NOT touch Postgres on failure.
        marker_site = Site.objects.create(name="Pre-Existing Marker Site")

        with pytest.raises(mig.MigrationValidationError) as exc_info:
            mig.migrate_sqlite_to_postgres(
                sqlite_path,
                _pg_config_from_django(),
                truncate=True,
            )

        err = exc_info.value
        assert [(r.resource_id, r.endpoint, r.path) for r in err.null_timestamp_rows] == [
            (200, "urn:imei:alpha-01", "3303/0/5700"),
            (201, "urn:imei:zeta-02", "3304/0/5700"),
        ]
        msg = str(err)
        assert "2 telemetry Resource row(s) with NULL or empty timestamp_created" in msg
        assert "urn:imei:alpha-01  3303/0/5700: 1" in msg
        assert "urn:imei:zeta-02  3304/0/5700: 1" in msg
        assert "id=200" in msg
        assert "id=201" in msg

        # Target Postgres DB must be completely untouched.
        assert Site.objects.filter(pk=marker_site.pk).exists()
        assert Endpoint.objects.count() == 0

    def test_10240_null_int_value_aborts_before_writing(self, tmp_path: Path):
        sqlite_path = tmp_path / "bad_10240.sqlite3"
        _populate_realistic_legacy_db(sqlite_path)

        conn = sqlite3.connect(sqlite_path)
        try:
            conn.execute(
                "INSERT INTO sensordata_resource "
                "(id, int_value, float_value, str_value, binary_value, timestamp_created, "
                "endpoint_id, resource_type_id) "
                "VALUES (250, NULL, NULL, NULL, NULL, "
                "'2026-02-10 10:00:00', 'urn:imei:alpha-01', 8)"
            )
            conn.commit()
        finally:
            conn.close()

        marker_site = Site.objects.create(name="Marker Unchanged")

        with pytest.raises(mig.MigrationValidationError, match="Object 10240 resource id=250"):
            mig.migrate_sqlite_to_postgres(
                sqlite_path,
                _pg_config_from_django(),
                truncate=True,
            )

        assert Site.objects.filter(pk=marker_site.pk).exists()

    def test_repeatability_non_empty_guard_and_truncate_rerun(self, tmp_path: Path):
        sqlite_path = tmp_path / "repeatable.sqlite3"
        _populate_realistic_legacy_db(sqlite_path)
        pg_config = _pg_config_from_django()

        # Ensure clean empty target for first run without --truncate.
        with pg_config.connect(autocommit=True) as conn, conn.cursor() as cur:
            tables_sql = ", ".join(mig.TARGET_DATA_TABLES)
            cur.execute(f"TRUNCATE TABLE {tables_sql} RESTART IDENTITY CASCADE")

        first_report = mig.migrate_sqlite_to_postgres(sqlite_path, pg_config, truncate=False)
        assert first_report.truncated is False

        # Re-running without --truncate must abort cleanly and report non-empty tables.
        with pytest.raises(mig.TargetNotEmptyError) as exc_info:
            mig.migrate_sqlite_to_postgres(sqlite_path, pg_config, truncate=False)
        assert "sensordata_endpoint" in exc_info.value.non_empty_tables
        assert "sensordata_resource" in exc_info.value.non_empty_tables

        # Re-running with --truncate produces identical deterministic state.
        second_report = mig.migrate_sqlite_to_postgres(sqlite_path, pg_config, truncate=True)
        assert second_report.truncated is True
        assert second_report.table_counts == first_report.table_counts
        assert second_report.dropped_duplicates == first_report.dropped_duplicates
        assert list(Endpoint.objects.order_by("id").values_list("id", "endpoint")) == [
            (1, "urn:imei:alpha-01"),
            (2, "urn:imei:unassigned-03"),
            (3, "urn:imei:zeta-02"),
        ]
        assert Resource.objects.count() == 11

    def test_dry_run_validates_and_reports_without_touching_postgres(self, tmp_path: Path):
        sqlite_path = tmp_path / "dry_run.sqlite3"
        _populate_realistic_legacy_db(sqlite_path)

        marker = Site.objects.create(name="Untouched By Dry Run")
        report = mig.migrate_sqlite_to_postgres(sqlite_path, pg_config=None, dry_run=True)

        assert report.dry_run is True
        assert report.truncated is False
        assert report.table_counts["sensordata_resource"] == 11
        assert report.total_dropped_duplicates == 4
        assert report.endpoint_operation_resources_transferred == 4
        assert report.registration_events_migrated == 4
        assert Site.objects.filter(pk=marker.pk).exists()
        assert Endpoint.objects.count() == 0

    def test_continuous_aggregate_auto_refresh(self, tmp_path: Path):
        sqlite_path = tmp_path / "cagg.sqlite3"
        _populate_realistic_legacy_db(sqlite_path)
        pg_config = _pg_config_from_django()
        hourly_view = "test_migrator_resource_hourly"
        daily_view = "test_migrator_resource_daily"

        with pg_config.connect(autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {daily_view} CASCADE")
            cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {hourly_view} CASCADE")
            cur.execute(
                f"""
                CREATE MATERIALIZED VIEW {hourly_view}
                WITH (timescaledb.continuous) AS
                SELECT
                    time_bucket(INTERVAL '1 hour', timestamp_created) AS bucket,
                    endpoint_id,
                    COUNT(*) AS value_count
                FROM sensordata_resource
                GROUP BY bucket, endpoint_id
                WITH NO DATA
                """
            )
            cur.execute(
                f"""
                CREATE MATERIALIZED VIEW {daily_view}
                WITH (timescaledb.continuous) AS
                SELECT
                    time_bucket(INTERVAL '1 day', bucket) AS bucket,
                    endpoint_id,
                    SUM(value_count)::bigint AS value_count
                FROM {hourly_view}
                GROUP BY time_bucket(INTERVAL '1 day', bucket), endpoint_id
                WITH NO DATA
                """
            )

        try:
            report = mig.migrate_sqlite_to_postgres(sqlite_path, pg_config, truncate=True)
            hourly_idx = next(
                i
                for i, name in enumerate(report.refreshed_continuous_aggregates)
                if name.endswith(hourly_view)
            )
            daily_idx = next(
                i
                for i, name in enumerate(report.refreshed_continuous_aggregates)
                if name.endswith(daily_view)
            )
            # Hierarchical child (daily) must refresh AFTER parent (hourly), despite sorting first.
            assert hourly_idx < daily_idx

            with pg_config.connect(autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT COALESCE(SUM(value_count), 0) FROM {hourly_view}")
                hourly_total = int(cur.fetchone()[0])
                cur.execute(f"SELECT COALESCE(SUM(value_count), 0) FROM {daily_view}")
                daily_total = int(cur.fetchone()[0])
            assert hourly_total == 11
            assert daily_total == 11
        finally:
            with pg_config.connect(autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {daily_view} CASCADE")
                cur.execute(f"DROP MATERIALIZED VIEW IF EXISTS {hourly_view} CASCADE")

    def test_cli_invocation_and_json_report(self, tmp_path: Path):
        sqlite_path = tmp_path / "cli_legacy.sqlite3"
        json_report_path = tmp_path / "report.json"
        _populate_realistic_legacy_db(sqlite_path)
        pg_config = _pg_config_from_django()

        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_PATH),
                str(sqlite_path),
                "--postgres-host",
                pg_config.host,
                "--postgres-port",
                str(pg_config.port),
                "--postgres-db",
                pg_config.dbname,
                "--postgres-user",
                pg_config.user,
                "--postgres-password",
                pg_config.password,
                "--truncate",
                "--json-report",
                str(json_report_path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert "SQLite -> PostgreSQL migration COMPLETED" in result.stdout
        assert "Dropped natural-PK duplicates: 4" in result.stdout

        payload = json.loads(json_report_path.read_text(encoding="utf-8"))
        assert payload["total_dropped_duplicates"] == 4
        assert payload["table_counts"]["sensordata_resource"] == 11
        assert payload["endpoint_operation_resources_transferred"] == 4

        # Verify CLI returns non-zero on invalid SQLite DB (NULL timestamp_created).
        bad_path = tmp_path / "cli_bad.sqlite3"
        _populate_realistic_legacy_db(bad_path)
        conn = sqlite3.connect(bad_path)
        try:
            conn.execute(
                "INSERT INTO sensordata_resource "
                "(id, float_value, timestamp_created, endpoint_id, resource_type_id) "
                "VALUES (300, 1.0, NULL, 'urn:imei:alpha-01', 1)"
            )
            conn.commit()
        finally:
            conn.close()

        bad_result = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), str(bad_path), "--dry-run"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_result.returncode == 1
        assert "NULL or empty timestamp_created" in bad_result.stderr


def test_toposort_continuous_aggregates_orders_parents_before_children():
    rows = [
        (
            "public",
            "sensordata_resource_daily",
            "_timescaledb_internal",
            "_materialized_hypertable_2",
            "_timescaledb_internal",
            "_materialized_hypertable_3",
        ),
        (
            "public",
            "sensordata_resource_hourly",
            "public",
            "sensordata_resource",
            "_timescaledb_internal",
            "_materialized_hypertable_2",
        ),
        (
            "public",
            "sensordata_resource_monthly",
            "_timescaledb_internal",
            "_materialized_hypertable_3",
            "_timescaledb_internal",
            "_materialized_hypertable_4",
        ),
        (
            "public",
            "alpha_independent_cagg",
            "public",
            "sensordata_resource",
            "_timescaledb_internal",
            "_materialized_hypertable_5",
        ),
    ]
    ordered = mig._toposort_continuous_aggregates(rows)
    assert ordered == [
        ("public", "alpha_independent_cagg"),
        ("public", "sensordata_resource_hourly"),
        ("public", "sensordata_resource_daily"),
        ("public", "sensordata_resource_monthly"),
    ]


def test_sqlite_uri_handles_special_path_characters(tmp_path: Path):
    sqlite_path = tmp_path / "legacy#100%?copy.sqlite3"
    _populate_realistic_legacy_db(sqlite_path)

    report = mig.migrate_sqlite_to_postgres(sqlite_path, pg_config=None, dry_run=True)
    assert report.table_counts["sensordata_resource"] == 11


def test_dangling_event_resource_event_id_aborts_in_preflight(tmp_path: Path):
    sqlite_path = tmp_path / "dangling_event_resource.sqlite3"
    _populate_realistic_legacy_db(sqlite_path)

    conn = sqlite3.connect(sqlite_path)
    try:
        conn.execute(
            "INSERT INTO sensordata_eventresource (id, event_id, resource_id) VALUES (99, 9999, 6)"
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(
        mig.MigrationValidationError,
        match="EventResource id=99 references unknown Event id=9999",
    ):
        mig.migrate_sqlite_to_postgres(sqlite_path, pg_config=None, dry_run=True)
