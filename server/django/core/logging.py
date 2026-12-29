#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_SAFE_EVENT_RE = re.compile(r"[^a-z0-9._-]+")
_VALID_LOG_LEVELS = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}

_SAFE_FIELD_KEYS = frozenset({"token_prefix", "token_name", "token_scope"})
_SAFE_TOKEN_ACTOR_RE = re.compile(r"^token:(?:fnx_[A-Za-z0-9_-]{8}|unknown)$")

_SENSITIVE_KEY_TOKENS = (
    "password",
    "passwd",
    "secret",
    "token",
    "cookie",
    "authorization",
    "csrf",
    "private_key",
    "api_key",
    "sessionid",
)

_SENSITIVE_TEXT_PATTERNS = (
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic|token)\s+)\S+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)(['\"]?\b(?:sessionid|passw(?:or)?d|api_key|\w*secret_key|\w*token)\b['\"]?"
            r"\s*[:=]\s*['\"]?)([^'\"\s;,}\]]+)"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED PRIVATE KEY]",
    ),
)

_PROTECTED_ENVELOPE_KEYS = frozenset(
    {"ts", "level", "service", "category", "event", "msg", "logger"}
)

_request_id_var: ContextVar[str | None] = ContextVar("flownexus_request_id", default=None)
_actor_var: ContextVar[str | None] = ContextVar("flownexus_actor", default=None)
_device_id_var: ContextVar[str | None] = ContextVar("flownexus_device_id", default=None)
_UNSET = object()
_service_name: str = "django"

audit_logger = logging.getLogger("flownexus.audit")


def resolve_log_level(raw: str | None = None, default: str = "INFO") -> str:
    """Validate LOG_LEVEL against standard Python logging levels."""
    candidate = (raw if raw is not None else os.getenv("LOG_LEVEL", default)).strip().upper()
    if candidate == "WARN":
        candidate = "WARNING"
    return candidate if candidate in _VALID_LOG_LEVELS else default


def get_service_name() -> str:
    return _service_name


def set_service_name(name: str) -> None:
    global _service_name
    _service_name = name


def generate_request_id() -> str:
    return uuid.uuid4().hex


def validate_request_id(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = raw.strip()
    if _REQUEST_ID_RE.match(candidate):
        return candidate
    return None


def get_request_id() -> str | None:
    return _request_id_var.get()


def set_request_id(request_id: str | None) -> Token[str | None]:
    return _request_id_var.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    _request_id_var.reset(token)


def get_actor() -> str | None:
    return _actor_var.get()


def get_device_id() -> str | None:
    return _device_id_var.get()


@contextmanager
def log_context(
    *,
    device_id: Any = _UNSET,
    actor: Any = _UNSET,
    request_id: Any = _UNSET,
) -> Iterator[None]:
    """Bind correlation contextvars for the duration of a with-block."""
    tokens: list[tuple[ContextVar[str | None], Token[str | None]]] = []
    if request_id is not _UNSET:
        tokens.append((_request_id_var, _request_id_var.set(request_id)))
    if actor is not _UNSET:
        tokens.append((_actor_var, _actor_var.set(actor)))
    if device_id is not _UNSET:
        tokens.append(
            (_device_id_var, _device_id_var.set(str(device_id) if device_id is not None else None))
        )
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


def actor_from_user(user: Any) -> str:
    """Format an authenticated Django user as 'user:<username>' or 'user:anonymous'."""
    if user is not None and getattr(user, "is_authenticated", False):
        username = getattr(user, "username", "") or getattr(user, "get_username", lambda: "")()
        if username:
            return f"user:{username}"
    return "user:anonymous"


def anonymize_ip(value: str | None) -> str | None:
    """Truncate to IPv4 /24 or IPv6 /48; unparsable input yields None."""
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False).network_address)


