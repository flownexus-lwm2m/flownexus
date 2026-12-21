#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Validation and deterministic time helpers for mock scenario YAML files.

Scenario files can describe richer data than the original site/user/device-count
placeholders. All new sections are optional; existing scenarios keep working.

Top-level keys:
    scenario_name, description, devices, device_assignments, sites, users,
    firmware, endpoints

Endpoint entry keys:
    endpoint, site, registered, lifetime, binding_mode,
    last_registration_event_at | last_registration_age_seconds,
    last_seen_at | last_seen_age_seconds,
    resources, operations, firmware_updates

Relative ages are seconds before the scenario load time. They keep states such as
online/sleeping stable and avoid storing absolute timestamps that expire later.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

ROLES = {"VIEWER", "OPERATOR", "ADMIN"}
OPERATION_STATUSES = {"SENDING", "QUEUED", "CONFIRMED", "FAILED", "AMBIGUOUS", "CANCELLED"}
UPDATE_STATUSES = {
    "PENDING",
    "URI_SENT",
    "DOWNLOADING",
    "DOWNLOADED",
    "UPDATING",
    "VERIFYING",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
}
ACTIVE_UPDATE_STATUSES = {
    "PENDING",
    "URI_SENT",
    "DOWNLOADING",
    "DOWNLOADED",
    "UPDATING",
    "VERIFYING",
}
UPDATE_STATES = set(range(4))
UPDATE_RESULTS = set(range(10))

TOP_LEVEL_KEYS = {
    "scenario_name",
    "description",
    "devices",
    "device_assignments",
    "sites",
    "users",
    "firmware",
    "endpoints",
}
DEVICE_KEYS = {"count", "interval", "simulated_count"}
SITE_KEYS = {"name", "description"}
USER_KEYS = {"username", "password", "is_superuser", "sites"}
MEMBERSHIP_KEYS = {"name", "role", "fleet_access"}
FIRMWARE_KEYS = {"version", "content", "deleted", "age_seconds"}
ENDPOINT_KEYS = {
    "endpoint",
    "site",
    "registered",
    "lifetime",
    "binding_mode",
    "last_registration_event_at",
    "last_registration_age_seconds",
    "last_seen_at",
    "last_seen_age_seconds",
    "resources",
    "operations",
    "firmware_updates",
}
RESOURCE_KEYS = {"path", "value", "age_seconds", "timestamp"}
OPERATION_KEYS = {
    "path",
    "type",
    "operation_type",
    "value",
    "status",
    "transmit_counter",
    "age_seconds",
    "confirmed_age_seconds",
    "last_attempt_age_seconds",
    "actor",
}
UPDATE_KEYS = {
    "firmware",
    "status",
    "state",
    "result",
    "failure_reason",
    "age_seconds",
    "completed_age_seconds",
    "actor",
    "cancelled_by",
}


class ScenarioConfigError(ValueError):
    """Raised when a scenario YAML file has invalid or incomplete fields."""


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ScenarioConfigError(f"{label} must be a mapping")
    return value


def _list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ScenarioConfigError(f"{label} must be a list")
    return value


