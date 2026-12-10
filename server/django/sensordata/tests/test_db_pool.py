#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import runpy
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.db import connection, connections, transaction

import core.settings as core_settings_module
from core.db import close_db_pools, release_db_connections
from sensordata.factories import EndpointFactory, EndpointOperationFactory, ResourceFactory
from sensordata.models import ResourceType
from sensordata.tasks import read_device_object, read_firmware_object, send_operation

SETTINGS_PATH = Path(core_settings_module.__file__)


class TestDatabaseSettings:
    def _load_settings(self, monkeypatch, overrides: dict[str, str]):
        monkeypatch.setenv("DJANGO_DEBUG", "True")
        for key in (
            "POSTGRES_HOST",
            "POSTGRES_PORT",
            "POSTGRES_DB",
            "POSTGRES_USER",
            "POSTGRES_PASSWORD",
            "DJANGO_DB_POOL_MIN_SIZE",
            "DJANGO_DB_POOL_MAX_SIZE",
            "DJANGO_DB_POOL_TIMEOUT",
        ):
            monkeypatch.delenv(key, raising=False)
        for key, value in overrides.items():
            monkeypatch.setenv(key, value)
        return runpy.run_path(str(SETTINGS_PATH))

    def test_defaults_use_postgresql_with_pool(self, monkeypatch):
        ns = self._load_settings(monkeypatch, {})
        db = ns["DATABASES"]["default"]
        assert db["ENGINE"] == "django.db.backends.postgresql"
        assert db["HOST"] == "127.0.0.1"
        assert db["PORT"] == "5432"
        assert db["NAME"] == "flownexus"
        assert db["USER"] == "flownexus"
        assert db["CONN_MAX_AGE"] == 0
        assert db["CONN_HEALTH_CHECKS"] is True
        assert db["OPTIONS"]["pool"] == {"min_size": 1, "max_size": 6, "timeout": 30}

    def test_pool_max_size_zero_disables_pool(self, monkeypatch):
        ns = self._load_settings(monkeypatch, {"DJANGO_DB_POOL_MAX_SIZE": "0"})
        assert "pool" not in ns["DATABASES"]["default"]["OPTIONS"]

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"DJANGO_DB_POOL_MAX_SIZE": "not-an-int"}, "DJANGO_DB_POOL_MAX_SIZE"),
            ({"DJANGO_DB_POOL_MIN_SIZE": "-1"}, "DJANGO_DB_POOL_MIN_SIZE"),
            ({"DJANGO_DB_POOL_TIMEOUT": "0"}, "DJANGO_DB_POOL_TIMEOUT"),
            (
                {"DJANGO_DB_POOL_MIN_SIZE": "8", "DJANGO_DB_POOL_MAX_SIZE": "6"},
                "cannot exceed",
            ),
        ],
    )
    def test_invalid_pool_settings_raise(self, monkeypatch, overrides, match):
        with pytest.raises(ImproperlyConfigured, match=match):
            self._load_settings(monkeypatch, overrides)


@pytest.mark.django_db
def test_timescaledb_extension_is_installed():
    with connection.cursor() as cursor:
        cursor.execute("SELECT extname FROM pg_extension WHERE extname = 'timescaledb'")
        row = cursor.fetchone()
    assert row == ("timescaledb",)


@pytest.mark.django_db(transaction=True)
def test_release_db_connections_respects_atomic_blocks():
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    assert connection.connection is not None

    with transaction.atomic():
        release_db_connections()
        assert connection.connection is not None

    release_db_connections()
    assert connection.connection is None


def test_close_db_pools_closes_process_wide_pools_from_uninitialized_thread(monkeypatch):
    default_conn = connections["default"]
    pools = default_conn._connection_pools
    fake_pool = MagicMock()
    had_existing = "default" in pools
    existing_pool = pools.get("default")

    monkeypatch.setitem(connections.settings["default"]["OPTIONS"], "pool", True)
    pools["default"] = fake_pool
    errors: list[BaseException] = []

    def run_in_other_thread():
        try:
            # This thread never initialized connections['default'] in its local.
            close_db_pools()
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    try:
        t = threading.Thread(target=run_in_other_thread)
        t.start()
        t.join()
        assert not errors
        fake_pool.close.assert_called_once_with()
        assert "default" not in pools

        # Calling again with no active pool is a no-op and does not instantiate a pool.
        close_db_pools()
        assert "default" not in pools
    finally:
        if had_existing:
            pools["default"] = existing_pool
        else:
            pools.pop("default", None)


@pytest.mark.django_db
def test_send_operation_releases_db_connection_before_leshan_http():
    endpoint = EndpointFactory(endpoint="urn:imei:pool-release-op")
    rt = ResourceType.objects.create(
        object_id=3303, resource_id=5700, name="temperature", data_type=ResourceType.FLOAT
    )
    resource = ResourceFactory(endpoint=endpoint, resource_type=rt, float_value=21.5)
    operation = EndpointOperationFactory(resource=resource, operation_type="send")

    call_order: list[str] = []
    mock_resp = MagicMock(status_code=200)

    def fake_release():
        call_order.append("release")

    def fake_put(*args, **kwargs):
        call_order.append("http")
        return mock_resp

    with (
        patch("sensordata.tasks.release_db_connections", side_effect=fake_release),
        patch("sensordata.tasks.requests.put", side_effect=fake_put),
    ):
        send_operation(operation.id)

    assert call_order == ["release", "http"]


@pytest.mark.django_db
@pytest.mark.parametrize("task_fn", [read_device_object, read_firmware_object])
def test_read_tasks_release_db_connection_before_leshan_http(task_fn):
    call_order: list[str] = []
    mock_resp = MagicMock(status_code=503, text="offline")

    def fake_release():
        call_order.append("release")

    def fake_get(*args, **kwargs):
        call_order.append("http")
        return mock_resp

    with (
        patch("sensordata.tasks.release_db_connections", side_effect=fake_release),
        patch("sensordata.tasks.requests.get", side_effect=fake_get),
    ):
        task_fn("urn:imei:pool-release-read")

    assert call_order == ["release", "http"]