def client_ip(request: Any) -> str | None:
    """Truncated client IP, trusting the first X-Forwarded-For hop set by nginx."""
    if request is None:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if forwarded:
        return anonymize_ip(forwarded.split(",")[0])
    return anonymize_ip(request.META.get("REMOTE_ADDR"))


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered in _SAFE_FIELD_KEYS:
        return False
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def redact_text(text: str) -> str:
    redacted = text
    for pattern, replacement in _SENSITIVE_TEXT_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_value(value: Any, key: str | None = None) -> Any:
    if key is not None and _is_sensitive_key(key):
        return "[REDACTED]"
    if isinstance(value, bytes | bytearray | memoryview):
        return f"<bytes:{len(value)}>"
    if isinstance(value, str):
        if key == "actor" and _SAFE_TOKEN_ACTOR_RE.fullmatch(value):
            return value
        return redact_text(value)
    if isinstance(value, Mapping):
        return {str(k): redact_value(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in value]
    return value


def _default_event(record: logging.LogRecord) -> str:
    sanitized = _SAFE_EVENT_RE.sub("_", record.name.lower()).strip("._")
    return f"{sanitized or 'app'}.log"


class JsonFormatter(logging.Formatter):
    """Single-line JSON formatter implementing the flownexus log envelope."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")
        category = getattr(record, "category", "ops")
        payload: dict[str, Any] = {
            "ts": ts[:-3] + "Z",
            "level": record.levelname,
            "service": get_service_name(),
            "category": category if category in ("ops", "audit") else "ops",
            "event": getattr(record, "event", None) or _default_event(record),
            "msg": redact_text(record.getMessage()),
            "logger": record.name,
        }
        fields = {
            "request_id": get_request_id(),
            "device_id": get_device_id(),
            **getattr(record, "flownexus_fields", {}),
        }
        for key, val in fields.items():
            if val is not None and key not in _PROTECTED_ENVELOPE_KEYS:
                payload[key] = redact_value(val, key=key)

        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        elif record.exc_text:
            payload["exception"] = redact_text(record.exc_text)

        return json.dumps(payload, default=lambda obj: redact_text(str(obj)), separators=(",", ":"))


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    msg: str,
    *,
    category: str = "ops",
    exc_info: Any = None,
    **fields: Any,
) -> None:
    """Log a structured event; correlation IDs are snapshotted from the context."""
    fields["request_id"] = fields.get("request_id") or get_request_id()
    device_id = fields.get("device_id") or get_device_id()
    fields["device_id"] = str(device_id) if device_id is not None else None
    if fields.get("duration_ms") is not None:
        fields["duration_ms"] = round(fields["duration_ms"], 2)
    extra = {
        "category": category,
        "event": event,
        "flownexus_fields": {key: val for key, val in fields.items() if val is not None},
    }
    logger.log(level, msg, extra=extra, exc_info=exc_info)


def log_audit(
    event: str,
    msg: str,
    *,
    outcome: str = "success",
    actor: str | None = None,
    **fields: Any,
) -> None:
    """Emit a security audit event at INFO with category='audit'."""
    log_event(
        audit_logger,
        logging.INFO,
        event,
        msg,
        category="audit",
        actor=actor or get_actor() or "system",
        outcome=outcome,
        **fields,
    )


class BoundLogger:
    """Structured logger that adds its bound fields to every event."""

    __slots__ = ("_bound", "_logger")

    def __init__(self, logger: logging.Logger, bound: Mapping[str, Any] | None = None) -> None:
        self._logger = logger
        self._bound = dict(bound or {})

    def _merge(self, fields: dict[str, Any]) -> dict[str, Any]:
        return {**self._bound, **{key: val for key, val in fields.items() if val is not None}}

    def bind(self, **fields: Any) -> BoundLogger:
        return BoundLogger(self._logger, self._merge(fields))

    def is_enabled_for(self, level: int) -> bool:
        return self._logger.isEnabledFor(level)

    def log(self, level: int, event: str, msg: str, **fields: Any) -> None:
        log_event(self._logger, level, event, msg, **self._merge(fields))

    def debug(self, event: str, msg: str, **fields: Any) -> None:
        self.log(logging.DEBUG, event, msg, **fields)

    def info(self, event: str, msg: str, **fields: Any) -> None:
        self.log(logging.INFO, event, msg, **fields)

    def warning(self, event: str, msg: str, **fields: Any) -> None:
        self.log(logging.WARNING, event, msg, **fields)

    def error(self, event: str, msg: str, **fields: Any) -> None:
        self.log(logging.ERROR, event, msg, **fields)

    def audit(self, event: str, msg: str, **fields: Any) -> None:
        log_audit(event, msg, **self._merge(fields))


def get_logger(name: str, **bound: Any) -> BoundLogger:
    return BoundLogger(logging.getLogger(name), bound)