def _known_keys(data: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ScenarioConfigError(f"{label}: unknown field(s): {', '.join(unknown)}")


def _bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ScenarioConfigError(f"{label} must be true or false")
    return value


def _int(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScenarioConfigError(f"{label} must be an integer")
    if value < minimum:
        raise ScenarioConfigError(f"{label} must be >= {minimum}")
    return value


def _number(value: Any, label: str, *, minimum: float = 0, exclusive: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScenarioConfigError(f"{label} must be a number")
    if exclusive and value <= minimum:
        raise ScenarioConfigError(f"{label} must be > {minimum}")
    if value < minimum:
        raise ScenarioConfigError(f"{label} must be >= {minimum}")
    return float(value)


def _string(value: Any, label: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str):
        raise ScenarioConfigError(f"{label} must be a string")
    if nonempty and not value.strip():
        raise ScenarioConfigError(f"{label} must not be empty")
    return value


def parse_timestamp(value: Any, *, label: str) -> datetime:
    """Parse an ISO-8601 timestamp with an explicit timezone."""
    text = _string(value, label)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ScenarioConfigError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ScenarioConfigError(f"{label} must include a timezone, for example Z")
    return parsed


def validate_time_fields(entry: dict[str, Any], at_field: str, age_field: str, label: str) -> None:
    """Validate a timestamp/age pair: both allowed individually, not together."""
    has_at = entry.get(at_field) is not None
    has_age = entry.get(age_field) is not None
    if has_at and has_age:
        raise ScenarioConfigError(f"{label}: define either {at_field} or {age_field}, not both")
    if has_at:
        parse_timestamp(entry[at_field], label=f"{label}.{at_field}")
    if has_age:
        _number(entry[age_field], f"{label}.{age_field}")


def resolve_time(
    entry: dict[str, Any],
    at_field: str,
    age_field: str,
    *,
    label: str,
    now: datetime | None = None,
) -> datetime | None:
    """Return the explicit timestamp or ``now - age_seconds``; None when neither is set."""
    validate_time_fields(entry, at_field, age_field, label)
    if entry.get(at_field) is not None:
        return parse_timestamp(entry[at_field], label=f"{label}.{at_field}")
    if entry.get(age_field) is not None:
        if now is None:
            return None
        return now - timedelta(seconds=float(entry[age_field]))
    return None


def offset_time(
    now: datetime, entry: dict[str, Any], age_field: str, *, default: float | None = None
) -> datetime | None:
    """Return ``now - age_field`` or ``now - default``; None if neither is set."""
    if entry.get(age_field) is not None:
        return now - timedelta(seconds=float(entry[age_field]))
    if default is not None:
        return now - timedelta(seconds=default)
    return None


def parse_lwm2m_path(
    value: Any, *, label: str, levels: tuple[int, ...] = (3, 4)
) -> tuple[int, int, int, int]:
    """Parse /obj/inst/res[/resinst] into ids, with -1 for a missing resource instance."""
    text = _string(value, label)
    stripped = text.strip("/")
    parts = stripped.split("/") if stripped else []
    if len(parts) not in levels or not all(part.isdigit() for part in parts):
        allowed = " or ".join("/".join(["obj", "inst", *["res"] * (n - 2)]) for n in levels)
        raise ScenarioConfigError(f"{label} must be an LwM2M path ({allowed})")
    numbers = [int(part) for part in parts]
    object_id, instance_id, resource_id = numbers[:3]
    resource_instance_id = numbers[3] if len(numbers) == 4 else -1
    if object_id > 65535 or instance_id > 65534 or resource_id > 65535:
        raise ScenarioConfigError(f"{label} has an id outside the LwM2M range")
    if resource_instance_id > 65534:
        raise ScenarioConfigError(f"{label} has a resource instance outside the LwM2M range")
    return object_id, instance_id, resource_id, resource_instance_id


def validate_scenario_config(config: Any, config_name: str) -> None:
    """Validate a loaded scenario mapping and raise ScenarioConfigError on problems."""
    data = _mapping(config, "Scenario config")
    _known_keys(data, TOP_LEVEL_KEYS, f"Scenario '{config_name}'")

    missing = [key for key in ("devices", "sites", "users") if key not in data]
    if missing:
        raise ScenarioConfigError(f"Scenario '{config_name}' missing keys: {', '.join(missing)}")

    _validate_devices(_mapping(data["devices"], "Scenario 'devices'"))
    site_names = _validate_sites(data["sites"])
    usernames = _validate_users(data["users"], site_names)
    _validate_device_assignments(data.get("device_assignments", {}))
    _validate_firmware(data.get("firmware", []))

    if "endpoints" in data:
        if data.get("device_assignments"):
            raise ScenarioConfigError("Define either 'endpoints' or 'device_assignments', not both")
        _validate_endpoints(data["endpoints"], site_names=site_names, usernames=usernames)


def _validate_devices(devices: dict[str, Any]) -> None:
    _known_keys(devices, DEVICE_KEYS, "devices")
    if "count" in devices:
        _int(devices["count"], "devices.count")
    if "interval" in devices:
        _number(devices["interval"], "devices.interval", exclusive=True)
    if "simulated_count" in devices:
        _int(devices["simulated_count"], "devices.simulated_count")
        if "count" in devices and devices["simulated_count"] > devices["count"]:
            raise ScenarioConfigError("devices.simulated_count must not exceed devices.count")


def _validate_sites(sites_config: Any) -> set[str]:
    sites = _list(sites_config, "sites")
    if not sites:
        raise ScenarioConfigError("Scenario must define at least one site")
    names: set[str] = set()
    for index, raw in enumerate(sites, start=1):
        site = _mapping(raw, f"sites[{index}]")
        _known_keys(site, SITE_KEYS, f"sites[{index}]")
        name = _string(site.get("name"), f"sites[{index}].name")
        if len(name) > 255:
            raise ScenarioConfigError(f"sites[{index}].name is longer than 255 characters")
        if name in names:
            raise ScenarioConfigError(f"Duplicate site name: {name}")
        names.add(name)
        if "description" in site:
            _string(site["description"], f"sites[{index}].description", nonempty=False)
    return names


def _validate_users(users_config: Any, site_names: set[str]) -> set[str]:
    users = _list(users_config, "users")
    if not users:
        raise ScenarioConfigError("Scenario must define at least one user")
    usernames: set[str] = set()
    for index, raw in enumerate(users, start=1):
        user = _mapping(raw, f"users[{index}]")
        _known_keys(user, USER_KEYS, f"users[{index}]")
        username = _string(user.get("username"), f"users[{index}].username")
        _string(user.get("password"), f"users[{index}].password")
        if username in usernames:
            raise ScenarioConfigError(f"Duplicate username: {username}")
        usernames.add(username)
        if "is_superuser" in user:
            _bool(user["is_superuser"], f"users[{index}].is_superuser")
        memberships = _list(user.get("sites", []), f"users[{index}].sites")
        for member_index, raw_membership in enumerate(memberships, start=1):
            label = f"users[{index}].sites[{member_index}]"
            membership = _mapping(raw_membership, label)
            _known_keys(membership, MEMBERSHIP_KEYS, label)
            site_name = _string(membership.get("name"), f"{label}.name")
            if site_name not in site_names:
                raise ScenarioConfigError(f"Unknown site '{site_name}' in {label}")
            if "role" in membership and membership["role"] not in ROLES:
                raise ScenarioConfigError(
                    f"{label}.role must be one of: {', '.join(sorted(ROLES))}"
                )
            if "fleet_access" in membership:
                _bool(membership["fleet_access"], f"{label}.fleet_access")
    return usernames


def _validate_device_assignments(assignments: Any) -> None:
    mapping = _mapping(assignments, "device_assignments")
    for site_name, device_ids in mapping.items():
        _string(site_name, "device_assignments site name")
        ids = _list(device_ids, f"device_assignments['{site_name}']")
        for index, device_id in enumerate(ids, start=1):
            _int(device_id, f"device_assignments['{site_name}'][{index}]", minimum=1)


def _validate_firmware(firmware_config: Any) -> set[str]:
    firmware = _list(firmware_config, "firmware")
    versions: set[str] = set()
    for index, raw in enumerate(firmware, start=1):
        label = f"firmware[{index}]"
        image = _mapping(raw, label)
        _known_keys(image, FIRMWARE_KEYS, label)
        version = _string(image.get("version"), f"{label}.version")
        if len(version) > 100:
            raise ScenarioConfigError(f"{label}.version is longer than 100 characters")
        if version in versions:
            raise ScenarioConfigError(f"Duplicate firmware version: {version}")
        versions.add(version)
        if "content" in image:
            _string(image["content"], f"{label}.content", nonempty=False)
        if "deleted" in image:
            _bool(image["deleted"], f"{label}.deleted")
        if "age_seconds" in image:
            _number(image["age_seconds"], f"{label}.age_seconds")
    return versions


def _validate_endpoints(
    endpoints_config: Any,
    *,
    site_names: set[str],
    usernames: set[str],
) -> None:
    endpoints = _list(endpoints_config, "endpoints")
    names: set[str] = set()
    for index, raw in enumerate(endpoints, start=1):
        label = f"endpoints[{index}]"
        endpoint = _mapping(raw, label)
        _known_keys(endpoint, ENDPOINT_KEYS, label)
        name = _string(endpoint.get("endpoint"), f"{label}.endpoint")
        if len(name) > 255:
            raise ScenarioConfigError(f"{label}.endpoint is longer than 255 characters")
        if name in names:
            raise ScenarioConfigError(f"Duplicate endpoint name: {name}")
        names.add(name)
        site_name = endpoint.get("site")
        if site_name is not None:
            site_name = _string(site_name, f"{label}.site")
            if site_name not in site_names:
                raise ScenarioConfigError(f"Unknown site '{site_name}' in {label}")
        if "registered" in endpoint:
            _bool(endpoint["registered"], f"{label}.registered")
        if endpoint.get("lifetime") is not None:
            _int(endpoint["lifetime"], f"{label}.lifetime")
        if endpoint.get("binding_mode") is not None:
            binding = _string(endpoint["binding_mode"], f"{label}.binding_mode", nonempty=False)
            if len(binding) > 8:
                raise ScenarioConfigError(f"{label}.binding_mode is longer than 8 characters")
        validate_time_fields(
            endpoint,
            "last_registration_event_at",
            "last_registration_age_seconds",
            label,
        )
        validate_time_fields(endpoint, "last_seen_at", "last_seen_age_seconds", label)
        _validate_resources(endpoint.get("resources", []), label)
        _validate_operations(endpoint.get("operations", []), label, usernames=usernames)
        _validate_updates(endpoint.get("firmware_updates", []), label, usernames=usernames)


def _validate_resources(resources_config: Any, parent: str) -> None:
    resources = _list(resources_config, f"{parent}.resources")
    for index, raw in enumerate(resources, start=1):
        label = f"{parent}.resources[{index}]"
        resource = _mapping(raw, label)
        _known_keys(resource, RESOURCE_KEYS, label)
        parse_lwm2m_path(resource.get("path"), label=f"{label}.path")
        if "value" not in resource or resource["value"] is None:
            raise ScenarioConfigError(f"{label}.value is required")
        if isinstance(resource["value"], (list, dict)):
            raise ScenarioConfigError(f"{label}.value must be a scalar")
        validate_time_fields(resource, "timestamp", "age_seconds", label)


def _validate_operations(operations_config: Any, parent: str, *, usernames: set[str]) -> None:
    operations = _list(operations_config, f"{parent}.operations")
    for index, raw in enumerate(operations, start=1):
        label = f"{parent}.operations[{index}]"
        operation = _mapping(raw, label)
        _known_keys(operation, OPERATION_KEYS, label)
        parse_lwm2m_path(operation.get("path"), label=f"{label}.path", levels=(3,))
        op_type = operation.get("type", operation.get("operation_type"))
        if (
            "type" in operation
            and "operation_type" in operation
            and (operation["type"] != operation["operation_type"])
        ):
            raise ScenarioConfigError(f"{label}: 'type' and 'operation_type' disagree")
        op_type = _string(op_type, f"{label}.type")
        if len(op_type) > 100:
            raise ScenarioConfigError(f"{label}.type is longer than 100 characters")
        status = operation.get("status", "QUEUED")
        if status not in OPERATION_STATUSES:
            raise ScenarioConfigError(
                f"{label}.status must be one of: {', '.join(sorted(OPERATION_STATUSES))}"
            )
        if "transmit_counter" in operation:
            _int(operation["transmit_counter"], f"{label}.transmit_counter")
        if operation.get("value") is not None and isinstance(operation["value"], (list, dict)):
            raise ScenarioConfigError(f"{label}.value must be a scalar")
        for field in ("age_seconds", "confirmed_age_seconds", "last_attempt_age_seconds"):
            if operation.get(field) is not None:
                _number(operation[field], f"{label}.{field}")
        if operation.get("actor") is not None:
            actor = _string(operation["actor"], f"{label}.actor")
            if actor not in usernames:
                raise ScenarioConfigError(f"{label}.actor references unknown user '{actor}'")


def _validate_updates(updates_config: Any, parent: str, *, usernames: set[str]) -> None:
    updates = _list(updates_config, f"{parent}.firmware_updates")
    active = 0
    for index, raw in enumerate(updates, start=1):
        label = f"{parent}.firmware_updates[{index}]"
        update = _mapping(raw, label)
        _known_keys(update, UPDATE_KEYS, label)
        _string(update.get("firmware"), f"{label}.firmware")
        status = update.get("status", "PENDING")
        if status not in UPDATE_STATUSES:
            raise ScenarioConfigError(
                f"{label}.status must be one of: {', '.join(sorted(UPDATE_STATUSES))}"
            )
        if status in ACTIVE_UPDATE_STATUSES:
            active += 1
        if update.get("state") is not None:
            state = _int(update["state"], f"{label}.state")
            if state not in UPDATE_STATES:
                raise ScenarioConfigError(f"{label}.state must be between 0 and 3")
        if update.get("result") is not None:
            result = _int(update["result"], f"{label}.result")
            if result not in UPDATE_RESULTS:
                raise ScenarioConfigError(f"{label}.result must be between 0 and 9")
        if "failure_reason" in update:
            _string(update["failure_reason"], f"{label}.failure_reason", nonempty=False)
        for field in ("age_seconds", "completed_age_seconds"):
            if update.get(field) is not None:
                _number(update[field], f"{label}.{field}")
        for field in ("actor", "cancelled_by"):
            if update.get(field) is not None:
                username = _string(update[field], f"{label}.{field}")
                if username not in usernames:
                    raise ScenarioConfigError(
                        f"{label}.{field} references unknown user '{username}'"
                    )
    if active > 1:
        raise ScenarioConfigError(f"{parent} has more than one active firmware update")
