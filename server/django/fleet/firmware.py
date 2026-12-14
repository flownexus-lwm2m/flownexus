#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Firmware update display helpers and the shared Start update dialog.

fleet/partials/start_update_dialog.html renders a StartDialog. The endpoint detail passes
one endpoint; the Firmware pages of step 3.4 pass endpoint choices (busy ones disabled).
The dialog posts endpoint, firmware (version), and next to fleet:update-start.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from sensordata import services
from sensordata.models import FirmwareUpdate
from sensordata.services import Principal
from sensordata.versions import normalize_version
from ui.states import Wait

# Object 5 reports no download progress, so the active update shows steps only.
STEPS = (
    (FirmwareUpdate.Status.URI_SENT, _("Package URI sent")),
    (FirmwareUpdate.Status.DOWNLOADING, _("Downloading")),
    (FirmwareUpdate.Status.DOWNLOADED, _("Downloaded")),
    (FirmwareUpdate.Status.UPDATING, _("Installing")),
    (FirmwareUpdate.Status.SUCCEEDED, _("Done")),
)
# 5/0/3 State and 5/0/5 Update Result of LwM2M Object 5.
STATE_LABELS = {0: _("Idle"), 1: _("Downloading"), 2: _("Downloaded"), 3: _("Updating")}
RESULT_LABELS = {
    0: _("Initial value"),
    1: _("Success"),
    2: _("Not enough flash memory"),
    3: _("Out of RAM"),
    4: _("Connection lost during download"),
    5: _("Integrity check failure"),
    6: _("Unsupported package type"),
    7: _("Invalid URI"),
    8: _("Firmware update failed"),
    9: _("Unsupported protocol"),
}


@dataclass(frozen=True)
class Step:
    label: str
    done: bool
    current: bool


def steps(update: FirmwareUpdate) -> list[Step]:
    """The steps of an active update; PENDING has no current step yet."""
    keys = [key for key, _ in STEPS]
    index = keys.index(update.status) if update.status in keys else -1
    return [Step(label, done=i < index, current=i == index) for i, (_, label) in enumerate(STEPS)]


@dataclass(frozen=True)
class Code:
    """An Object 5 code with its label."""

    code: int
    label: str


def state_code(value: int) -> Code:
    return Code(value, STATE_LABELS.get(value, _("Unknown")))


def result_code(value: int) -> Code:
    return Code(value, RESULT_LABELS.get(value, _("Unknown")))


@dataclass(frozen=True)
class UpdateRow:
    """A row of an update list; retry marks the newest failed update of its endpoint."""

    update: FirmwareUpdate
    result: Code | None
    retry: bool


def update_rows(updates, retry_id: int | None = None) -> list[UpdateRow]:
    return [
        UpdateRow(
            update=update,
            result=(
                None
                if update.status == FirmwareUpdate.Status.CANCELLED
                else result_code(update.result)
            ),
            retry=update.pk == retry_id,
        )
        for update in updates
    ]


@dataclass(frozen=True)
class ImageOption:
    version: str
    installed: bool


@dataclass(frozen=True)
class EndpointChoice:
    name: str
    busy: bool


@dataclass(frozen=True)
class StartDialog:
    action_url: str
    next_url: str
    images: list[ImageOption]
    selected: str
    endpoint: str = ""
    installed: str = ""
    wait: Wait | None = None
    busy: bool = False
    endpoints: list[EndpointChoice] = field(default_factory=list)


def start_dialog(
    principal: Principal,
    *,
    next_url: str,
    endpoint=None,
    busy: bool = False,
    wait: Wait | None = None,
    endpoints: list[EndpointChoice] | None = None,
) -> StartDialog:
    """The Start update dialog for one endpoint, or for a choice of endpoints."""
    installed = endpoint.firmware_version if endpoint is not None else ""
    images = [
        ImageOption(
            image.version,
            bool(installed) and normalize_version(image.version) == normalize_version(installed),
        )
        for image in services.list_firmware(principal)
    ]
    selectable = [image.version for image in images if not image.installed]
    return StartDialog(
        action_url=reverse("fleet:update-start"),
        next_url=next_url,
        images=images,
        selected=selectable[0] if selectable else "",
        endpoint=endpoint.endpoint if endpoint is not None else "",
        installed=installed,
        wait=wait,
        busy=busy,
        endpoints=endpoints or [],
    )
