#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Firmware pages: Images, Updates, Rollouts, and the image actions (step 3.4)."""

from datetime import timedelta
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fleet.firmware import timeline
from fleet.test_endpoints import HOSTILE, login, no_dispatch, resource_types, use_site
from sensordata import services
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    FirmwareFactory,
    ResourceFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import Firmware, FirmwareUpdate, ResourceType, SiteMembership
from sensordata.services import Principal

Role = SiteMembership.Role
Status = FirmwareUpdate.Status
pytestmark = pytest.mark.django_db
__all__ = ["no_dispatch", "resource_types"]

IMAGES = reverse("fleet:firmware")
UPDATES = reverse("fleet:firmware-updates")
ROLLOUTS = reverse("fleet:firmware-rollouts")
UPLOAD = reverse("fleet:firmware-upload")
DELETE = reverse("fleet:firmware-delete")
RESTORE = reverse("fleet:firmware-restore")
START = reverse("fleet:update-start")


def html(response):
    return response.content.decode()


def update(endpoint, firmware=None, status=Status.PENDING, **fields):
    return FirmwareUpdate.objects.create(
        endpoint=endpoint, firmware=firmware or FirmwareFactory(), status=status, **fields
    )


def superuser(client, site=None):
    client.force_login(UserFactory(is_superuser=True))
    if site is not None:
        use_site(client, site.id)


@pytest.fixture
def site():
    return SiteFactory(name="Depot")


@pytest.fixture
def endpoint(resource_types, site):
    now = timezone.now()
    return EndpointFactory(
        endpoint="ep", site=site, last_registration_event_at=now, last_seen_at=now
    )


