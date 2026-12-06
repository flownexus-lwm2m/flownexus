#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta
from io import BytesIO
from typing import Any

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Max, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce, Length
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.http import url_has_allowed_host_and_scheme
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Font

from core import audit
from core.logging import log_audit
from core.middleware import UNASSIGNED_SITE_KEY
from core.permissions import get_site_filtered_endpoints, has_site_permission
from sensordata.models import (
    Endpoint,
    Event,
    EventResource,
    Firmware,
    Resource,
    ResourceType,
    SiteMembership,
)

from .forms import (
    BulkDeviceAssignmentForm,
    DeviceAssignmentForm,
    DeviceTransferForm,
    FirmwareUpdateForm,
    FirmwareUploadForm,
    GlobalAdminUserCreationForm,
    ProfilePasswordChangeForm,
    SiteCreateForm,
    SiteMembershipCreateForm,
    SiteMembershipUpdateForm,
)

User = get_user_model()


DEVICE_DETAIL_RESOURCES: dict[tuple[int, int], str] = {
    (3, 0): "manufacturer",
    (3, 1): "model_number",
    (3, 2): "serial_number",
    (3, 3): "firmware_version",
    (3, 7): "power_source_v",
    (3, 9): "battery_level",
}


def _get_site_filtered_endpoints(request):
    """Get endpoints filtered by the user's current site context."""
    return get_site_filtered_endpoints(request)


def _check_site_permission(request, permission_name):
    """Check if user has specific permission for the current site."""
    return has_site_permission(request.user, request, permission_name)


def _resource_display_value(resource: Resource) -> Any:
    value_field = resource.resource_type.get_value_field()
    if not value_field:
        return None

    value = getattr(resource, value_field)
    if value in (None, ""):
        return None

    return value


def _enrich_endpoints_with_details(endpoints: list[Any]) -> list[Any]:
    endpoint_ids = [endpoint.pk for endpoint in endpoints]
    if not endpoint_ids:
        return endpoints

    resources = (
        Resource.objects.filter(
            endpoint_id__in=endpoint_ids,
            resource_type__object_id__in={object_id for object_id, _ in DEVICE_DETAIL_RESOURCES},
            resource_type__resource_id__in={
                resource_id for _, resource_id in DEVICE_DETAIL_RESOURCES
            },
        )
        .select_related("resource_type")
        .order_by("endpoint_id", "resource_type__object_id", "resource_type__resource_id", "-id")
    )

    latest_values: dict[tuple[str, int, int], Any] = {}
    for resource in resources:
        key = (
            resource.endpoint_id,
            resource.resource_type.object_id,
            resource.resource_type.resource_id,
        )
        if key not in latest_values:
            latest_values[key] = _resource_display_value(resource)

    for endpoint in endpoints:
        for resource_key, attribute_name in DEVICE_DETAIL_RESOURCES.items():
            setattr(endpoint, attribute_name, latest_values.get((endpoint.pk, *resource_key)))

    return endpoints


def _build_permissions_context(
    *,
    user_creation_form: GlobalAdminUserCreationForm | None = None,
    site_creation_form: SiteCreateForm | None = None,
    membership_create_form: SiteMembershipCreateForm | None = None,
    device_assignment_form: DeviceAssignmentForm | None = None,
    bulk_assignment_form: BulkDeviceAssignmentForm | None = None,
    membership_update_forms: dict[int, SiteMembershipUpdateForm] | None = None,
    device_transfer_forms: dict[str, DeviceTransferForm] | None = None,
) -> dict[str, Any]:
    memberships = list(
        SiteMembership.objects.select_related("user", "site").order_by(
            "user__username", "site__name"
        )
    )
    membership_update_forms = membership_update_forms or {}
    for membership in memberships:
        membership.update_form = membership_update_forms.get(
            membership.pk,
            SiteMembershipUpdateForm(instance=membership, prefix=f"membership-{membership.pk}"),
        )

    assigned_endpoints = list(
        Endpoint.objects.select_related("site")
        .filter(site__isnull=False)
        .order_by("site__name", "endpoint")
    )
    device_transfer_forms = device_transfer_forms or {}
    for endpoint in assigned_endpoints:
        endpoint.transfer_form = device_transfer_forms.get(
            endpoint.pk,
            DeviceTransferForm(
                prefix=f"transfer-{endpoint.pk}", initial={"site": endpoint.site_id}
            ),
        )

    unassigned_endpoints = list(Endpoint.objects.filter(site__isnull=True).order_by("endpoint"))
    users = list(User.objects.order_by("username").prefetch_related("site_memberships__site"))

    return {
        "user_creation_form": user_creation_form
        or GlobalAdminUserCreationForm(prefix="create-user"),
        "site_creation_form": site_creation_form or SiteCreateForm(prefix="create-site"),
        "membership_create_form": membership_create_form
        or SiteMembershipCreateForm(prefix="create-membership"),
        "device_assignment_form": device_assignment_form
        or DeviceAssignmentForm(prefix="assign-device"),
        "bulk_assignment_form": bulk_assignment_form
        or BulkDeviceAssignmentForm(prefix="bulk-assign"),
        "managed_users": users,
        "memberships": memberships,
        "assigned_endpoints": assigned_endpoints,
        "unassigned_endpoints": unassigned_endpoints,
    }


