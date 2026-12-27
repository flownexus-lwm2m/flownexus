#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from django.contrib.auth.signals import user_logged_in, user_logged_out, user_login_failed

from core.logging import actor_from_user, client_ip, log_audit


def firmware_audit_metadata(firmware: Any) -> dict[str, Any]:
    """Return firmware metadata (filename, size_bytes) without binary bytes."""
    meta: dict[str, Any] = {
        "firmware_id": firmware.pk,
        "firmware_version": firmware.version,
    }
    binary = getattr(firmware, "binary", None)
    if not binary or not getattr(binary, "name", None):
        return meta

    meta["filename"] = Path(binary.name).name
    try:
        meta["size_bytes"] = binary.size
    except OSError, ValueError:
        pass
    return meta


def _sha256(binary: Any) -> str | None:
    try:
        hasher = hashlib.sha256()
        with binary.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    except OSError, ValueError:
        return None


def firmware_uploaded(firmware: Any, *, actor: str | None = None) -> None:
    """Audit an upload; only uploads hash the binary, other firmware events skip it."""
    log_audit(
        "firmware.uploaded",
        f"Uploaded firmware {firmware.version}",
        outcome="success",
        actor=actor,
        sha256=_sha256(firmware.binary) if firmware.binary else None,
        **firmware_audit_metadata(firmware),
    )


def firmware_deleted(
    firmware_or_meta: Any, *, soft: bool = False, actor: str | None = None
) -> None:
    meta = (
        dict(firmware_or_meta)
        if isinstance(firmware_or_meta, Mapping)
        else firmware_audit_metadata(firmware_or_meta)
    )
    verb = "Soft-deleted" if soft else "Deleted"
    log_audit(
        "firmware.deleted",
        f"{verb} firmware {meta['firmware_version']}",
        outcome="success",
        actor=actor,
        **meta,
    )


def firmware_restored(firmware: Any, *, actor: str | None = None) -> None:
    log_audit(
        "firmware.restored",
        f"Restored firmware {firmware.version}",
        outcome="success",
        actor=actor,
        **firmware_audit_metadata(firmware),
    )


def firmware_delete_blocked(
    firmware: Any, *, reason: str = "active_update_exists", actor: str | None = None
) -> None:
    log_audit(
        "firmware.delete_blocked",
        f"Blocked deletion of firmware '{firmware.version}': active update exists",
        outcome="denied",
        actor=actor,
        reason=reason,
        **firmware_audit_metadata(firmware),
    )


def command_queued(operation: Any, *, fota_id: int | None = None, actor: str | None = None) -> None:
    rt = operation.resource_type
    path = f"{rt.object_id}/{operation.instance_id}/{rt.resource_id}"
    device_id = operation.endpoint.endpoint
    log_audit(
        "command.queued",
        f"Queued {operation.operation_type} {path} (operation {operation.id}) for {device_id}",
        outcome="success",
        actor=actor,
        device_id=device_id,
        fota_id=fota_id,
        operation_id=operation.id,
        operation_type=operation.operation_type,
        resource_path=path,
    )


def observation_created(observation: Any, *, actor: str | None = None) -> None:
    _observation_changed("observation.created", "Created", observation, actor)


def observation_cancelled(observation: Any, *, actor: str | None = None) -> None:
    _observation_changed("observation.cancelled", "Cancelled", observation, actor)


def _observation_changed(event: str, verb: str, observation: Any, actor: str | None) -> None:
    device_id = observation.endpoint.endpoint
    log_audit(
        event,
        f"{verb} observation of {observation.path} for {device_id}",
        outcome="success",
        actor=actor,
        device_id=device_id,
        resource_path=observation.path.lstrip("/"),
    )


def _api_token_fields(token: Any) -> dict[str, Any]:
    return {
        "token_prefix": token.prefix,
        "token_name": token.name,
        "token_scope": token.scope,
        "site_id": token.site_id,
    }


