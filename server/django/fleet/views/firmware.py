#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Firmware pages: Images, Updates, and Rollouts (placeholder), and the image actions.

Images are global: every fleet user sees all of them, and only superusers upload, delete,
and restore them, also in "All sites". "Installed on" and the update counts follow the
current site scope. Start and cancel post to fleet.views.updates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext
from django.views.decorators.http import require_POST

from sensordata import services
from sensordata.models import Firmware, FirmwareUpdate
from sensordata.services import Principal
from ui.listing import query_url
from ui.views import ALL_SITES_KEY

from ..access import capabilities, fleet_access_required, scoped_endpoints
from ..firmware import (
    DEFAULT_IMAGE_SORT,
    IMAGE_SORTS,
    SortHeader,
    endpoint_choices,
    image_rows,
    start_dialog,
    update_list,
)
from ..forms import FirmwareUploadForm
from ..live import live_url
from .updates import fleet_next

FAILED_WINDOW = timedelta(days=7)
ROLLOUT_ITEMS = (
    gettext_lazy("Target: one image for a hardware variant, group, or tag"),
    gettext_lazy("Waves: a canary first, then growing percentages"),
    gettext_lazy("Halt rule: stop when failures or the crash rate rise"),
)


@dataclass(frozen=True)
class Tab:
    key: str
    label: str
    url_name: str
    topics: tuple[str, ...] = ()
    soon: bool = False


TABS = (
    Tab("images", gettext_lazy("Images"), "fleet:firmware", ("firmware", "endpoints")),
    Tab("updates", gettext_lazy("Updates"), "fleet:firmware-updates", ("firmware", "endpoints")),
    Tab("rollouts", gettext_lazy("Rollouts"), "fleet:firmware-rollouts", ("firmware",), soon=True),
)
TAB_BY_KEY = {tab.key: tab for tab in TABS}


def _scope_name(request) -> str:
    if request.current_site_key == ALL_SITES_KEY:
        return _("all sites")
    site = getattr(request, "site", None)
    return site.name if site is not None else _("no site")


def _page(request, tab: str, context: dict, status: int = 200):
    """Render a Firmware tab with the tab bar and the Start update dialog of writers."""
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request)
    active = (
        services.fleet_updates(principal, endpoints=scope)
        .filter(status__in=FirmwareUpdate.ACTIVE_STATUSES)
        .count()
    )
    can_write = capabilities(request).can_write
    context = {
        "tabs": [
            {
                "tab": item,
                "url": reverse(item.url_name),
                "active": item.key == tab,
                "count": active if item.key == "updates" else 0,
            }
            for item in TABS
        ],
        "tab": tab,
        "scope_name": _scope_name(request),
        "start": (
            start_dialog(
                principal,
                next_url=reverse("fleet:firmware-updates"),
                endpoints=endpoint_choices(principal, scope),
            )
            if can_write
            else None
        ),
        "cancel_url": reverse("fleet:update-cancel"),
        "live_url": live_url(request, *TAB_BY_KEY[tab].topics),
        "refresh_url": request.get_full_path(),
        **context,
    }
    return render(request, f"fleet/firmware_tabs/{tab}.html", context, status=status)


def _images_query(request, **changes) -> str:
    """query_url on the Images tab, also when an upload re-renders it at the upload URL."""
    return query_url(request, **changes).replace(request.path, reverse("fleet:firmware"), 1)


def _image_sort_headers(request, sort: str) -> dict[str, SortHeader]:
    """Sort links of Version and Uploaded: a first click sorts newest first."""
    headers = {}
    for key in ("version", "uploaded"):
        direction = {f"-{key}": "descending", key: "ascending"}.get(sort, "")
        target = key if direction == "descending" else f"-{key}"
        headers[key] = SortHeader(
            href=_images_query(request, sort=None if target == DEFAULT_IMAGE_SORT else target),
            direction=direction,
            icon={"ascending": "chevron-up", "descending": "chevron-down"}.get(
                direction, "selector"
            ),
        )
    return headers