@pytest.fixture
def media(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path


def binary(size=16, name="app.bin"):
    return SimpleUploadedFile(name, b"x" * size)


# --- Access ---


class TestAccess:
    @pytest.mark.parametrize("url", [IMAGES, UPDATES, ROLLOUTS])
    @pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
    def test_fleet_roles_read_the_tabs(self, client, site, url, role):
        login(client, role, site=site)
        response = client.get(url)
        assert response.status_code == 200
        assert f'href="{url}" aria-current="page"' in html(response)

    def test_member_without_fleet_access_is_forbidden(self, client):
        membership = SiteMembershipFactory(role=Role.ADMIN, fleet_access=False)
        client.force_login(membership.user)
        for url in (IMAGES, UPDATES, ROLLOUTS):
            assert client.get(url).status_code == 403

    def test_viewer_sees_no_actions(self, client, endpoint):
        FirmwareFactory(version="v1.0.0")
        update(endpoint, status=Status.FAILED)
        login(client, Role.VIEWER, site=endpoint.site)
        for url in (IMAGES, UPDATES):
            page = html(client.get(url))
            for marker in ("fleet-start-dialog", "fleet-upload-dialog", "fleet-delete-dialog"):
                assert marker not in page
            assert "fleet-cancel-dialog" not in page

    def test_operator_starts_but_does_not_manage_images(self, client, endpoint):
        FirmwareFactory(version="v1.0.0")
        login(client, Role.OPERATOR, site=endpoint.site)
        page = html(client.get(IMAGES))
        assert 'data-fleet-image="v1.0.0"' in page
        assert "fleet-upload-dialog" not in page
        assert "fleet-delete-dialog" not in page

    def test_superuser_manages_images_in_all_sites(self, client, endpoint):
        SiteMembershipFactory(site=SiteFactory())
        FirmwareFactory(version="v1.0.0")
        superuser(client)
        use_site(client, "all")
        page = html(client.get(IMAGES))
        assert "fleet-upload-dialog" in page
        assert 'data-bs-target="#fleet-delete-dialog" data-version="v1.0.0"' in page
        assert "fleet-start-dialog" not in page

    @pytest.mark.parametrize("url", [UPLOAD, DELETE, RESTORE])
    def test_image_actions_need_a_superuser(self, client, site, url, media):
        FirmwareFactory(version="v1.0.0", is_deleted=url == RESTORE)
        login(client, Role.ADMIN, site=site)
        data = {"version": "v1.0.0", "file": binary()} if url == UPLOAD else {"version": "v1.0.0"}
        assert client.post(url, data).status_code == 403
        assert Firmware.objects.get().is_deleted is (url == RESTORE)

    def test_navigation_marks_firmware_active_on_every_tab(self, client, site):
        login(client, Role.VIEWER, site=site)
        for url in (IMAGES, UPDATES, ROLLOUTS):
            nav = client.get(url).context["fleet_nav"]["top"]
            assert [entry.item.id for entry in nav if entry.active] == ["firmware"]


# --- Images ---


class TestImages:
    def test_newest_version_first_and_sorts(self, client, site):
        for version in ("v1.2.0", "v1.10.0", "v1.9.0-rc1", "v1.9.0"):
            FirmwareFactory(version=version)
        login(client, Role.VIEWER, site=site)

        def versions(**params):
            return [row.image.version for row in client.get(IMAGES, params).context["rows"]]

        assert versions() == ["v1.10.0", "v1.9.0", "v1.9.0-rc1", "v1.2.0"]
        assert versions(sort="version") == ["v1.2.0", "v1.9.0-rc1", "v1.9.0", "v1.10.0"]
        assert versions(sort="-uploaded")[0] == "v1.9.0"
        assert versions(sort="uploaded")[0] == "v1.2.0"
        assert versions(sort="bogus") == versions()
        assert versions(q="1.9") == ["v1.9.0", "v1.9.0-rc1"]

    def test_deleted_images_are_hidden_unless_requested(self, client, site):
        FirmwareFactory(version="v1.0.0")
        FirmwareFactory(version="v2.0.0", is_deleted=True)
        login(client, Role.VIEWER, site=site)
        response = client.get(IMAGES)
        assert [row.image.version for row in response.context["rows"]] == ["v1.0.0"]
        response = client.get(IMAGES, {"deleted": "1"})
        assert [row.image.version for row in response.context["rows"]] == ["v2.0.0", "v1.0.0"]
        assert "fnx-row-deleted" in html(response)

    def test_all_deleted_offers_show_deleted(self, client, site):
        FirmwareFactory(version="v1.0.0", is_deleted=True)
        login(client, Role.VIEWER, site=site)
        page = html(client.get(IMAGES))
        assert "No usable firmware images" in page
        assert "?deleted=1" in page

    def test_no_images_yet(self, client, site):
        superuser(client, site)
        page = html(client.get(IMAGES))
        assert "No firmware images yet" in page
        assert 'data-bs-target="#fleet-upload-dialog"' in page

    def test_installed_on_counts_the_scope_and_links_reported_version(self, client, endpoint):
        image = FirmwareFactory(version="v0.9.13-dev1")
        endpoint.firmware_version = "v0.9.13_dev1"
        endpoint.save()
        EndpointFactory(site=endpoint.site, firmware_version="v0.9.13-dev1")
        EndpointFactory(site=SiteFactory(), firmware_version="v0.9.13-dev1")
        update(EndpointFactory(site=endpoint.site), firmware=image, status=Status.DOWNLOADING)
        update(EndpointFactory(site=SiteFactory()), firmware=image, status=Status.DOWNLOADING)
        login(client, Role.VIEWER, site=endpoint.site)

        row = client.get(IMAGES).context["rows"][0]

        assert row.installed == 2
        assert row.installed_url == "/fleet/endpoints/?fw=v0.9.13-dev1"
        assert row.updating == 1
        assert row.active_all == 2
        assert "status=active&amp;fw=v0.9.13-dev1" in html(client.get(IMAGES))

    def test_missing_file_has_no_size(self, client, site):
        image = FirmwareFactory(version="v1.0.0")
        image.binary.storage.delete(image.binary.name)
        login(client, Role.VIEWER, site=site)
        assert client.get(IMAGES).context["rows"][0].size is None


class TestUpload:
    def test_superuser_uploads(self, client, site, media):
        superuser(client, site)
        with mock.patch("core.audit.log_audit") as log:
            response = client.post(UPLOAD, {"version": " v2.0.0 ", "file": binary(10)})
        assert response.status_code == 302
        assert response.url == IMAGES
        image = Firmware.objects.get()
        assert (image.version, image.binary.size, image.is_deleted) == ("v2.0.0", 10, False)
        assert log.call_args.args[0] == "firmware.uploaded"

    @pytest.mark.parametrize(
        ("version", "size", "field", "text"),
        [
            ("", 10, "version", "This field is required."),
            ("v 2", 10, "version", "The version cannot contain spaces."),
            ("v1.0.0", 10, "version", "Version v1.0.0 already exists."),
            ("v0.1.0", 10, "version", "exists as a deleted image. Restore it instead."),
            ("v2.0.0", 0, "file", "The file is empty."),
            ("v2.0.0", 1024 * 1024 + 1, "file", "The file is larger than 1 MB."),
        ],
    )
    def test_rejected_upload_reopens_the_dialog(
        self, client, site, media, version, size, field, text
    ):
        FirmwareFactory(version="v1.0.0")
        FirmwareFactory(version="v0.1.0", is_deleted=True)
        superuser(client, site)
        response = client.post(UPLOAD, {"version": version, "file": binary(size)})
        assert response.status_code == 400
        assert text in " ".join(response.context["upload"].errors[field])
        assert response.context["upload_open"]
        assert "data-ui-open" in html(response)
        assert Firmware.objects.count() == 2

    def test_rejected_upload_links_stay_on_the_images_tab(self, client, site, media):
        FirmwareFactory(version="v1.0.0")
        superuser(client, site)
        response = client.post(UPLOAD, {"version": "v1.0.0", "file": binary()})
        page = html(response)
        assert f'action="{IMAGES}"' in page
        assert response.context["show_deleted_url"] == f"{IMAGES}?deleted=1"
        assert response.context["headers"]["version"].href == f"{IMAGES}?sort=version"
        assert response.context["next"] == IMAGES
        assert UPLOAD + "?" not in page

    def test_missing_file(self, client, site, media):
        superuser(client, site)
        response = client.post(UPLOAD, {"version": "v2.0.0"})
        assert response.status_code == 400
        assert "file" in response.context["upload"].errors

    def test_service_rejects_non_superusers(self, site):
        user = SiteMembershipFactory(site=site, role=Role.ADMIN).user
        with pytest.raises(services.PermissionDenied):
            services.upload_firmware(services.Principal.for_user(user), "v1", binary())


class TestDeleteRestore:
    def test_delete_and_restore(self, client, site, media):
        FirmwareFactory(version="v1.0.0")
        superuser(client, site)
        with mock.patch("core.audit.log_audit") as log:
            response = client.post(DELETE, {"version": "v1.0.0", "next": f"{IMAGES}?q=v1"})
        assert response.url == f"{IMAGES}?q=v1"
        assert Firmware.objects.get().is_deleted
        assert log.call_args.args[0] == "firmware.deleted"
        with mock.patch("core.audit.log_audit") as log:
            client.post(RESTORE, {"version": "v1.0.0", "next": "https://evil.example/"})
        assert not Firmware.objects.get().is_deleted
        assert log.call_args.args[0] == "firmware.restored"

    def test_delete_is_blocked_by_an_active_update_in_any_site(self, client, endpoint, media):
        image = FirmwareFactory(version="v1.0.0")
        update(EndpointFactory(site=SiteFactory()), firmware=image, status=Status.UPDATING)
        superuser(client, endpoint.site)
        with mock.patch("core.audit.log_audit") as log:
            response = client.post(DELETE, {"version": "v1.0.0"}, follow=True)
        assert not Firmware.objects.get().is_deleted
        assert log.call_args.args[0] == "firmware.delete_blocked"
        assert "1 active update uses it" in html(response)

    def test_blocked_message_uses_the_count_of_the_service(self, client, endpoint):
        FirmwareFactory(version="v1.0.0")
        superuser(client, endpoint.site)
        with mock.patch.object(services, "delete_firmware", side_effect=services.ImageInUse(3)):
            response = client.post(DELETE, {"version": "v1.0.0"}, follow=True)
        assert "3 active updates use it" in html(response)

    def test_delete_dialog_carries_the_active_count_of_all_sites(self, client, endpoint):
        image = FirmwareFactory(version="v1.0.0")
        update(EndpointFactory(site=SiteFactory()), firmware=image, status=Status.UPDATING)
        superuser(client, endpoint.site)
        page = html(client.get(IMAGES))
        assert 'data-version="v1.0.0" data-active="1"' in page
        assert "View active updates in all sites" in page

    def test_unknown_image(self, client, site):
        superuser(client, site)
        response = client.post(DELETE, {"version": "nope"}, follow=True)
        assert "The image nope does not exist." in html(response)

    def test_admin_restore_is_audited(self, client, media):
        image = FirmwareFactory(version="v1.0.0", is_deleted=True)
        client.force_login(UserFactory(is_superuser=True, is_staff=True))
        url = reverse("admin:sensordata_firmware_change", args=[image.pk])
        with mock.patch("core.audit.log_audit") as log:
            client.post(url, {"version": "v1.0.0"})
        assert not Firmware.objects.get().is_deleted
        assert log.call_args.args[0] == "firmware.restored"


# --- Updates ---


class TestUpdates:
    def test_scope_newest_first_with_endpoint_and_from(self, client, endpoint):
        first = update(endpoint, status=Status.SUCCEEDED)
        second = update(endpoint, status=Status.FAILED)
        update(EndpointFactory(site=SiteFactory()))
        login(client, Role.VIEWER, site=endpoint.site)
        response = client.get(UPDATES)
        assert [row.update for row in response.context["updates"].rows] == [second, first]
        assert reverse("fleet:endpoint-tab", args=["ep", "firmware"]) in html(response)

    def test_filters(self, client, endpoint):
        image = FirmwareFactory(version="v2.0.0")
        other = EndpointFactory(endpoint="other", site=endpoint.site)
        active = update(endpoint, firmware=image, status=Status.DOWNLOADING)
        failed = update(other, status=Status.FAILED)
        old = update(other, status=Status.CANCELLED)
        FirmwareUpdate.objects.filter(pk=old.pk).update(
            timestamp_created=timezone.now() - timedelta(days=10)
        )
        login(client, Role.VIEWER, site=endpoint.site)

        def rows(**params):
            return [row.update for row in client.get(UPDATES, params).context["updates"].rows]

        assert rows(status="active") == [active]
        assert rows(status="failed") == [failed]
        assert rows(status="bogus") == [failed, active, old]
        assert rows(fw="v2.0.0") == [active]
        assert rows(q="oth") == [failed, old]
        assert rows(q="2.0") == [active]
        assert rows(period="7d") == [failed, active]
        assert rows(sort="started") == [old, active, failed]
        assert client.get(UPDATES).context["updates"].targets[0] == "v2.0.0"

    def test_failed_callout_counts_the_last_7_days(self, client, endpoint):
        update(endpoint, status=Status.FAILED)
        update(endpoint, status=Status.FAILED)
        old = update(EndpointFactory(site=endpoint.site), status=Status.FAILED)
        FirmwareUpdate.objects.filter(pk=old.pk).update(
            timestamp_created=timezone.now() - timedelta(days=8)
        )
        login(client, Role.VIEWER, site=endpoint.site)
        response = client.get(UPDATES)
        assert response.context["failed"] == {"updates": 2, "endpoints": 1}
        assert "2 updates failed in the last 7 days" in html(response)
        assert "status=failed&amp;period=7d" in html(response)
        assert client.get(UPDATES, {"status": "failed"}).context["failed"] is None

    def test_retry_and_cancel(self, client, endpoint):
        other = EndpointFactory(endpoint="other", site=endpoint.site)
        older = update(endpoint, status=Status.FAILED)
        newest = update(endpoint, status=Status.FAILED)
        deleted = update(other, firmware=FirmwareFactory(is_deleted=True), status=Status.FAILED)
        active = update(EndpointFactory(site=endpoint.site), status=Status.URI_SENT)
        login(client, Role.OPERATOR, site=endpoint.site)
        rows = {row.update: row for row in client.get(UPDATES).context["updates"].rows}
        assert rows[newest].retry and not rows[older].retry and not rows[deleted].retry
        assert rows[active].cancel and not rows[newest].cancel
        page = html(client.get(UPDATES))
        assert 'data-fleet-endpoint="ep"' in page
        assert f'data-update="{active.pk}"' in page

    def test_pending_waits_for_wakeup(self, client, endpoint):
        endpoint.binding_mode = "UQ"
        endpoint.last_seen_at = endpoint.last_registration_event_at = timezone.now() - timedelta(
            minutes=10
        )
        endpoint.lifetime = 3600
        endpoint.save()
        update(endpoint)
        login(client, Role.VIEWER, site=endpoint.site)
        assert client.get(UPDATES).context["updates"].rows[0].wait == "wakeup"
        assert "Waits for wake-up" in html(client.get(UPDATES))

    def test_show_failed_clears_search_and_target(self, client, endpoint):
        update(endpoint, status=Status.FAILED)
        login(client, Role.VIEWER, site=endpoint.site)
        response = client.get(UPDATES, {"status": "active", "fw": "v2.0.0", "q": "x"})
        assert response.context["failed_url"] == f"{UPDATES}?status=failed&period=7d"

    def test_tab_count_and_empty_states(self, client, endpoint):
        login(client, Role.OPERATOR, site=endpoint.site)
        page = html(client.get(UPDATES))
        assert "No firmware updates yet" in page
        assert "fnx-tab-count" not in page
        update(endpoint, status=Status.DOWNLOADING)
        tabs = client.get(IMAGES).context["tabs"]
        assert [tab["count"] for tab in tabs] == [0, 1, 0]
        assert "No updates match" in html(client.get(UPDATES, {"status": "failed"}))

    def test_all_sites_shows_site_and_is_read_only(self, client, endpoint):
        user = UserFactory()
        SiteMembershipFactory(user=user, site=endpoint.site, role=Role.OPERATOR)
        SiteMembershipFactory(user=user, role=Role.OPERATOR)
        client.force_login(user)
        use_site(client, "all")
        update(endpoint, status=Status.DOWNLOADING)
        page = html(client.get(UPDATES))
        assert "fnx-site-cell" in page
        assert "fleet-cancel-dialog" not in page
        assert "fleet-start-dialog" not in page


def rt(object_id, resource_id):
    return ResourceType.objects.get(object_id=object_id, resource_id=resource_id)


def timed_update(endpoint, status, confirmed=(None, None), reports=()):
    """An update to v2.0.0 that ran for 12 minutes; other times are minutes after its start."""
    start = timezone.now() - timedelta(hours=1)

    def at(minute):
        return None if minute is None else start + timedelta(minutes=minute)

    write, execute = (
        EndpointOperationFactory(
            endpoint=endpoint,
            resource_type=rt(5, resource_id),
            status="CONFIRMED" if minute else "FAILED",
            last_attempt=at(minute),
            timestamp_confirmed=at(minute),
        )
        for resource_id, minute in zip((1, 2), confirmed, strict=True)
    )
    image = Firmware.objects.filter(version="v2.0.0").first() or FirmwareFactory(version="v2.0.0")
    fw = update(
        endpoint,
        image,
        status,
        send_uri_operation=write,
        execute_operation=execute,
        completed_at=at(12) if status in FirmwareUpdate.TERMINAL_STATUSES else None,
    )
    FirmwareUpdate.objects.filter(pk=fw.pk).update(timestamp_created=start)
    fw.refresh_from_db()
    for minute, path, reported in reports:
        object_id, _, resource_id = map(int, path.split("/"))
        ResourceFactory(
            endpoint=endpoint,
            resource_type=rt(object_id, resource_id),
            timestamp_created=at(minute),
            **{"str_value" if object_id == 3 else "int_value": reported},
        )
    return fw, at


BEFORE = [(-5, "5/0/3", 2), (-4, "3/0/3", "v1.0.0")]
DOWNLOAD = [(2, "5/0/3", 1), (2, "5/0/5", 0), (3, "5/0/3", 1), (7, "5/0/3", 2)]
REBOOT = [(9, "5/0/3", 3), (10, "5/0/3", 0), (10, "5/0/5", 0)]


class TestTimeline:
    @pytest.mark.parametrize(
        ("status", "confirmed", "reports", "current", "times"),
        [
            pytest.param(
                Status.SUCCEEDED,
                (1, 8),
                [*DOWNLOAD, *REBOOT, (10, "3/0/3", "V2.0.0"), (11, "5/0/5", 1)],
                5,
                [1, 2, 7, 9, 10, 12],
                id="succeeded",
            ),
            pytest.param(
                Status.FAILED,
                (1, 8),
                [*DOWNLOAD, *REBOOT, (11, "3/0/3", "v1.0.0")],
                3,
                [1, 2, 7, 9, None, None],
                id="old version after reboot",
            ),
            pytest.param(
                Status.CANCELLED,
                (1, None),
                [(0, "5/0/3", 0), (2, "5/0/3", 1)],
                1,
                [1, 2, None, None, None, None],
                id="cancelled in download",
            ),
            pytest.param(
                Status.SUCCEEDED, (1, 8), [], 5, [1, None, None, 8, None, 12], id="missing rows"
            ),
            pytest.param(
                Status.FAILED, (None, None), [], 0, [None] * 6, id="package URI never confirmed"
            ),
            pytest.param(
                Status.DOWNLOADED, (1, None), DOWNLOAD, 2, [1, 2, 7, None, None, None], id="active"
            ),
        ],
    )
    def test_steps(self, endpoint, status, confirmed, reports, current, times):
        fw, at = timed_update(endpoint, status, confirmed, [*BEFORE, *reports])
        principal = Principal.for_user(UserFactory(is_superuser=True))
        steps = timeline(fw, services.update_reports(principal, [fw])[fw.pk]).steps
        assert [step.at for step in steps] == [at(minute) for minute in times]
        assert [step.current for step in steps] == [i == current for i in range(6)]
        assert [step.done for step in steps] == [i < current for i in range(6)]

    def test_updates_page_has_a_timeline_per_row_without_extra_queries(
        self, client, endpoint, django_assert_num_queries
    ):
        first, at = timed_update(endpoint, Status.SUCCEEDED, (1, 8), DOWNLOAD)
        login(client, Role.VIEWER, site=endpoint.site)
        client.get(UPDATES)
        with CaptureQueriesContext(connection) as captured:
            client.get(UPDATES)
        for _ in range(3):
            other = EndpointFactory(site=endpoint.site)
            timed_update(other, Status.CANCELLED, (1, None), [(4, "5/0/3", 1)])
        with django_assert_num_queries(len(captured)):
            response = client.get(UPDATES)
        rows = {row.update: row.timeline for row in response.context["updates"].rows}
        assert rows[first].steps[1].at == at(2)
        assert [t.steps[1].current for t in rows.values()] == [True, True, True, False]
        assert html(response).count("data-ui-collapsible") == 4


class TestStartFromFirmware:
    def test_dialog_offers_operable_endpoints_with_state(self, client, endpoint):
        FirmwareFactory(version="v1.0.0")
        busy = EndpointFactory(endpoint="busy", site=endpoint.site)
        update(busy, status=Status.DOWNLOADING)
        EndpointFactory(endpoint="never", site=endpoint.site)
        EndpointFactory(endpoint="elsewhere", site=SiteFactory())
        endpoint.firmware_version = "v1.0.0"
        endpoint.save()
        login(client, Role.OPERATOR, site=endpoint.site)
        start = client.get(UPDATES).context["start"]
        assert [(c.name, c.busy, c.wait, c.installed) for c in start.endpoints] == [
            ("busy", True, "registration", ""),
            ("ep", False, None, "v1.0.0"),
            ("never", False, "registration", ""),
        ]
        page = html(client.get(IMAGES))
        assert '<option value="" selected>Choose an endpoint</option>' in page
        assert 'data-fleet-when="wakeup" hidden' in page

    def test_images_offer_start_only_with_endpoints(self, client, site):
        FirmwareFactory(version="v1.0.0")
        login(client, Role.OPERATOR, site=site)
        assert 'data-fleet-image="v1.0.0"' not in html(client.get(IMAGES))
        EndpointFactory(site=site)
        assert 'data-fleet-image="v1.0.0"' in html(client.get(IMAGES))

    def test_start_returns_to_updates(self, client, endpoint, no_dispatch):
        FirmwareFactory(version="v1.0.0")
        login(client, Role.OPERATOR, site=endpoint.site)
        response = client.post(START, {"endpoint": "ep", "firmware": "v1.0.0", "next": UPDATES})
        assert response.url == UPDATES
        assert FirmwareUpdate.objects.get().endpoint == endpoint

    def test_cancel_from_the_list_returns_to_the_list(self, client, endpoint):
        active = update(endpoint, status=Status.URI_SENT)
        login(client, Role.OPERATOR, site=endpoint.site)
        next_url = f"{UPDATES}?status=active"
        response = client.post(
            reverse("fleet:update-cancel"),
            {"endpoint": "ep", "update": active.pk, "next": next_url},
        )
        assert response.url == next_url
        active.refresh_from_db()
        assert active.status == Status.CANCELLED


def test_rollouts_placeholder(client, site):
    login(client, Role.VIEWER, site=site)
    page = html(client.get(ROLLOUTS))
    assert "Staged rollouts are not available yet" in page
    assert "fnx-tab-soon" in page


def test_failed_upload_refresh_url_targets_get_view(client, endpoint, media):
    superuser(client, endpoint.site)
    response = client.post(UPLOAD, {"version": "", "file": binary()})
    page = html(response)
    assert response.status_code == 400
    assert f'hx-get="{IMAGES}"' in page
    assert f'hx-get="{UPLOAD}"' not in page


def test_firmware_tabs_subscribe_only_to_rendered_topics(client, endpoint):
    login(client, Role.VIEWER, site=endpoint.site)
    sid = endpoint.site.pk
    images_live = client.get(IMAGES).context["live_url"]
    updates_live = client.get(UPDATES).context["live_url"]
    rollouts_live = client.get(ROLLOUTS).context["live_url"]
    assert f"site.{sid}.firmware" in images_live and f"site.{sid}.endpoints" in images_live
    assert f"site.{sid}.data" not in images_live and f"site.{sid}.operations" not in images_live
    assert f"site.{sid}.firmware" in updates_live and f"site.{sid}.endpoints" in updates_live
    assert f"site.{sid}.data" not in updates_live and f"site.{sid}.operations" not in updates_live
    assert f"site.{sid}.firmware" in rollouts_live
    assert f"site.{sid}.endpoints" not in rollouts_live
    assert f"site.{sid}.data" not in rollouts_live


def test_hostile_values_are_escaped(client, endpoint, media):
    image = FirmwareFactory(version=HOSTILE)
    endpoint.endpoint = HOSTILE
    endpoint.firmware_version = HOSTILE
    endpoint.save()
    update(endpoint, firmware=image, status=Status.FAILED, failure_reason=HOSTILE)
    superuser(client, endpoint.site)
    for response in (
        client.get(IMAGES, {"q": HOSTILE}),
        client.get(IMAGES),
        client.get(UPDATES),
        client.get(UPDATES, {"q": HOSTILE, "fw": HOSTILE}),
        client.post(UPLOAD, {"version": HOSTILE, "file": binary()}),
    ):
        assert HOSTILE not in html(response)


class TestImageDownload:
    def test_fleet_viewer_downloads_the_image(self, client, site):
        login(client, Role.VIEWER, site)
        image = FirmwareFactory(version="9.9.9")
        response = client.get(reverse("fleet:firmware-download", args=[image.pk]))
        assert response.status_code == 200
        assert b"".join(response.streaming_content) == b"binary content"
        assert "attachment" in response["Content-Disposition"]
        assert response["Content-Type"] == "application/octet-stream"
        assert response["Cache-Control"] == "private, no-store"

    def test_anonymous_is_redirected_to_login(self, client):
        image = FirmwareFactory()
        response = client.get(reverse("fleet:firmware-download", args=[image.pk]))
        assert response.status_code == 302
        assert "login" in response["Location"]

    def test_member_without_fleet_access_is_forbidden(self, client, site):
        membership = SiteMembershipFactory(site=site, fleet_access=False)
        client.force_login(membership.user)
        image = FirmwareFactory()
        assert client.get(reverse("fleet:firmware-download", args=[image.pk])).status_code == 403

    def test_missing_file_is_404(self, client, site):
        login(client, Role.VIEWER, site)
        image = FirmwareFactory()
        image.binary.delete(save=False)
        assert client.get(reverse("fleet:firmware-download", args=[image.pk])).status_code == 404

    def test_images_link_to_the_download(self, client, site):
        login(client, Role.VIEWER, site)
        image = FirmwareFactory()
        assert reverse("fleet:firmware-download", args=[image.pk]) in html(client.get(IMAGES))