def api_token_created(token: Any, *, actor: str | None = None) -> None:
    log_audit(
        "access.api_token_created",
        f"Created API token {token.prefix} ({token.scope}) for site {token.site.name}",
        outcome="success",
        actor=actor,
        expires_at=token.expires_at.isoformat() if token.expires_at else None,
        **_api_token_fields(token),
    )


def api_token_revoked(token: Any, *, actor: str | None = None) -> None:
    log_audit(
        "access.api_token_revoked",
        f"Revoked API token {token.prefix} of site {token.site.name}",
        outcome="success",
        actor=actor,
        **_api_token_fields(token),
    )


def api_token_rejected(reason: str, *, token: Any = None, remote_addr: str | None = None) -> None:
    fields = _api_token_fields(token) if token is not None else {}
    log_audit(
        "auth.api_token_rejected",
        f"Rejected API request: {reason}",
        outcome="failure",
        actor=token.actor if token is not None else "token:unknown",
        reason=reason,
        remote_addr=remote_addr,
        **fields,
    )


def membership_event(action: str, membership: Any, *, actor: str | None = None) -> None:
    """Audit a membership change; works on deleted instances (FK values stay set)."""
    log_audit(
        f"access.membership_{action}",
        f"{action.capitalize()} membership for {membership.user.username} "
        f"on site {membership.site.name}",
        outcome="success",
        actor=actor,
        target_user=membership.user.username,
        site_id=membership.site_id,
        site_name=membership.site.name,
        role=membership.role,
    )


def site_created(site: Any, *, actor: str | None = None) -> None:
    log_audit(
        "admin.site_created",
        f"Created site {site.name}",
        outcome="success",
        actor=actor,
        site_id=site.id,
        site_name=site.name,
    )


def site_renamed(site: Any, old_name: str, *, actor: str | None = None) -> None:
    log_audit(
        "admin.site_renamed",
        f"Renamed site {old_name} to {site.name}",
        outcome="success",
        actor=actor,
        site_id=site.id,
        site_name=site.name,
        old_site_name=old_name,
    )


def _on_user_logged_in(sender, request, user, **kwargs) -> None:
    log_audit(
        "auth.login_succeeded",
        f"User {user.username} logged in",
        outcome="success",
        actor=actor_from_user(user),
        remote_addr=client_ip(request),
    )


def _on_user_login_failed(sender, credentials, request, **kwargs) -> None:
    raw_username = (credentials or {}).get("username")
    attempted = str(raw_username).strip() if raw_username else ""
    actor = f"user:{attempted}" if attempted else "user:anonymous"
    log_audit(
        "auth.login_failed",
        f"Failed login attempt for {attempted or 'unknown user'}",
        outcome="failure",
        actor=actor,
        remote_addr=client_ip(request),
    )


def _on_user_logged_out(sender, request, user, **kwargs) -> None:
    log_audit(
        "auth.logout",
        f"User {getattr(user, 'username', 'anonymous')} logged out",
        outcome="success",
        actor=actor_from_user(user),
        remote_addr=client_ip(request),
    )


def connect_auth_audit_signals() -> None:
    user_logged_in.connect(_on_user_logged_in, dispatch_uid="flownexus.audit.login_succeeded")
    user_login_failed.connect(_on_user_login_failed, dispatch_uid="flownexus.audit.login_failed")
    user_logged_out.connect(_on_user_logged_out, dispatch_uid="flownexus.audit.logout")


def transport_downgrade_blocked(device_id: str, *, recorded: str, endpoint_view: str) -> None:
    log_audit(
        "security.transport_downgrade_blocked",
        f"Rejected plaintext {endpoint_view} of {device_id}: the endpoint uses DTLS",
        outcome="failure",
        actor="leshan",
        device_id=device_id,
        transport_security="plaintext",
        recorded_transport_security=recorded,
        endpoint_view=endpoint_view,
    )
