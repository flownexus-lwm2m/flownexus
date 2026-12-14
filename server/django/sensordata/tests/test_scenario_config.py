#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Validation and deterministic helpers for mock scenario files (no database)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from sensordata.scenario_config import (
    ScenarioConfigError,
    offset_time,
    parse_lwm2m_path,
    resolve_time,
    validate_scenario_config,
)

SCENARIOS = Path(__file__).resolve().parents[4] / "devtools" / "mock" / "scenarios"


def test_bundled_scenarios_are_valid():
    for path in sorted(SCENARIOS.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        validate_scenario_config(data, path.stem)


def _review_state(endpoint):
    if not endpoint.get("registered", False):
        has_time = (
            endpoint.get("last_registration_event_at") is not None
            or endpoint.get("last_registration_age_seconds") is not None
            or endpoint.get("last_seen_at") is not None
            or endpoint.get("last_seen_age_seconds") is not None
        )
        return "offline" if has_time else "never"
    if endpoint.get("binding_mode", "").endswith("Q"):
        age = endpoint.get("last_seen_age_seconds", 0)
        registration_age = endpoint.get("last_registration_age_seconds", 0)
        if min(age, registration_age) > 93:
            return "sleeping"
    return "online"


def test_review_scenario_contains_review_cases():
    data = yaml.safe_load((SCENARIOS / "review.yaml").read_text(encoding="utf-8"))
    validate_scenario_config(data, "review")

    site_names = {site["name"] for site in data["sites"]}
    assert any(name.startswith("Empty Depot") for name in site_names)
    endpoints = {entry["endpoint"]: entry for entry in data["endpoints"]}
    assert {_review_state(entry) for entry in endpoints.values()} == {
        "online",
        "sleeping",
        "offline",
        "never",
    }
    assert any(entry.get("site") is None for entry in endpoints.values())
    assert any("<script>" in entry.get("site", "") for entry in endpoints.values())
    assert any("<img" in name for name in endpoints)
    assert any(
        "<script>" in resource["value"]
        for endpoint in endpoints.values()
        for resource in endpoint.get("resources", [])
        if isinstance(resource["value"], str)
    )
    assert any(
        "<script>" in (operation.get("type") or operation.get("operation_type", ""))
        for endpoint in endpoints.values()
        for operation in endpoint.get("operations", [])
    )
    assert any(
        operation.get("status") == "FAILED"
        for endpoint in endpoints.values()
        for operation in endpoint.get("operations", [])
    )
    assert any(
        update.get("status") == "FAILED"
        for endpoint in endpoints.values()
        for update in endpoint.get("firmware_updates", [])
    )
    assert data["devices"]["simulated_count"] == 0
    roles = {
        role
        for user in data["users"]
        for membership in user.get("sites", [])
        for role in [membership.get("role", "VIEWER")]
    }
    assert roles == {"VIEWER", "OPERATOR", "ADMIN"}
    assert any(user.get("is_superuser") for user in data["users"])
    assert any(
        membership.get("fleet_access") is False
        for user in data["users"]
        for membership in user.get("sites", [])
    )


def _minimal_config():
    return {
        "devices": {"count": 1},
        "sites": [{"name": "Site"}],
        "users": [
            {
                "username": "admin",
                "password": "admin",
                "is_superuser": True,
                "sites": [],
            }
        ],
    }


def test_unknown_field_is_rejected():
    config = _minimal_config()
    config["endpoints"] = [{"endpoint": "ep", "typo": True}]
    with pytest.raises(ScenarioConfigError, match="unknown field"):
        validate_scenario_config(config, "broken")


def test_time_fields_are_mutually_exclusive():
    config = _minimal_config()
    config["endpoints"] = [
        {
            "endpoint": "ep",
            "last_registration_event_at": "2026-01-01T00:00:00Z",
            "last_registration_age_seconds": 10,
        }
    ]
    with pytest.raises(ScenarioConfigError, match="not both"):
        validate_scenario_config(config, "broken")


def test_endpoints_and_assignments_conflict():
    config = _minimal_config()
    config["device_assignments"] = {"Site": [1]}
    config["endpoints"] = [{"endpoint": "ep"}]
    with pytest.raises(ScenarioConfigError, match="not both"):
        validate_scenario_config(config, "broken")


def test_active_update_per_endpoint_is_limited():
    config = _minimal_config()
    config["firmware"] = [{"version": "v1"}]
    config["endpoints"] = [
        {
            "endpoint": "ep",
            "firmware_updates": [
                {"firmware": "v1", "status": "PENDING"},
                {"firmware": "v1", "status": "DOWNLOADING"},
            ],
        }
    ]
    with pytest.raises(ScenarioConfigError, match="active firmware update"):
        validate_scenario_config(config, "broken")


def test_resolve_time_accepts_relative_and_explicit_values():
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    assert resolve_time(
        {"last_seen_age_seconds": 30}, "last_seen_at", "last_seen_age_seconds", label="ep", now=now
    ) == now - timedelta(seconds=30)
    assert resolve_time(
        {"last_seen_at": "2026-12-14T11:00:00Z"},
        "last_seen_at",
        "last_seen_age_seconds",
        label="ep",
        now=now,
    ) == datetime(2026, 12, 14, 11, 0, tzinfo=UTC)
    assert resolve_time({}, "last_seen_at", "last_seen_age_seconds", label="ep", now=now) is None
    assert offset_time(now, {"age_seconds": 5}, "age_seconds", default=0) == now - timedelta(
        seconds=5
    )


def test_parse_lwm2m_path():
    assert parse_lwm2m_path("/3/0/3", label="path") == (3, 0, 3, -1)
    assert parse_lwm2m_path("3303/0/5700/1", label="path") == (3303, 0, 5700, 1)
    with pytest.raises(ScenarioConfigError):
        parse_lwm2m_path("/3/0", label="path")
    with pytest.raises(ScenarioConfigError):
        parse_lwm2m_path("/3/0/not-a-number", label="path")