def _images(request, upload: FirmwareUploadForm | None = None, status: int = 200):
    principal = Principal.for_user(request.user)
    q = (request.GET.get("q") or "").strip()
    deleted = request.GET.get("deleted") == "1"
    sort = request.GET.get("sort") or DEFAULT_IMAGE_SORT
    if sort not in IMAGE_SORTS:
        sort = DEFAULT_IMAGE_SORT
    rows = image_rows(principal, scoped_endpoints(request), deleted=deleted, q=q, sort=sort)
    counts = services.list_images(principal, deleted=True)
    usable = sum(not image.is_deleted for image in counts)
    return _page(
        request,
        "images",
        {
            "rows": rows,
            "q": q,
            "deleted": deleted,
            "sort": sort,
            "headers": _image_sort_headers(request, sort),
            "total": len(counts) if deleted else usable,
            "usable": usable,
            "deleted_count": len(counts) - usable,
            "has_images": bool(counts),
            "filtered": bool(q),
            "reset_url": _images_query(request, q=None),
            "show_deleted_url": _images_query(request, deleted="1"),
            "upload": upload or FirmwareUploadForm(),
            "upload_open": upload is not None,
            "manage": capabilities(request).can_manage_firmware,
            "all_sites": request.current_site_key == ALL_SITES_KEY,
            "can_switch_all": len(getattr(request, "available_sites", [])) > 1,
            "next": _images_query(request),
            "refresh_url": _images_query(request),
        },
        status=status,
    )


@fleet_access_required
def firmware(request):
    return _images(request)


@fleet_access_required
def firmware_download(request, pk: int):
    """Serve an image to fleet users; devices download from the firmware host instead."""
    image = get_object_or_404(Firmware, pk=pk)
    if not image.binary:
        raise Http404
    try:
        handle = image.binary.open("rb")
    except OSError as err:
        raise Http404 from err
    response = FileResponse(
        handle,
        as_attachment=True,
        filename=Path(image.binary.name).name,
        content_type="application/octet-stream",
    )
    response["Cache-Control"] = "private, no-store"
    return response


@fleet_access_required
def firmware_updates(request):
    principal = Principal.for_user(request.user)
    scope = scoped_endpoints(request)
    updates = update_list(
        request, principal, endpoints=scope, can_write=capabilities(request).can_write
    )
    failed = (
        services.fleet_updates(principal, endpoints=scope)
        .filter(
            status=FirmwareUpdate.Status.FAILED,
            timestamp_created__gte=timezone.now() - FAILED_WINDOW,
        )
        .aggregate(updates=Count("pk"), endpoints=Count("endpoint", distinct=True))
    )
    return _page(
        request,
        "updates",
        {
            "updates": updates,
            "failed": failed if failed["updates"] and updates.query.status != "failed" else None,
            "failed_url": query_url(
                request,
                status="failed",
                period="7d",
                q=None,
                fw=None,
                **{"from": None, "to": None, "tz": None},
            ),
            "has_endpoints": scope.exists(),
            "all_sites": request.current_site_key == ALL_SITES_KEY,
        },
    )


@fleet_access_required
def firmware_rollouts(request):
    return _page(request, "rollouts", {"rollout_items": ROLLOUT_ITEMS})


def _manager(request) -> Principal:
    if not capabilities(request).can_manage_firmware:
        raise PermissionDenied
    return Principal.for_user(request.user)


def _images_url(request) -> str:
    return fleet_next(request, reverse("fleet:firmware"))


@require_POST
@fleet_access_required
def firmware_upload(request):
    principal = _manager(request)
    form = FirmwareUploadForm(request.POST, request.FILES)
    if form.is_valid():
        try:
            image = services.upload_firmware(
                principal, form.cleaned_data["version"], form.cleaned_data["file"]
            )
        except services.InvalidRequest as exc:
            for key, text in exc.errors.items():
                form.add_error(key if key in form.fields else None, text)
        else:
            messages.success(request, _("Image %(version)s uploaded.") % {"version": image.version})
            return redirect(reverse("fleet:firmware"))
    return _images(request, upload=form, status=400)


@require_POST
@fleet_access_required
def firmware_delete(request):
    principal = _manager(request)
    version = request.POST.get("version", "")
    try:
        services.delete_firmware(principal, version)
    except services.NotFound:
        messages.error(request, _("The image %(version)s does not exist.") % {"version": version})
    except services.ImageInUse as exc:
        active = exc.active
        messages.error(
            request,
            ngettext(
                "Image %(version)s is not deleted: %(count)s active update uses it.",
                "Image %(version)s is not deleted: %(count)s active updates use it.",
                active,
            )
            % {"version": version, "count": active},
        )
    else:
        messages.success(
            request,
            _('Image %(version)s deleted. Turn on "Show deleted" to restore it.')
            % {"version": version},
        )
    return redirect(_images_url(request))


@require_POST
@fleet_access_required
def firmware_restore(request):
    principal = _manager(request)
    version = request.POST.get("version", "")
    try:
        services.restore_firmware(principal, version)
    except services.NotFound:
        messages.error(request, _("The image %(version)s does not exist.") % {"version": version})
    else:
        messages.success(request, _("Image %(version)s restored.") % {"version": version})
    return redirect(_images_url(request))