@login_required
def switch_site(request, site_id):
    """Switch the current site context for the user."""
    if not request.user.is_authenticated:
        return redirect("login")

    # Handle "all" devices option (available if user has access to >1 site)
    if site_id == "all":
        available_sites = getattr(request, "available_sites", [])
        if len(available_sites) > 1:
            request.session["current_site_id"] = "all"
    # Verify user has access to this site
    elif request.user.is_superuser and site_id == UNASSIGNED_SITE_KEY:
        request.session["current_site_id"] = UNASSIGNED_SITE_KEY
    elif request.user.is_superuser:
        # Global admin can switch to any site
        try:
            from sensordata.models import Site

            site = Site.objects.get(id=site_id, is_active=True)
            request.session["current_site_id"] = site.id
        except Site.DoesNotExist, ValueError:
            pass
    else:
        # Check if user has membership to this site
        from sensordata.models import SiteMembership

        try:
            membership = SiteMembership.objects.get(
                user=request.user, site_id=site_id, site__is_active=True
            )
            request.session["current_site_id"] = membership.site.id
        except SiteMembership.DoesNotExist, ValueError:
            pass

    referer = request.META.get("HTTP_REFERER", "")
    if not url_has_allowed_host_and_scheme(
        referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        referer = "/"
    return redirect(referer)


@login_required
def dashboard(request):
    # Check permission
    if not _check_site_permission(request, "can_view_overview"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    # Device Statistics - filtered by site
    endpoints_qs = get_site_filtered_endpoints(request, "can_view_overview")
    total_devices = endpoints_qs.count()
    registered_devices = endpoints_qs.filter(registered=True).count()
    offline_devices = total_devices - registered_devices

    # Graph Data: Added values over time
    view_mode = request.GET.get("view")
    if view_mode not in ("hourly", "daily", "five_min"):
        view_mode = "hourly"
    now = timezone.now()

    if view_mode == "daily":
        end_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
        num_steps = 10
        start_date = end_date - timedelta(days=num_steps - 1)
        date_format = "%Y-%m-%d"
        delta = timedelta(days=1)
    elif view_mode == "five_min":
        end_date = now.replace(second=0, microsecond=0)
        end_date = end_date.replace(minute=(end_date.minute // 5) * 5)
        num_steps = 48  # 4 hours / 5 minutes = 48
        start_date = end_date - timedelta(minutes=5 * (num_steps - 1))
        date_format = "%H:%M"
        delta = timedelta(minutes=5)
    else:  # default to hourly (last 48h)
        end_date = now.replace(minute=0, second=0, microsecond=0)
        num_steps = 48
        start_date = end_date - timedelta(hours=num_steps - 1)
        date_format = "%Y-%m-%d %H:00"
        delta = timedelta(hours=1)

    labels = []
    data = []

    # Fill all steps from start_date to end_date
    current_step = start_date
    site_endpoints = get_site_filtered_endpoints(request, "can_view_overview")
    for _ in range(num_steps):
        next_step = current_step + delta
        # Optimized: Iterative range count is significantly faster than Trunc/GroupBy on SQLite
        val = Resource.objects.filter(
            timestamp_created__gte=current_step,
            timestamp_created__lt=next_step,
            endpoint__in=site_endpoints,
        ).count()

        labels.append(current_step.strftime(date_format))
        data.append(val)
        current_step += delta

    # Firmware Distribution (latest version for devices in current site)
    # Get the latest firmware version (Object 3, Resource 3) for each device
    site_endpoints = get_site_filtered_endpoints(request, "can_view_overview")
    latest_firmware_ids = (
        Resource.objects.filter(
            resource_type__object_id=3,
            resource_type__resource_id=3,
            endpoint__in=site_endpoints,
        )
        .values("endpoint")
        .annotate(max_id=Max("id"))
        .values_list("max_id", flat=True)
    )

    firmware_distribution = (
        Resource.objects.filter(id__in=latest_firmware_ids)
        .values("str_value")
        .annotate(count=Count("str_value"))
        .order_by("-count")
    )

    fw_labels = [item["str_value"] for item in firmware_distribution]
    fw_data = [item["count"] for item in firmware_distribution]

    if request.GET.get("format") == "json":
        return JsonResponse(
            {"labels": labels, "data": data, "fw_labels": fw_labels, "fw_data": fw_data}
        )

    context = {
        "total_devices": total_devices,
        "registered_devices": registered_devices,
        "offline_devices": offline_devices,
        "chart_labels": labels,
        "chart_data": data,
        "fw_labels": fw_labels,
        "fw_data": fw_data,
        "view_mode": view_mode,
    }

    if request.headers.get("HX-Request"):
        return render(request, "frontend/dashboard_stats.html", context)

    return render(request, "frontend/dashboard.html", context)


@login_required
def devices(request):
    if not _check_site_permission(request, "can_view_overview"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    selected_endpoint_id = request.GET.get("selected")

    endpoints = list(
        get_site_filtered_endpoints(request, "can_view_overview")
        .select_related("site")
        .annotate(last_seen=Max("resource__timestamp_created"), telemetry_count=Count("resource"))
        .order_by("endpoint")
    )

    endpoints = _enrich_endpoints_with_details(endpoints)
    selected_endpoint = next(
        (endpoint for endpoint in endpoints if endpoint.endpoint == selected_endpoint_id),
        endpoints[0] if endpoints else None,
    )

    return render(
        request,
        "frontend/devices.html",
        {
            "endpoints": endpoints,
            "selected_endpoint": selected_endpoint,
            "selected_endpoint_id": selected_endpoint.endpoint if selected_endpoint else None,
        },
    )


@login_required
def firmware_list(request):
    # Check permission
    if not _check_site_permission(request, "can_view_firmware"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    from django.core.exceptions import ValidationError as DjangoValidationError

    from sensordata.fota import cancel_firmware_update, start_firmware_update
    from sensordata.models import FirmwareUpdate

    can_manage_firmware = _check_site_permission(request, "can_manage_firmware")
    can_perform_operations = _check_site_permission(request, "can_perform_operations")

    upload_form = FirmwareUploadForm()
    update_form = FirmwareUpdateForm()

    if request.method == "POST":
        if "upload_fw" in request.POST:
            if not can_manage_firmware:
                return HttpResponseForbidden("You don't have permission to manage firmware.")
            upload_form = FirmwareUploadForm(request.POST, request.FILES)
            if upload_form.is_valid():
                firmware = upload_form.save()
                audit.firmware_uploaded(firmware)
                return redirect("frontend:firmware_list")
        elif "start_update" in request.POST:
            if not can_perform_operations:
                return HttpResponseForbidden("You don't have permission to perform operations.")
            update_form = FirmwareUpdateForm(request.POST)
            # Ensure the endpoint belongs to the user's site
            site_endpoints = get_site_filtered_endpoints(request, "can_perform_operations")
            update_form.fields["endpoint"].queryset = site_endpoints

            if update_form.is_valid():
                try:
                    start_firmware_update(
                        update_form.cleaned_data["endpoint"],
                        update_form.cleaned_data["firmware"],
                    )
                    return redirect("frontend:firmware_list")
                except DjangoValidationError as exc:
                    update_form.add_error(None, exc)
        elif "cancel_update" in request.POST:
            if not can_perform_operations:
                return HttpResponseForbidden("You don't have permission to perform operations.")
            update_id = request.POST.get("update_id")
            if update_id:
                try:
                    update_pk = int(update_id)
                except ValueError, TypeError:
                    update_pk = None
                if update_pk is not None:
                    site_endpoints = get_site_filtered_endpoints(request, "can_perform_operations")
                    fw_update = FirmwareUpdate.objects.filter(
                        pk=update_pk, endpoint__in=site_endpoints
                    ).first()
                    if fw_update is not None:
                        cancel_firmware_update(
                            fw_update, reason=f"Cancelled by {request.user.username}"
                        )
            return redirect("frontend:firmware_list")
        elif "delete_fw" in request.POST:
            if not can_manage_firmware:
                return HttpResponseForbidden("You don't have permission to manage firmware.")
            firmware_id = request.POST.get("firmware_id")
            if firmware_id:
                try:
                    firmware = Firmware.objects.get(pk=int(firmware_id))
                    has_active = FirmwareUpdate.objects.filter(
                        firmware=firmware, status__in=FirmwareUpdate.ACTIVE_STATUSES
                    ).exists()
                    if has_active:
                        audit.firmware_delete_blocked(firmware)
                        messages.warning(
                            request,
                            f"Cannot delete firmware '{firmware.version}' "
                            "while an update is active.",
                        )
                    else:
                        # Soft delete: just mark as deleted
                        firmware.is_deleted = True
                        firmware.save()
                        audit.firmware_deleted(firmware, soft=True)
                except Firmware.DoesNotExist, ValueError, TypeError:
                    pass
            return redirect("frontend:firmware_list")
        else:
            # Handle cases where hidden fields are missing (e.g. legacy tests)
            # Try to guess which form it is
            if "version" in request.POST:
                if not can_manage_firmware:
                    return HttpResponseForbidden("You don't have permission to manage firmware.")
                upload_form = FirmwareUploadForm(request.POST, request.FILES)
                if upload_form.is_valid():
                    firmware = upload_form.save()
                    audit.firmware_uploaded(firmware)
                    return redirect("frontend:firmware_list")
            elif "endpoint" in request.POST:
                if not can_perform_operations:
                    return HttpResponseForbidden("You don't have permission to perform operations.")
                update_form = FirmwareUpdateForm(request.POST)
                # Ensure the endpoint belongs to the user's site
                site_endpoints = get_site_filtered_endpoints(request, "can_perform_operations")
                update_form.fields["endpoint"].queryset = site_endpoints

                if update_form.is_valid():
                    try:
                        start_firmware_update(
                            update_form.cleaned_data["endpoint"],
                            update_form.cleaned_data["firmware"],
                        )
                        return redirect("frontend:firmware_list")
                    except DjangoValidationError as exc:
                        update_form.add_error(None, exc)

    # Filter out soft-deleted firmwares for the frontend list
    firmwares = Firmware.objects.filter(is_deleted=False).order_by("-created_at")
    # Check file existence for each firmware
    for fw in firmwares:
        fw.file_exists = fw.binary.storage.exists(fw.binary.name) if fw.binary else False

    # Filter update form to only show non-deleted firmwares with existing files
    existing_firmware_ids = [fw.id for fw in firmwares if fw.file_exists]
    update_form.fields["firmware"].queryset = Firmware.objects.filter(id__in=existing_firmware_ids)

    # Filter endpoints by current site
    site_endpoints = get_site_filtered_endpoints(request, "can_perform_operations")
    update_form.fields["endpoint"].queryset = site_endpoints

    # Filter updates by site (via endpoint)
    updates = (
        FirmwareUpdate.objects.filter(
            endpoint__in=get_site_filtered_endpoints(request, "can_view_firmware")
        )
        .select_related("endpoint", "firmware")
        .order_by("-timestamp_created")
    )

    return render(
        request,
        "frontend/firmware.html",
        {
            "upload_form": upload_form,
            "update_form": update_form,
            "firmwares": firmwares,
            "updates": updates,
            "can_manage_firmware": can_manage_firmware,
            "can_perform_operations": can_perform_operations,
        },
    )


@login_required
def permissions(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("You don't have permission to view this page.")

    context_overrides: dict[str, Any] = {}

    if request.method == "POST":
        if "create_user" in request.POST:
            user_creation_form = GlobalAdminUserCreationForm(request.POST, prefix="create-user")
            if user_creation_form.is_valid():
                created_user = user_creation_form.save()
                log_audit(
                    "admin.user_created",
                    f"Created user {created_user.username}",
                    outcome="success",
                    target_user=created_user.username,
                    is_superuser=created_user.is_superuser,
                )
                return redirect("frontend:permissions")
            context_overrides["user_creation_form"] = user_creation_form

        elif "create_site" in request.POST:
            site_creation_form = SiteCreateForm(request.POST, prefix="create-site")
            if site_creation_form.is_valid():
                created_site = site_creation_form.save()
                audit.site_created(created_site)
                return redirect("frontend:permissions")
            context_overrides["site_creation_form"] = site_creation_form

        elif "create_membership" in request.POST:
            membership_create_form = SiteMembershipCreateForm(
                request.POST, prefix="create-membership"
            )
            if membership_create_form.is_valid():
                audit.membership_event("created", membership_create_form.save())
                return redirect("frontend:permissions")
            context_overrides["membership_create_form"] = membership_create_form

        elif "update_membership" in request.POST:
            membership = get_object_or_404(SiteMembership, pk=request.POST.get("membership_id"))
            membership_form = SiteMembershipUpdateForm(
                request.POST,
                instance=membership,
                prefix=f"membership-{membership.pk}",
            )
            if membership_form.is_valid():
                audit.membership_event("updated", membership_form.save())
                return redirect("frontend:permissions")
            context_overrides["membership_update_forms"] = {membership.pk: membership_form}

        elif "revoke_membership" in request.POST:
            membership = get_object_or_404(
                SiteMembership.objects.select_related("user", "site"),
                pk=request.POST.get("membership_id"),
            )
            membership.delete()
            audit.membership_event("revoked", membership)
            return redirect("frontend:permissions")

        elif "assign_device" in request.POST:
            device_assignment_form = DeviceAssignmentForm(request.POST, prefix="assign-device")
            if device_assignment_form.is_valid():
                endpoint = device_assignment_form.cleaned_data["endpoint"]
                previous_site = endpoint.site.name if endpoint.site else None
                target_site = device_assignment_form.cleaned_data["site"]
                endpoint.site = target_site
                endpoint.save(update_fields=["site"])
                log_audit(
                    "device.site_assigned",
                    f"Assigned device {endpoint.endpoint} to site {target_site.name}",
                    outcome="success",
                    device_id=endpoint.endpoint,
                    from_site=previous_site,
                    to_site=target_site.name,
                )
                return redirect("frontend:permissions")
            context_overrides["device_assignment_form"] = device_assignment_form

        elif "transfer_device" in request.POST:
            endpoint = get_object_or_404(
                Endpoint.objects.select_related("site"),
                pk=request.POST.get("endpoint_id"),
            )
            transfer_form = DeviceTransferForm(request.POST, prefix=f"transfer-{endpoint.pk}")
            if transfer_form.is_valid():
                previous_site = endpoint.site.name if endpoint.site else None
                target_site = transfer_form.cleaned_data["site"]
                endpoint.site = target_site
                endpoint.save(update_fields=["site"])
                log_audit(
                    "device.site_transferred",
                    f"Transferred device {endpoint.endpoint} from {previous_site} "
                    f"to {target_site.name}",
                    outcome="success",
                    device_id=endpoint.endpoint,
                    from_site=previous_site,
                    to_site=target_site.name,
                )
                return redirect("frontend:permissions")
            context_overrides["device_transfer_forms"] = {endpoint.pk: transfer_form}

        elif "bulk_assign" in request.POST:
            bulk_assignment_form = BulkDeviceAssignmentForm(request.POST, prefix="bulk-assign")
            if bulk_assignment_form.is_valid():
                site = bulk_assignment_form.cleaned_data["site"]
                endpoint_ids = [
                    endpoint.pk for endpoint in bulk_assignment_form.cleaned_data["endpoints"]
                ]
                assigned_ids = list(
                    Endpoint.objects.filter(pk__in=endpoint_ids, site__isnull=True).values_list(
                        "endpoint", flat=True
                    )
                )
                Endpoint.objects.filter(pk__in=assigned_ids, site__isnull=True).update(site=site)
                for endpoint_id in assigned_ids:
                    log_audit(
                        "device.site_assigned",
                        f"Assigned device {endpoint_id} to site {site.name}",
                        outcome="success",
                        device_id=endpoint_id,
                        from_site=None,
                        to_site=site.name,
                    )
                return redirect("frontend:permissions")
            context_overrides["bulk_assignment_form"] = bulk_assignment_form

        else:
            return HttpResponseForbidden("Unknown permissions action.")

    return render(
        request, "frontend/permissions.html", _build_permissions_context(**context_overrides)
    )


EVENT_SORT_WHITELIST = {"time", "endpoint", "event_type"}


@login_required
def data_analysis(request):
    # Check permission
    if not _check_site_permission(request, "can_view_data_analysis"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    # Filter endpoints by current site
    endpoints = get_site_filtered_endpoints(request, "can_view_data_analysis")
    resource_types = ResourceType.objects.all().order_by("name")

    # Filters — treat "all" sentinel (from UI placeholder) as no filter
    endpoint_id = request.GET.get("endpoint") or None
    if endpoint_id == "all":
        endpoint_id = None
    resource_type_id = request.GET.get("resource_type") or None
    if resource_type_id == "all":
        resource_type_id = None
    time_range = request.GET.get("time_range", "24h")
    mode = request.GET.get("mode", "values")  # 'values' or 'events'

    now = timezone.now()
    start_date = None
    end_date = None
    if time_range == "1h":
        start_date = now - timedelta(hours=1)
    elif time_range == "7d":
        start_date = now - timedelta(days=7)
    elif time_range == "30d":
        start_date = now - timedelta(days=30)
    elif time_range == "custom":
        time_from_str = request.GET.get("time_from")
        time_to_str = request.GET.get("time_to")
        if time_from_str:
            try:
                parsed = parse_datetime(time_from_str)
                if parsed:
                    start_date = (
                        timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                    )
            except ValueError, TypeError:
                pass
        if time_to_str:
            try:
                parsed = parse_datetime(time_to_str)
                if parsed:
                    end_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                    # Flatpickr resolution is 1 minute; extend end by 1 minute so that
                    # "12:00 – 12:01" includes readings timestamped at 12:01:xx.
                    end_date = end_date + timedelta(minutes=1)
            except ValueError, TypeError:
                pass
    elif time_range == "all":
        start_date = None
    else:  # default 24h
        start_date = now - timedelta(hours=24)

    if request.GET.get("format") == "json":
        if mode == "values":
            # Filter resources by site through endpoints
            site_endpoints = get_site_filtered_endpoints(request, "can_view_data_analysis")
            resources = (
                Resource.objects.filter(endpoint__in=site_endpoints)
                .order_by("timestamp_created")
                .select_related("endpoint")
            )
            if start_date:
                resources = resources.filter(timestamp_created__gte=start_date)
            if end_date:
                resources = resources.filter(timestamp_created__lte=end_date)
            if endpoint_id:
                resources = resources.filter(endpoint_id=endpoint_id)
            if resource_type_id:
                resources = resources.filter(resource_type_id=resource_type_id)

            resource_type_obj = None
            if resource_type_id:
                resource_type_obj = ResourceType.objects.get(id=resource_type_id)

            paginator = Paginator(resources, 100)
            page_number = request.GET.get("page", 1)
            page_obj = paginator.get_page(page_number)

            data = []
            for r in page_obj:
                val = r.get_value()
                data.append(
                    {
                        "t": r.timestamp_created.isoformat(),
                        "y": val,
                        "endpoint": r.endpoint.endpoint,
                    }
                )

            return JsonResponse(
                {
                    "data": data,
                    "multi_endpoint": not bool(endpoint_id),
                    "is_numeric": resource_type_obj.data_type
                    in ["INTEGER", "FLOAT", "TIME", "BOOLEAN"]
                    if resource_type_obj
                    else False,
                    "has_next": page_obj.has_next(),
                    "has_previous": page_obj.has_previous(),
                    "number": page_obj.number,
                    "num_pages": paginator.num_pages,
                    "count": paginator.count,
                }
            )

        elif mode == "events":
            sort_col = request.GET.get("sort", "time")
            if sort_col not in EVENT_SORT_WHITELIST:
                sort_col = "time"
            sort_dir = request.GET.get("dir", "desc")
            order_string = f"{'' if sort_dir == 'asc' else '-'}{sort_col}"

            # Filter events by site through endpoints
            site_endpoints = get_site_filtered_endpoints(request, "can_view_data_analysis")
            events = (
                Event.objects.filter(endpoint__in=site_endpoints)
                .select_related("endpoint")
                .prefetch_related("resources__resource__resource_type")
                .order_by(order_string)
            )
            if start_date:
                events = events.filter(time__gte=start_date)
            if end_date:
                events = events.filter(time__lte=end_date)
            if endpoint_id:
                events = events.filter(endpoint_id=endpoint_id)
            event_type_filter = request.GET.get("event_type") or None
            if event_type_filter:
                events = events.filter(event_type=event_type_filter)

            paginator = Paginator(events, 50)
            page_number = request.GET.get("page", 1)
            page_obj = paginator.get_page(page_number)

            event_list = []
            for e in page_obj:
                res_data: dict[str, Any] = {}
                for er in e.resources.all():
                    res = er.resource
                    name = res.resource_type.name
                    if res.resource_type.data_type == ResourceType.OPAQUE:
                        size = res.get_binary_size()
                        value: Any = f"<raw: {size} bytes>" if size is not None else "<raw: N/A>"
                    else:
                        value = res.get_value()
                    if name in res_data:
                        existing = res_data[name]
                        if not isinstance(existing, list):
                            res_data[name] = [existing]
                        res_data[name].append(value)
                    else:
                        res_data[name] = value

                event_list.append(
                    {
                        "id": e.id,
                        "endpoint": e.endpoint.endpoint,
                        "type": e.event_type,
                        "time": e.time.isoformat(),
                        "data": res_data,
                    }
                )

            return JsonResponse(
                {
                    "events": event_list,
                    "has_next": page_obj.has_next(),
                    "has_previous": page_obj.has_previous(),
                    "number": page_obj.number,
                    "num_pages": paginator.num_pages,
                }
            )

    # Get distinct event types for the filter dropdown (scoped to user's site)
    event_types = (
        Event.objects.filter(endpoint__in=endpoints)
        .values_list("event_type", flat=True)
        .distinct()
        .order_by("event_type")
    )

    context = {
        "endpoints": endpoints,
        "resource_types": resource_types,
        "event_types": event_types,
        "selected_endpoint": request.GET.get("endpoint", ""),
        "selected_resource_type": request.GET.get("resource_type", ""),
        "selected_event_type": request.GET.get("event_type", ""),
        "selected_time_range": time_range,
        "selected_time_from": request.GET.get("time_from", ""),
        "selected_time_to": request.GET.get("time_to", ""),
        "selected_mode": mode,
    }

    return render(request, "frontend/data_analysis.html", context)


EXPORT_ROW_LIMIT = 50_000


def _parse_export_filters(request: Any) -> dict[str, Any]:
    """Parse and normalise the shared filter parameters used by both the data_analysis
    view and the export view so the logic lives in exactly one place."""
    endpoint_id = request.GET.get("endpoint") or None
    if endpoint_id == "all":
        endpoint_id = None
    resource_type_id = request.GET.get("resource_type") or None
    if resource_type_id == "all":
        resource_type_id = None
    event_type_filter = request.GET.get("event_type") or None
    time_range = request.GET.get("time_range", "24h")
    mode = request.GET.get("mode", "values")

    now = timezone.now()
    start_date = None
    end_date = None
    if time_range == "1h":
        start_date = now - timedelta(hours=1)
    elif time_range == "7d":
        start_date = now - timedelta(days=7)
    elif time_range == "30d":
        start_date = now - timedelta(days=30)
    elif time_range == "custom":
        time_from_str = request.GET.get("time_from")
        time_to_str = request.GET.get("time_to")
        if time_from_str:
            try:
                parsed = parse_datetime(time_from_str)
                if parsed:
                    start_date = (
                        timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                    )
            except ValueError, TypeError:
                pass
        if time_to_str:
            try:
                parsed = parse_datetime(time_to_str)
                if parsed:
                    end_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                    end_date = end_date + timedelta(minutes=1)
            except ValueError, TypeError:
                pass
    elif time_range == "all":
        start_date = None
    else:  # default 24h
        start_date = now - timedelta(hours=24)

    return {
        "endpoint_id": endpoint_id,
        "resource_type_id": resource_type_id,
        "event_type_filter": event_type_filter,
        "mode": mode,
        "start_date": start_date,
        "end_date": end_date,
    }


@login_required
def data_analysis_export(request):
    """Stream an Excel (.xlsx) export of all rows matching the current filter.

    Returns HTTP 400 JSON if the result set would exceed EXPORT_ROW_LIMIT rows.
    """
    if not _check_site_permission(request, "can_view_data_analysis"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    filters = _parse_export_filters(request)
    endpoint_id = filters["endpoint_id"]
    resource_type_id = filters["resource_type_id"]
    event_type_filter = filters["event_type_filter"]
    mode = filters["mode"]
    start_date = filters["start_date"]
    end_date = filters["end_date"]

    site_endpoints = get_site_filtered_endpoints(request, "can_view_data_analysis")

    wb = Workbook()
    ws = wb.active
    bold = Font(bold=True)

    if mode == "values":
        resources = (
            Resource.objects.filter(endpoint__in=site_endpoints)
            .order_by("timestamp_created")
            .select_related("endpoint", "resource_type")
        )
        if start_date:
            resources = resources.filter(timestamp_created__gte=start_date)
        if end_date:
            resources = resources.filter(timestamp_created__lte=end_date)
        if endpoint_id:
            resources = resources.filter(endpoint_id=endpoint_id)
        if resource_type_id:
            resources = resources.filter(resource_type_id=resource_type_id)

        count = resources.count()
        if count > EXPORT_ROW_LIMIT:
            msg = f"Export exceeds {EXPORT_ROW_LIMIT:,} rows. Narrow your filter and try again."
            return JsonResponse({"error": msg}, status=400)

        multi_endpoint = not bool(endpoint_id)
        if multi_endpoint:
            headers = ["Time", "Endpoint", "Resource Type", "Value"]
        else:
            headers = ["Time", "Resource Type", "Value"]

        ws.append(headers)
        for cell in ws[1]:
            cell.font = bold

        for r in resources:
            ts = r.timestamp_created.strftime("%Y-%m-%d %H:%M:%S") if r.timestamp_created else ""
            val = r.get_value()
            rt_name = r.resource_type.name if r.resource_type else ""
            if multi_endpoint:
                ws.append([ts, r.endpoint.endpoint, rt_name, val])
            else:
                ws.append([ts, rt_name, val])

        ws.title = "Sensor Values"

    else:  # events mode
        events = (
            Event.objects.filter(endpoint__in=site_endpoints)
            .select_related("endpoint")
            .prefetch_related("resources__resource__resource_type")
            .order_by("-time")
        )
        if start_date:
            events = events.filter(time__gte=start_date)
        if end_date:
            events = events.filter(time__lte=end_date)
        if endpoint_id:
            events = events.filter(endpoint_id=endpoint_id)
        if event_type_filter:
            events = events.filter(event_type=event_type_filter)

        count = events.count()
        if count > EXPORT_ROW_LIMIT:
            msg = f"Export exceeds {EXPORT_ROW_LIMIT:,} rows. Narrow your filter and try again."
            return JsonResponse({"error": msg}, status=400)

        # Two-pass: collect all column names first (with array expansion), then write rows.
        # Array resources produce indexed columns: name[0], name[1], ...
        event_list = list(events)

        # First pass: build res_data per event and find all column names
        events_res_data: list[dict[str, Any]] = []
        col_order: dict[str, None] = {}  # ordered set of column names

        for e in event_list:
            res_data_ev: dict[str, Any] = {}
            for er in e.resources.all():
                res = er.resource
                name = res.resource_type.name
                if res.resource_type.data_type == ResourceType.OPAQUE:
                    size = res.get_binary_size()
                    value: Any = f"<raw: {size} bytes>" if size is not None else "<raw: N/A>"
                else:
                    value = res.get_value()
                if name in res_data_ev:
                    existing = res_data_ev[name]
                    if not isinstance(existing, list):
                        res_data_ev[name] = [existing]
                    res_data_ev[name].append(value)
                else:
                    res_data_ev[name] = value
            events_res_data.append(res_data_ev)
            for name, val in res_data_ev.items():
                if isinstance(val, list):
                    for idx in range(len(val)):
                        col_order[f"{name}[{idx}]"] = None
                else:
                    col_order[name] = None

        extra_cols = list(col_order.keys())
        headers = ["Time", "Endpoint", "Event Type"] + extra_cols
        ws.append(headers)
        for cell in ws[1]:
            cell.font = bold

        for e, res_data_ev in zip(event_list, events_res_data, strict=True):
            ts = e.time.strftime("%d.%m.%Y %H:%M:%S")
            row: list[Any] = [ts, e.endpoint.endpoint, e.event_type]
            for col in extra_cols:
                # Check if col is an indexed name like "foo[2]"
                bracket = col.rfind("[")
                if bracket != -1 and col.endswith("]"):
                    base_name = col[:bracket]
                    idx = int(col[bracket + 1 : -1])
                    val_list = res_data_ev.get(base_name)
                    if isinstance(val_list, list) and idx < len(val_list):
                        row.append(val_list[idx])
                    else:
                        row.append("")
                else:
                    cell_val = res_data_ev.get(col, "")
                    # scalar stored as list when another event has more elements: skip index
                    row.append("" if isinstance(cell_val, list) else cell_val)
            ws.append(row)

        ws.title = "Events"

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="flownexus_export.xlsx"'
    return response


# ---------------------------------------------------------------------------
# Pump Monitor
# ---------------------------------------------------------------------------

PUMP_EVENT_TYPE = "10300"
PM_PRESS_RAW_NAME = "pm_press_raw"
PM_SAMPLE_RATE_HZ = 50


def _decode_raw_samples(binary_value: bytes | None) -> list[int]:
    """Decode OPAQUE binary_value into a list of unsigned 8-bit pressure samples."""
    if not binary_value:
        return []
    return list(binary_value)


def _get_pm_press_raw_resource(event: Event) -> Resource | None:
    """Return the pm_press_raw Resource linked to *event*, or None."""
    er = (
        EventResource.objects.filter(
            event=event,
            resource__resource_type__name=PM_PRESS_RAW_NAME,
        )
        .select_related("resource")
        .first()
    )
    return er.resource if er else None


def _pm_sample_count(event: Event, prefetched_resources: Any = None) -> int:
    """Return the number of 8-bit samples in pm_press_raw for *event*.

    When *prefetched_resources* (event.resources.all()) is provided the lookup
    is done in-memory to avoid N+1 queries.
    """
    resources_iter = (
        prefetched_resources if prefetched_resources is not None else event.resources.all()
    )  # noqa: E501
    for er in resources_iter:
        res = er.resource
        if res.resource_type.name == PM_PRESS_RAW_NAME:
            if res.binary_value is not None:
                return len(res.binary_value)
            return 0
    return 0


def _parse_pm_time_filters(request: Any) -> tuple[Any, Any]:
    """Parse time range parameters and return (start_date, end_date)."""
    time_range = request.GET.get("time_range", "24h")
    now = timezone.now()
    start_date = None
    end_date = None
    if time_range == "1h":
        start_date = now - timedelta(hours=1)
    elif time_range == "7d":
        start_date = now - timedelta(days=7)
    elif time_range == "30d":
        start_date = now - timedelta(days=30)
    elif time_range == "custom":
        time_from_str = request.GET.get("time_from")
        time_to_str = request.GET.get("time_to")
        if time_from_str:
            try:
                parsed = parse_datetime(time_from_str)
                if parsed:
                    start_date = (
                        timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                    )
            except ValueError, TypeError:
                pass
        if time_to_str:
            try:
                parsed = parse_datetime(time_to_str)
                if parsed:
                    end_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                    end_date = end_date + timedelta(minutes=1)
            except ValueError, TypeError:
                pass
    elif time_range == "all":
        start_date = None
    else:  # default 24h
        start_date = now - timedelta(hours=24)
    return start_date, end_date


PM_SORT_WHITELIST = {"time", "endpoint", "sample_count"}


def _build_pm_queryset(
    site_endpoints: Any,
    endpoint_id: str | None,
    start_date: Any,
    end_date: Any,
    sort_col: str = "time",
    sort_dir: str = "desc",
) -> Any:
    """Return a filtered queryset of pump-monitoring events (10300).

    Annotates each event with ``sample_count`` (the byte-length of the
    associated ``pm_press_raw`` OPAQUE resource, defaulting to 0).
    """
    # Subquery: length of binary_value for the pm_press_raw resource linked to each event
    raw_length_sq = Subquery(
        EventResource.objects.filter(
            event_id__exact=OuterRef("pk"),
            resource__resource_type__name=PM_PRESS_RAW_NAME,
        )
        .annotate(blen=Coalesce(Length("resource__binary_value"), Value(0)))
        .values("blen")[:1]
    )

    events = (
        Event.objects.filter(
            endpoint__in=site_endpoints,
            event_type=PUMP_EVENT_TYPE,
        )
        .select_related("endpoint__site")
        .prefetch_related("resources__resource__resource_type")
        .annotate(sample_count=Coalesce(raw_length_sq, Value(0)))
    )
    if start_date:
        events = events.filter(time__gte=start_date)
    if end_date:
        events = events.filter(time__lte=end_date)
    if endpoint_id:
        events = events.filter(endpoint_id=endpoint_id)

    # Apply sort (whitelist to prevent injection)
    if sort_col not in PM_SORT_WHITELIST:
        sort_col = "time"
    order_string = f"{'' if sort_dir == 'asc' else '-'}{sort_col}"
    events = events.order_by(order_string)

    return events


@login_required
def pump_monitor(request):
    """Pump Monitor page — lists pump-monitoring events (10300) and provides
    a detail view with a pressure-gradient chart."""
    if not _check_site_permission(request, "can_view_data_analysis"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    endpoints = get_site_filtered_endpoints(request, "can_view_data_analysis")
    endpoint_id = request.GET.get("endpoint") or None
    if endpoint_id == "all":
        endpoint_id = None
    time_range = request.GET.get("time_range", "24h")

    start_date, end_date = _parse_pm_time_filters(request)

    fmt = request.GET.get("format")

    if fmt == "json":
        sort_col = request.GET.get("sort", "time")
        sort_dir = request.GET.get("dir", "desc")
        events = _build_pm_queryset(
            endpoints, endpoint_id, start_date, end_date, sort_col, sort_dir
        )
        paginator = Paginator(events, 50)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        event_list = []
        for e in page_obj:
            prefetched = e.resources.all()
            sample_count = _pm_sample_count(e, prefetched_resources=prefetched)
            event_list.append(
                {
                    "id": e.id,
                    "endpoint": e.endpoint.endpoint,
                    "site": e.endpoint.site.name if e.endpoint.site else "",
                    "time": e.time.isoformat(),
                    "sample_count": sample_count,
                }
            )

        return JsonResponse(
            {
                "events": event_list,
                "has_next": page_obj.has_next(),
                "has_previous": page_obj.has_previous(),
                "number": page_obj.number,
                "num_pages": paginator.num_pages,
            }
        )

    if fmt == "detail":
        event_id = request.GET.get("event_id")
        if not event_id:
            return JsonResponse({"error": "event_id required"}, status=400)
        event = (
            Event.objects.filter(
                id=event_id,
                endpoint__in=endpoints,
                event_type=PUMP_EVENT_TYPE,
            )
            .select_related("endpoint__site")
            .first()
        )
        if not event:
            return JsonResponse({"error": "Event not found"}, status=404)

        raw_resource = _get_pm_press_raw_resource(event)
        samples = _decode_raw_samples(raw_resource.binary_value if raw_resource else None)
        chart_data = [{"x": round(i / PM_SAMPLE_RATE_HZ, 4), "y": s} for i, s in enumerate(samples)]

        return JsonResponse(
            {
                "id": event.id,
                "endpoint": event.endpoint.endpoint,
                "site": event.endpoint.site.name if event.endpoint.site else "",
                "time": event.time.isoformat(),
                "sample_count": len(samples),
                "chart_data": chart_data,
            }
        )

    context = {
        "endpoints": endpoints,
        "selected_endpoint": request.GET.get("endpoint", ""),
        "selected_time_range": time_range,
        "selected_time_from": request.GET.get("time_from", ""),
        "selected_time_to": request.GET.get("time_to", ""),
    }
    return render(request, "frontend/pump_monitor.html", context)


PUMP_EXPORT_ROW_LIMIT = 20_000  # max samples per event (= max Excel rows in output)
PUMP_EXPORT_EVENT_LIMIT = 500  # max events (= max event columns in output)


@login_required
def pump_monitor_export(request):
    """Export pump-monitoring events as a single Excel sheet in wide format.

    Columns: sample_index | seconds | <time endpoint> | <time endpoint> | ...
    Rows:    one row per sample position; events grow to the right.

    Memory-efficient: uses openpyxl write-only mode (cells are never held in
    RAM as a grid) and keeps raw sample data as bytes (no Python int conversion).
    """
    if not _check_site_permission(request, "can_view_data_analysis"):
        return HttpResponseForbidden("You don't have permission to view this page.")

    endpoints = get_site_filtered_endpoints(request, "can_view_data_analysis")
    endpoint_id = request.GET.get("endpoint") or None
    if endpoint_id == "all":
        endpoint_id = None

    start_date, end_date = _parse_pm_time_filters(request)
    events = _build_pm_queryset(endpoints, endpoint_id, start_date, end_date)

    event_list = list(events[: PUMP_EXPORT_EVENT_LIMIT + 1])

    if len(event_list) > PUMP_EXPORT_EVENT_LIMIT:
        msg = (
            f"Export exceeds {PUMP_EXPORT_EVENT_LIMIT:,} events. Narrow your filter and try again."
        )
        return JsonResponse({"error": msg}, status=400)

    # Collect raw sample bytes per event — keep as bytes to avoid per-byte Python int overhead.
    event_rows: list[tuple[Any, bytes]] = []
    for e in event_list:
        raw_bytes: bytes = b""
        for er in e.resources.all():
            if er.resource.resource_type.name == PM_PRESS_RAW_NAME:
                raw_bytes = er.resource.binary_value or b""
                break
        event_rows.append((e, raw_bytes))

    max_samples = max((len(s) for _, s in event_rows), default=0)

    if max_samples > PUMP_EXPORT_ROW_LIMIT:
        msg = (
            f"Export exceeds {PUMP_EXPORT_ROW_LIMIT:,} samples per event. "
            "Narrow your filter and try again."
        )
        return JsonResponse({"error": msg}, status=400)

    # write_only=True: openpyxl streams rows directly to the file — no full grid kept in RAM.
    wb = Workbook(write_only=True)
    bold = Font(bold=True)
    ws = wb.create_sheet(title="Samples")

    # Header row — use WriteOnlyCell to apply bold formatting in write-only mode.
    header_values = ["sample_index", "seconds"] + [
        f"{e.time.strftime('%d.%m.%Y %H:%M:%S')} {e.endpoint.endpoint}" for e, _ in event_rows
    ]
    header_cells = [WriteOnlyCell(ws, value=v) for v in header_values]
    for cell in header_cells:
        cell.font = bold
    ws.append(header_cells)

    # Data rows: one row per sample position; bytes[idx] returns an int directly in Python 3.
    for idx in range(max_samples):
        seconds = round(idx / PM_SAMPLE_RATE_HZ, 4)
        row: list[Any] = [idx, seconds]
        for _, raw_bytes in event_rows:
            row.append(raw_bytes[idx] if idx < len(raw_bytes) else None)
        ws.append(row)

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer.read(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="pump_monitor_export.xlsx"'
    return response


@login_required
def profile(request):
    """Display user profile with memberships and password change form."""
    memberships = (
        SiteMembership.objects.filter(user=request.user)
        .select_related("site")
        .order_by("site__name")
    )

    password_form = ProfilePasswordChangeForm(user=request.user)
    password_success = False

    if request.method == "POST":
        password_form = ProfilePasswordChangeForm(user=request.user, data=request.POST)
        if password_form.is_valid():
            password_form.save()
            log_audit(
                "auth.password_changed",
                f"User {request.user.username} changed password",
                outcome="success",
                target_user=request.user.username,
            )
            password_success = True
            password_form = ProfilePasswordChangeForm(user=request.user)

    context = {
        "memberships": memberships,
        "password_form": password_form,
        "password_success": password_success,
    }

    return render(request, "frontend/profile.html", context)
