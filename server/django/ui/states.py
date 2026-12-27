#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""One table of displayed states: label, icon, tone, and help text are defined together.

Kinds: ``reachability`` (fleet state of an endpoint), ``fota`` (active firmware
update of an endpoint), ``operation`` (EndpointOperation.status), ``update``
(FirmwareUpdate.status), ``observation`` (Observation.status), and ``token`` (API token).
Labels and help texts may contain named placeholders (``%(target)s``, ``%(reason)s``); a
``wait`` context selects the variant of a request that waits for the endpoint's next wake-up
or registration.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from django.utils.translation import gettext_lazy as _


class Tone(StrEnum):
    OK = "ok"
    SLEEPING = "sleeping"
    ERROR = "error"
    PROGRESS = "progress"
    UNKNOWN = "unknown"
    WARNING = "warning"


class Wait(StrEnum):
    WAKEUP = "wakeup"
    REGISTRATION = "registration"


@dataclass(frozen=True)
class State:
    label: str
    icon: str
    tone: Tone
    help: str


STATES: dict[str, dict[str, tuple]] = {
    "reachability": {
        "online": (_("Online"), "circle-check", Tone.OK, _("Registered and reachable now")),
        "sleeping": (
            _("Sleeping"),
            "zzz",
            Tone.SLEEPING,
            _("Queue mode: requests wait until the next wake-up"),
        ),
        "offline": (
            _("Offline"),
            "plug-connected-x",
            Tone.ERROR,
            _("Deregistered, or the registration lifetime expired"),
        ),
        "never": (
            _("Never registered"),
            "circle-dashed",
            Tone.UNKNOWN,
            _("Known to flownexus, but never registered"),
        ),
    },
    "fota": {
        "updating": (
            _("Updating → %(target)s"),
            "refresh",
            Tone.PROGRESS,
            _("Updating to %(target)s"),
        ),
        "queued": (
            _("Waits for wake-up → %(target)s"),
            "zzz",
            Tone.SLEEPING,
            _("Update to %(target)s starts at the next wake-up"),
        ),
        "failed": (
            _("Update failed"),
            "alert-triangle",
            Tone.ERROR,
            _("Update to %(target)s failed: %(reason)s"),
        ),
    },
    "operation": {
        "QUEUED": (_("Queued"), "hourglass", Tone.UNKNOWN, _("Waiting to be sent")),
        "QUEUED:wakeup": (
            _("Waits for wake-up"),
            "zzz",
            Tone.SLEEPING,
            _("Sent at the next wake-up of the endpoint (queue mode)"),
        ),
        "QUEUED:registration": (
            _("Waits until online"),
            "hourglass",
            Tone.UNKNOWN,
            _("Sent when the endpoint registers"),
        ),
        "SENDING": (
            _("Sending"),
            "send",
            Tone.PROGRESS,
            _("Sent to the endpoint, waiting for its response"),
        ),
        "CONFIRMED": (
            _("Confirmed"),
            "circle-check",
            Tone.OK,
            _("The endpoint confirmed the operation"),
        ),
        "FAILED": (
            _("Failed"),
            "alert-triangle",
            Tone.ERROR,
            _("The endpoint rejected the operation, or it was not delivered after 3 attempts"),
        ),
        "AMBIGUOUS": (
            _("Unconfirmed"),
            "help-circle",
            Tone.UNKNOWN,
            _(
                "Sent, but the endpoint did not respond before the timeout. It may have "
                "applied the operation; check the reported value."
            ),
        ),
        "CANCELLED": (_("Cancelled"), "ban", Tone.UNKNOWN, _("Cancelled before it was sent")),
    },
    "update": {
        "PENDING": (
            _("Pending"),
            "hourglass",
            Tone.UNKNOWN,
            _("The package URI is about to be sent"),
        ),
        "PENDING:wakeup": (
            _("Waits for wake-up"),
            "zzz",
            Tone.SLEEPING,
            _("Starts at the next wake-up"),
        ),
        "URI_SENT": (
            _("URI sent"),
            "send",
            Tone.PROGRESS,
            _("The endpoint received the package URI (5/0/1)"),
        ),
        "DOWNLOADING": (
            _("Downloading"),
            "refresh",
            Tone.PROGRESS,
            _("The endpoint downloads the image"),
        ),
        "DOWNLOADED": (
            _("Downloaded"),
            "refresh",
            Tone.PROGRESS,
            _("Downloaded; installation starts with Execute 5/0/2"),
        ),
        "UPDATING": (
            _("Installing"),
            "refresh",
            Tone.PROGRESS,
            _("The endpoint installs the image and reboots"),
        ),
        "VERIFYING": (
            _("Verifying"),
            "refresh",
            Tone.PROGRESS,
            _("New version booted; waiting for confirmation (5/0/5=1)"),
        ),
        "SUCCEEDED": (
            _("Succeeded"),
            "circle-check",
            Tone.OK,
            _("The endpoint confirmed the new version"),
        ),
        "FAILED": (_("Failed"), "alert-triangle", Tone.ERROR, _("Failed: %(reason)s")),
        "CANCELLED": (_("Cancelled"), "ban", Tone.UNKNOWN, _("Cancelled by a user")),
    },
    "observation": {
        "PENDING": (
            _("Pending"),
            "hourglass",
            Tone.UNKNOWN,
            _("The endpoint has not accepted the observation yet"),
        ),
        "PENDING:wakeup": (
            _("Waits for wake-up"),
            "zzz",
            Tone.SLEEPING,
            _("Starts at the next wake-up"),
        ),
        "PENDING:registration": (
            _("Waits until online"),
            "hourglass",
            Tone.UNKNOWN,
            _("Starts when the endpoint registers"),
        ),
        "ACTIVE": (
            _("Active"),
            "circle-check",
            Tone.OK,
            _("The endpoint reports changes of this path"),
        ),
        "FAILED": (_("Failed"), "alert-triangle", Tone.ERROR, _("Failed: %(reason)s")),
    },
    "token": {
        "active": (_("Active"), "circle-check", Tone.OK, _("The API accepts this token")),
        "expiring": (
            _("Expires in %(left)s"),
            "alert-triangle",
            Tone.WARNING,
            _(
                "Expires on %(on)s. Create a new token and switch the integration to it "
                "before then."
            ),
        ),
        "expired": (
            _("Expired"),
            "hourglass",
            Tone.UNKNOWN,
            _("Expired on %(on)s; the API rejects it"),
        ),
        "revoked": (_("Revoked"), "ban", Tone.UNKNOWN, _("Revoked on %(on)s; the API rejects it")),
    },
}


def wait_for(fleet_state: str | None) -> Wait | None:
    """Return what a queued request of an endpoint in this fleet state waits for."""
    if fleet_state == "sleeping":
        return Wait.WAKEUP
    if fleet_state in ("offline", "never"):
        return Wait.REGISTRATION
    return None


def resolve(kind: str, key: str, *, wait: str | None = None, **context) -> State:
    """Return the displayed state; unknown keys raise KeyError."""
    table = STATES[kind]
    label, icon, tone, help_text = table.get(f"{key}:{wait}") or table[key]
    context["reason"] = context.get("reason") or _("no reason reported")
    context["target"] = context.get("target") or "—"
    return State(str(label) % context, icon, tone, str(help_text) % context)
