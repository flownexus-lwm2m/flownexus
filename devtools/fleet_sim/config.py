# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""YAML configuration schema and validation for the simulated fleet."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

DEFAULT_NATIVE_BINARY = Path("devtools/zephyr/client/build/zephyr/zephyr.exe")
DEFAULT_QUEUE_BINARY = Path("devtools/zephyr/client/build-queue/zephyr/zephyr.exe")
DEFAULT_LOG_DIR = Path("devtools/fleet_sim/logs")
_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})


class ConfigError(ValueError):
    """Raised when a fleet simulator YAML configuration is invalid."""


@dataclass(frozen=True)
class ChurnConfig:
    enabled: bool = False
    count: int = 2
    interval_seconds: float = 120.0
    down_seconds: float = 30.0


@dataclass(frozen=True)
class NativeSimConfig:
    online_count: int = 6
    queue_count: int = 4
    endpoint_prefix: str = "native_sim"
    binary: Path | None = None
    queue_binary: Path | None = None
    stagger_seconds: float = 0.2
    queue_wakeup_seconds: float = 120.0
    churn: ChurnConfig = field(default_factory=ChurnConfig)


@dataclass(frozen=True)
class RenodeConfig:
    count: int = 2
    endpoint_prefix: str = "renode"
    initial_firmware: str = "v1.0.0"
    runtime: str | None = None
    fota_tcp_ports: tuple[int, ...] | None = None


@dataclass(frozen=True)
class FleetSimConfig:
    server_uri: str = "coap://127.0.0.1:5683"
    http_port: int = 8000
    fota_http_host: str | None = None
    fota_http_port: int | None = None
    log_dir: Path = DEFAULT_LOG_DIR
    log_max_bytes: int = 10_485_760
    log_backup_count: int = 2
    status_interval_seconds: float = 60.0
    telemetry_interval_seconds: float = 30.0
    native_sim: NativeSimConfig = field(default_factory=NativeSimConfig)
    renode: RenodeConfig = field(default_factory=RenodeConfig)

    @property
    def server_scheme(self) -> str:
        return urlparse(self.server_uri).scheme

    @property
    def server_host(self) -> str:
        host = urlparse(self.server_uri).hostname
        assert host is not None
        return host

    @property
    def server_port(self) -> int:
        parsed = urlparse(self.server_uri)
        if parsed.port is not None:
            return parsed.port
        return 5684 if parsed.scheme == "coaps" else 5683

    @property
    def is_local_server(self) -> bool:
        return self.server_host in _LOCAL_HOSTS

    def effective_renode_upstream_host(self) -> str | None:
        if self.fota_http_host:
            return self.fota_http_host
        if self.is_local_server:
            return None
        return self.server_host

    def effective_renode_tcp_ports(self) -> tuple[int, ...]:
        if self.renode.fota_tcp_ports is not None:
            return self.renode.fota_tcp_ports
        return (self.fota_http_port or self.http_port,)

    def effective_renode_runtime(self) -> str:
        return self.renode.runtime or os.environ.get("CONTAINER_RUNTIME", "podman")

    def resolved_log_dir(self, repo_root: Path) -> Path:
        return self.log_dir if self.log_dir.is_absolute() else repo_root / self.log_dir

    def resolved_native_binary(self, repo_root: Path) -> Path:
        path = self.native_sim.binary or DEFAULT_NATIVE_BINARY
        return path if path.is_absolute() else repo_root / path

    def resolved_queue_binary(self, repo_root: Path) -> Path:
        path = self.native_sim.queue_binary or DEFAULT_QUEUE_BINARY
        return path if path.is_absolute() else repo_root / path


def _require_mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{name} must be a mapping")
    return value


def _require_int(value: Any, name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


def _require_port(value: Any, name: str) -> int:
    port = _require_int(value, name, minimum=1)
    if port > 65535:
        raise ConfigError(f"{name} must be <= 65535")
    return port


def _require_float(value: Any, name: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number")
    result = float(value)
    if minimum is not None and result < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return result


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be a boolean")
    return value


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{name} must be a non-empty string")
    return value.strip()


def _parse_optional_path(value: Any, name: str) -> Path | None:
    if value is None:
        return None
    return Path(_require_non_empty_str(value, name))


def _validate_server_uri(value: Any) -> str:
    uri = _require_non_empty_str(value, "server_uri")
    parsed = urlparse(uri)
    if parsed.scheme not in {"coap", "coaps"}:
        raise ConfigError("server_uri must use the coap:// or coaps:// scheme")
    if not parsed.hostname:
        raise ConfigError("server_uri must include a hostname")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"server_uri has an invalid port: {exc}") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError("server_uri port must be between 1 and 65535")
    return uri


def parse_config(raw: Any, *, target: str | None = None) -> FleetSimConfig:
    """Validate a parsed YAML mapping into a ``FleetSimConfig``."""

    data = _require_mapping(raw, "config")
    targets_raw = data.get("targets")
    target_cfg: dict[str, Any] = {}
    if targets_raw is not None:
        targets_map = _require_mapping(targets_raw, "targets")
        if not targets_map:
            raise ConfigError("targets must not be empty")
        selected = target or data.get("target")
        if selected is None:
            raise ConfigError("target must be set when targets is defined")
        selected_name = _require_non_empty_str(selected, "target")
        if selected_name not in targets_map:
            available = ", ".join(sorted(targets_map))
            raise ConfigError(f"Unknown target {selected_name!r} (available: {available})")
        target_cfg = _require_mapping(targets_map[selected_name], f"targets.{selected_name}")
    elif target is not None:
        raise ConfigError(f"Unknown target {target!r} (no targets defined in config)")

    server_uri = _validate_server_uri(
        target_cfg.get("server_uri", data.get("server_uri", "coap://127.0.0.1:5683"))
    )
    http_port = _require_port(target_cfg.get("http_port", data.get("http_port", 8000)), "http_port")
    raw_fota_host = target_cfg.get("fota_http_host", data.get("fota_http_host"))
    fota_http_host = (
        _require_non_empty_str(raw_fota_host, "fota_http_host")
        if raw_fota_host is not None
        else None
    )
    raw_fota_port = target_cfg.get("fota_http_port", data.get("fota_http_port"))
    fota_http_port = (
        _require_port(raw_fota_port, "fota_http_port") if raw_fota_port is not None else None
    )
    log_dir = Path(_require_non_empty_str(data.get("log_dir", str(DEFAULT_LOG_DIR)), "log_dir"))
    log_max_bytes = _require_int(data.get("log_max_bytes", 10_485_760), "log_max_bytes", minimum=1)
    log_backup_count = _require_int(data.get("log_backup_count", 2), "log_backup_count", minimum=0)
    status_interval_seconds = _require_float(
        data.get("status_interval_seconds", 60.0), "status_interval_seconds", minimum=0.1
    )
    telemetry_interval_seconds = _require_float(
        data.get("telemetry_interval_seconds", 30.0), "telemetry_interval_seconds", minimum=0.0
    )

    ns_raw = _require_mapping(data.get("native_sim"), "native_sim")
    churn_raw = _require_mapping(ns_raw.get("churn"), "native_sim.churn")
    churn_enabled = _require_bool(churn_raw.get("enabled", False), "native_sim.churn.enabled")
    churn_count = _require_int(churn_raw.get("count", 2), "native_sim.churn.count", minimum=0)
    churn_interval = _require_float(
        churn_raw.get("interval_seconds", 120.0), "native_sim.churn.interval_seconds", minimum=0.0
    )
    churn_down = _require_float(
        churn_raw.get("down_seconds", 30.0), "native_sim.churn.down_seconds", minimum=0.0
    )
    if churn_enabled:
        if churn_interval <= 0:
            raise ConfigError("native_sim.churn.interval_seconds must be > 0 when enabled")
        if churn_down <= 0:
            raise ConfigError("native_sim.churn.down_seconds must be > 0 when enabled")
    churn = ChurnConfig(
        enabled=churn_enabled,
        count=churn_count,
        interval_seconds=churn_interval,
        down_seconds=churn_down,
    )
    native_sim = NativeSimConfig(
        online_count=_require_int(
            ns_raw.get("online_count", 6), "native_sim.online_count", minimum=0
        ),
        queue_count=_require_int(ns_raw.get("queue_count", 4), "native_sim.queue_count", minimum=0),
        endpoint_prefix=_require_non_empty_str(
            ns_raw.get("endpoint_prefix", "native_sim"), "native_sim.endpoint_prefix"
        ),
        binary=_parse_optional_path(ns_raw.get("binary"), "native_sim.binary"),
        queue_binary=_parse_optional_path(ns_raw.get("queue_binary"), "native_sim.queue_binary"),
        stagger_seconds=_require_float(
            ns_raw.get("stagger_seconds", 0.2), "native_sim.stagger_seconds", minimum=0.0
        ),
        queue_wakeup_seconds=_require_float(
            ns_raw.get("queue_wakeup_seconds", 120.0),
            "native_sim.queue_wakeup_seconds",
            minimum=0.0,
        ),
        churn=churn,
    )

    renode_raw = _require_mapping(data.get("renode"), "renode")
    initial_fw = _require_non_empty_str(
        renode_raw.get("initial_firmware", "v1.0.0"), "renode.initial_firmware"
    )
    if initial_fw not in {"v1.0.0", "v2.0.0"}:
        raise ConfigError("renode.initial_firmware must be 'v1.0.0' or 'v2.0.0'")
    runtime_val = renode_raw.get("runtime")
    runtime = _require_non_empty_str(runtime_val, "renode.runtime") if runtime_val else None
    if runtime is not None and runtime not in {"podman", "docker"}:
        raise ConfigError("renode.runtime must be 'podman' or 'docker'")
    raw_ports = renode_raw.get("fota_tcp_ports")
    fota_tcp_ports: tuple[int, ...] | None = None
    if raw_ports is not None:
        if not isinstance(raw_ports, list):
            raise ConfigError("renode.fota_tcp_ports must be a list of port numbers")
        fota_tcp_ports = tuple(
            _require_port(p, f"renode.fota_tcp_ports[{i}]") for i, p in enumerate(raw_ports)
        )
    renode = RenodeConfig(
        count=_require_int(renode_raw.get("count", 2), "renode.count", minimum=0),
        endpoint_prefix=_require_non_empty_str(
            renode_raw.get("endpoint_prefix", "renode"), "renode.endpoint_prefix"
        ),
        initial_firmware=initial_fw,
        runtime=runtime,
        fota_tcp_ports=fota_tcp_ports,
    )

    if native_sim.online_count == 0 and native_sim.queue_count == 0 and renode.count == 0:
        raise ConfigError("At least one device source (native_sim or renode) must be enabled")

    return FleetSimConfig(
        server_uri=server_uri,
        http_port=http_port,
        fota_http_host=fota_http_host,
        fota_http_port=fota_http_port,
        log_dir=log_dir,
        log_max_bytes=log_max_bytes,
        log_backup_count=log_backup_count,
        status_interval_seconds=status_interval_seconds,
        telemetry_interval_seconds=telemetry_interval_seconds,
        native_sim=native_sim,
        renode=renode,
    )


def load_config(path: Path, *, target: str | None = None) -> FleetSimConfig:
    """Load and validate a YAML configuration file from disk."""

    if not path.is_file():
        raise ConfigError(f"Configuration file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse YAML in {path}: {exc}") from exc
    return parse_config(raw, target=target)
