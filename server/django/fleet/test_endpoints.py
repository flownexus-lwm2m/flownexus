#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet Endpoints list, CSV export, and endpoint detail (P-004 step 3.3a)."""

import csv
import io
import re
from datetime import timedelta
from unittest import mock

import pytest
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from fleet.endpoints import endpoint_query
from fleet.views.endpoints import csv_cell
from sensordata import services
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    FirmwareFactory,
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import EndpointOperation, FirmwareUpdate, ResourceType, SiteMembership
from sensordata.services import EndpointQuery, Principal
from sensordata.versions import version_key

Role = SiteMembership.Role
pytestmark = pytest.mark.django_db

LIST = reverse("fleet:endpoints")
EXPORT = reverse("fleet:endpoints-export")
HOSTILE = '<img src=x onerror="alert(1)">'


def detail(name, tab=None):
    if tab is None:
        return reverse("fleet:endpoint", args=[name])
    return reverse("fleet:endpoint-tab", args=[name, tab])


def use_site(client, key):
    session = client.session
    session["current_site_id"] = key
    session.save()


def names(response):
    return [e.endpoint for e in response.context["page"].items]


def login(client, role=Role.VIEWER, site=None):
    membership = SiteMembershipFactory(role=role, site=site or SiteFactory(), fleet_access=True)
    client.force_login(membership.user)
    return membership


def csv_rows(response):
    content = b"".join(response.streaming_content).decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(content)))


@pytest.fixture
def no_dispatch():
    with mock.patch("sensordata.tasks.process_pending_operations.delay") as delay:
        yield delay


@pytest.fixture
def resource_types():
    call_command("sync_lwm2m_models")


def _fleet(now):
    """Endpoints in every fleet state; the name starts with the expected state."""
    reg = now - timedelta(minutes=10)
    return {
        "online-a": dict(lifetime=3600, last_registration_event_at=reg, last_seen_at=reg),
        "online-b": dict(last_registration_event_at=reg, last_seen_at=now),
        "sleeping-a": dict(binding_mode="UQ", lifetime=3600, last_registration_event_at=reg),
        "offline-a": dict(registered=False, last_registration_event_at=reg, last_seen_at=reg),
        "never-a": dict(registered=False),
    }


@pytest.fixture
def site_fleet():
    site = SiteFactory(name="Depot")
    now = timezone.now()
    endpoints = {
        name: EndpointFactory(endpoint=name, site=site, **fields)
        for name, fields in _fleet(now).items()
    }
    return site, endpoints


# --- Access and scope ---


class TestAccess:
    def test_anonymous_redirects_to_login(self, client):
        response = client.get(LIST)
        assert response.status_code == 302
        assert response.url.startswith(reverse("login"))

    def test_member_without_fleet_access_is_forbidden(self, client):
        membership = SiteMembershipFactory(role=Role.ADMIN, fleet_access=False)
        client.force_login(membership.user)
        assert client.get(LIST).status_code == 403
        assert client.get(EXPORT).status_code == 403

    @pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
    def test_roles_see_only_their_site(self, client, role):
        membership = login(client, role)
        EndpointFactory(endpoint="mine", site=membership.site)
        other = EndpointFactory(endpoint="theirs", site=SiteFactory())
        EndpointFactory(endpoint="unassigned")

        response = client.get(LIST)

        assert response.status_code == 200
        assert names(response) == ["mine"]
        assert client.get(detail("mine")).status_code == 200
        assert client.get(detail(other.endpoint)).status_code == 404
        assert client.get(detail("unassigned")).status_code == 404

    def test_other_site_of_the_user_is_out_of_scope(self, client):
        user = UserFactory()
        a, b = SiteFactory(name="A"), SiteFactory(name="B")
        for site in (a, b):
            SiteMembershipFactory(user=user, site=site, fleet_access=True)
        EndpointFactory(endpoint="in-a", site=a)
        EndpointFactory(endpoint="in-b", site=b)
        client.force_login(user)
        use_site(client, a.id)

        assert names(client.get(LIST)) == ["in-a"]
        assert client.get(detail("in-b")).status_code == 404

        use_site(client, "all")
        response = client.get(LIST)
        assert names(response) == ["in-a", "in-b"]
        assert response.context["all_sites"]
        assert 'class="text-truncate-name fnx-site-cell"' in response.content.decode()
        assert client.get(detail("in-b")).status_code == 200

    def test_superuser_unassigned_scope(self, client):
        client.force_login(UserFactory(is_superuser=True))
        EndpointFactory(endpoint="assigned", site=SiteFactory())
        EndpointFactory(endpoint="loose")
        use_site(client, "unassigned")

        assert names(client.get(LIST)) == ["loose"]
        assert client.get(detail("assigned")).status_code == 404
        assert client.get(detail("loose")).status_code == 200

    def test_navigation_marks_endpoints_active_on_detail(self, client):
        membership = login(client)
        EndpointFactory(endpoint="ep", site=membership.site)
        for url in (LIST, detail("ep"), detail("ep", "config")):
            html = client.get(url).content.decode()
            assert re.search(r'class="nav-link active" href="/fleet/endpoints/"', html), url


# --- List: filters, sort, pages ---


class TestEndpointList:
    def test_empty_site_shows_first_use_state(self, client):
        login(client)
        response = client.get(LIST)
        html = response.content.decode()
        assert "No endpoints in this site yet" in html
        assert "fnx-summary" not in html
        assert "Assign endpoints" not in html

    def test_filters(self, client, site_fleet):
        site, endpoints = site_fleet
        for name, version in (("online-a", "v1.0.0"), ("online-b", "v2.0.0")):
            endpoints[name].firmware_version = version
            endpoints[name].firmware_version_key = version_key(version)
            endpoints[name].save()
        FirmwareUpdate.objects.create(
            endpoint=endpoints["offline-a"], firmware=FirmwareFactory(), status="FAILED"
        )
        login(client, site=site)

        assert names(client.get(LIST, {"q": "ONLINE", "sort": "name"})) == ["online-a", "online-b"]
        assert names(client.get(LIST, {"fw": "v2.0.0"})) == ["online-b"]
        assert set(names(client.get(LIST, {"fw": "__none"}))) == {
            "sleeping-a",
            "offline-a",
            "never-a",
        }
        for state in ("online", "sleeping", "offline", "never"):
            found = names(client.get(LIST, {"state": state}))
            assert found and all(n.startswith(state) for n in found), state
        assert names(client.get(LIST, {"state": "anomalies"})) == ["offline-a"]

        response = client.get(LIST, {"fw": "v2.0.0", "state": "online"})
        html = response.content.decode()
        assert 'class="btn btn-link px-2 fnx-filter-reset" href="/fleet/endpoints/"' in html
        assert "1 of 5 endpoints" in html
        assert response.context["firmware_options"] == ["v2.0.0", "v1.0.0", "__none"]
        assert "fnx-filter-reset" not in client.get(LIST).content.decode()

    def test_no_filter_results_show_row_empty_state(self, client, site_fleet):
        login(client, site=site_fleet[0])
        html = client.get(LIST, {"q": "nothing"}).content.decode()
        assert "No endpoints match these filters" in html
        assert 'colspan="5"' in html

    def test_invalid_state_and_sort_are_ignored(self, client, site_fleet):
        login(client, site=site_fleet[0])
        response = client.get(LIST, {"state": "bogus", "sort": "--name"})
        assert response.status_code == 200
        assert response.context["query"] == EndpointQuery(sort="status")
        assert len(names(response)) == 5

    @pytest.mark.parametrize("sort", services.ENDPOINT_SORTS)
    def test_sorts_match_the_service_and_mark_the_header(self, client, sort):
        site = SiteFactory()
        now = timezone.now()
        for i, fields in enumerate(_fleet(now).values()):
            version = f"v1.{i}.0" if i % 2 else ""
            EndpointFactory(
                endpoint=f"ep-{i}",
                site=site,
                firmware_version=version,
                firmware_version_key=version_key(version) if version else "",
                **fields,
            )
        user = login(client, site=site).user
        principal = Principal.for_user(user)
        for value in (sort, f"-{sort}"):
            response = client.get(LIST, {"sort": value})
            listing = services.query_endpoints(principal, EndpointQuery(sort=value))
            expected = [e.endpoint for e in listing.page().items]
            assert names(response) == expected, value
            if sort == "site":
                continue
            header = next(h for h in response.context["headers"] if h.direction)
            assert header.direction == ("descending" if value.startswith("-") else "ascending")
            assert "cursor" not in header.href

    def test_default_sort_is_status(self, client, site_fleet):
        login(client, site=site_fleet[0])
        response = client.get(LIST)
        assert names(response) == ["online-a", "online-b", "sleeping-a", "offline-a", "never-a"]
        assert (
            '<th aria-sort="ascending"><a class="fnx-sort" href="/fleet/endpoints/?sort=-status"'
            in (response.content.decode())
        )

    def test_cursor_pages_and_reset_on_filter_change(self, client):
        site = SiteFactory()
        for i in range(30):
            EndpointFactory(endpoint=f"ep-{i:02}", site=site)
        login(client, site=site)

        first = client.get(LIST, {"sort": "name"})
        assert names(first) == [f"ep-{i:02}" for i in range(25)]
        next_url = first.context["page"].next_url
        assert "cursor=" in next_url and "sort=name" in next_url
        second = client.get(next_url)
        assert names(second) == [f"ep-{i:02}" for i in range(25, 30)]
        assert second.context["page"].next_url is None
        assert names(client.get(second.context["page"].previous_url))[0] == "ep-00"

        cursor = next_url.split("cursor=")[1].split("&")[0]
        filtered = client.get(LIST, {"sort": "name", "cursor": cursor, "state": "online"})
        tiles = filtered.context["tiles"]
        assert all("cursor" not in tile.href for tile in tiles.states)
        assert "cursor" not in filtered.context["reset_url"]
        assert names(client.get(LIST, {"sort": "-name", "cursor": cursor}))[0] == "ep-29"
        assert len(names(client.get(LIST, {"limit": "50"}))) == 30

    def test_counts_match_the_state_filters(self, client, site_fleet):
        site, endpoints = site_fleet
        FirmwareUpdate.objects.create(
            endpoint=endpoints["online-a"], firmware=FirmwareFactory(), status="FAILED"
        )
        EndpointFactory(endpoint="online-elsewhere", site=SiteFactory())
        user = login(client, site=site).user

        response = client.get(LIST)
        counts = response.context["counts"]
        assert (counts.total, counts.online, counts.sleeping, counts.offline) == (5, 2, 1, 1)
        assert (counts.never, counts.anomalies, counts.failed_updates) == (1, 1, 1)
        principal = Principal.for_user(user)
        scope = services.list_endpoints(principal).filter(site=site)
        raw = services.count_endpoints(principal, scope=scope)
        for state in services.STATE_FILTERS:
            listing = services.query_endpoints(principal, EndpointQuery(state=state), scope=scope)
            assert raw[state] == listing.queryset.count(), state
            assert len(names(client.get(LIST, {"state": state}))) == raw[state], state

        html = response.content.decode()
        assert "1 never registered" in html
        assert 'href="/fleet/endpoints/?state=never"' in html
        pressed = client.get(LIST, {"state": "offline"}).context["tiles"]
        offline = next(t for t in pressed.states if t.key == "offline")
        assert offline.pressed and offline.href == "/fleet/endpoints/"

    def test_firmware_and_fota_badges(self, client, site_fleet):
        site, endpoints = site_fleet
        firmware = FirmwareFactory(version="v9.9.9")
        FirmwareUpdate.objects.create(
            endpoint=endpoints["online-a"], firmware=firmware, status="DOWNLOADING"
        )
        FirmwareUpdate.objects.create(
            endpoint=endpoints["sleeping-a"], firmware=firmware, status="PENDING"
        )
        FirmwareUpdate.objects.create(
            endpoint=endpoints["offline-a"],
            firmware=firmware,
            status="FAILED",
            failure_reason="INTEGRITY FAILED",
        )
        login(client, site=site)
        html = client.get(LIST).content.decode()
        assert "Updating → v9.9.9" in html
        assert "Waits for wake-up → v9.9.9" in html
        assert "Update to v9.9.9 failed: INTEGRITY FAILED" in html
        assert "Not reported by the device (3/0/3 is empty)" in html
        assert "Never seen: the endpoint has not registered yet" in html

    @pytest.mark.parametrize(
        ("role", "site_key", "selectable"),
        [(Role.VIEWER, None, False), (Role.OPERATOR, None, True), (Role.OPERATOR, "all", False)],
    )
    def test_selection_only_for_writers_in_a_single_site(self, client, role, site_key, selectable):
        user = UserFactory()
        sites = [SiteFactory(), SiteFactory()]
        for site in sites:
            SiteMembershipFactory(user=user, site=site, role=role, fleet_access=True)
            EndpointFactory(site=site)
        client.force_login(user)
        use_site(client, site_key or sites[0].id)

        html = client.get(LIST).content.decode()

        assert ("data-ui-selection" in html) is selectable
        assert ("data-ui-select-all" in html) is selectable
        assert ('id="ep-export-selected"' in html) is selectable
        assert "Export CSV" in html

    def test_hostile_names_are_escaped(self, client):
        site = SiteFactory(name="<b>site</b>")
        EndpointFactory(endpoint=HOSTILE, site=site, firmware_version="<i>fw</i>")
        login(client, Role.OPERATOR, site=site)

        html = client.get(LIST).content.decode()

        assert HOSTILE not in html
        assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in html
        assert "<i>fw</i>" not in html
        assert "/fleet/endpoints/%3Cimg%20src=x%20onerror=%22alert(1)%22%3E/" in html


# --- CSV export ---


class TestCsvExport:
    def test_viewer_exports_the_filtered_scope(self, client, site_fleet):
        site, _ = site_fleet
        EndpointFactory(endpoint="online-elsewhere", site=SiteFactory())
        login(client, Role.VIEWER, site=site)

        response = client.get(EXPORT, {"state": "online", "sort": "-name"})

        assert response.status_code == 200
        assert response.streaming
        assert response["Content-Type"] == "text/csv; charset=utf-8"
        assert response["Content-Disposition"].startswith('attachment; filename="endpoints-')
        rows = csv_rows(response)
        assert [r["name"] for r in rows] == ["online-b", "online-a"]
        assert rows[0]["site"] == "Depot"
        assert rows[0]["status"] == "online"
        assert list(rows[0]) == [
            "name",
            "site",
            "status",
            "firmware",
            "firmware_update",
            "binding",
            "last_seen",
        ]
        assert len(csv_rows(client.get(EXPORT))) == 5

    def test_selected_rows_stay_in_scope(self, client, site_fleet):
        site, _ = site_fleet
        EndpointFactory(endpoint="foreign", site=SiteFactory())
        login(client, Role.OPERATOR, site=site)

        response = client.post(
            EXPORT, {"endpoint": ["never-a", "online-b", "foreign"], "sort": "name"}
        )

        assert [r["name"] for r in csv_rows(response)] == ["never-a", "online-b"]

    def test_post_needs_csrf_token(self, site_fleet):
        csrf_client = Client(enforce_csrf_checks=True)
        login(csrf_client, Role.OPERATOR, site=site_fleet[0])
        assert csrf_client.post(EXPORT, {"endpoint": ["online-a"]}).status_code == 403

    def test_formula_cells_are_neutralized(self, client):
        site = SiteFactory(name="+SUM(A1)")
        EndpointFactory(endpoint="=HYPERLINK(1)", site=site, firmware_version="@cmd")
        EndpointFactory(endpoint="-2+3", site=site, binding_mode="\tU")
        login(client, site=site)

        rows = {r["name"]: r for r in csv_rows(client.get(EXPORT))}

        assert set(rows) == {"'=HYPERLINK(1)", "'-2+3"}
        assert rows["'=HYPERLINK(1)"]["site"] == "'+SUM(A1)"
        assert rows["'=HYPERLINK(1)"]["firmware"] == "'@cmd"
        assert rows["'-2+3"]["binding"] == "'\tU"
        assert csv_cell("\rx") == "'\rx"
        assert csv_cell("ok=1") == "ok=1"
        assert csv_cell(None) == ""


# --- Endpoint detail ---


class TestEndpointDetail:
    def test_header_breadcrumbs_and_tabs(self, client, site_fleet):
        site, endpoints = site_fleet
        endpoints["online-a"].firmware_version = "v1.2.3"
        endpoints["online-a"].save()
        login(client, site=site)

        response = client.get(detail("online-a"))
        html = response.content.decode()

        assert response.status_code == 200
        assert '<li class="breadcrumb-item"><a href="/fleet/endpoints/">Endpoints</a></li>' in html
        assert "Depot" in html and "v1.2.3" in html
        for tab in (
            "lwm2m",
            "observations",
            "operations",
            "firmware",
            "config",
            "logs",
            "coredumps",
        ):
            assert f'href="{detail("online-a", tab)}"' in html
        assert re.search(r'href="/fleet/endpoints/online-a/" aria-current="page"', html)
        assert html.count('class="fnx-tab-soon"') == 3
        assert client.get("/fleet/endpoints/online-a/bogus/").status_code == 404

    def test_unknown_endpoint_shows_not_found(self, client):
        login(client)
        response = client.get(detail("nope"))
        assert response.status_code == 404
        assert "Endpoint not found" in response.content.decode()

    @pytest.mark.parametrize("tab", ["config", "logs", "coredumps"])
    def test_placeholder_tabs(self, client, site_fleet, tab):
        login(client, site=site_fleet[0])
        response = client.get(detail("online-a", tab))
        html = response.content.decode()
        assert response.status_code == 200
        assert f'href="{detail("online-a", tab)}" aria-current="page"' in html
        assert 'class="fnx-empty-icon"' in html
        assert "Soon</span></p>" in html

    def test_overview_lists_application_objects_only(self, client, resource_types):
        site = SiteFactory()
        now = timezone.now()
        endpoint = EndpointFactory(
            endpoint="ep",
            site=site,
            lifetime=3600,
            binding_mode="UQ",
            last_registration_event_at=now - timedelta(minutes=5),
            last_seen_at=now,
        )

        def value(object_id, resource_id, **fields):
            rt = ResourceType.objects.get(object_id=object_id, resource_id=resource_id)
            ResourceFactory(endpoint=endpoint, resource_type=rt, **fields)

        value(3, 0, str_value="ACME")
        value(3, 3, str_value="v1.0.0")
        value(3, 9, int_value=87)
        ResourceFactory(
            endpoint=endpoint,
            resource_type=ResourceTypeFactory(
                object_id=4,
                resource_id=2,
                name="Radio Signal Strength",
                data_type=ResourceType.INTEGER,
            ),
            int_value=-71,
        )
        value(3303, 5700, float_value=21.5)
        ResourceFactory(
            endpoint=endpoint,
            resource_type=ResourceTypeFactory(object_id=10240, resource_id=0, name="registration"),
            str_value="registered",
        )
        login(client, site=site)

        response = client.get(detail("ep"))
        html = response.content.decode()

        groups = response.context["value_groups"]
        assert [g.path for g in groups] == ["/3303/0"]
        assert [r.path for r in groups[0].rows] == ["/3303/0/5700"]
        assert "21.5" in html
        assert 'href="/fleet/endpoints/ep/lwm2m/?view=history&amp;path=%2F3303%2F0%2F5700"' in html
        assert "ACME" in html and "87 %" in html and "-71 dBm" in html
        assert "UDP, queue mode" in html
        assert "1 h" in html
        assert "registration" not in [r.name for g in groups for r in g.rows]

    @pytest.mark.parametrize(
        ("age", "state", "text"),
        [
            (timedelta(minutes=50), "Online", None),
            (timedelta(seconds=3630), "Online", "within the grace period"),
            (timedelta(minutes=70), "Offline", "Expired"),
        ],
    )
    def test_lifetime_expiry_agrees_with_the_state(self, client, age, state, text):
        site = SiteFactory()
        registered_at = timezone.now() - age
        EndpointFactory(
            endpoint="ep",
            site=site,
            lifetime=3600,
            last_registration_event_at=registered_at,
            last_seen_at=registered_at,
        )
        login(client, site=site)

        response = client.get(detail("ep"))
        html = response.content.decode()

        assert response.context["expires"] == registered_at + timedelta(hours=1)
        assert f"{state}</span>" in html
        assert ("Expired" in html) is (text == "Expired")
        assert ("within the grace period" in html) is (text == "within the grace period")

    def test_overview_callouts(self, client, no_dispatch, resource_types):
        site = SiteFactory()
        endpoint = EndpointFactory(endpoint="ep", site=site, binding_mode="UQ", lifetime=3600)
        endpoint.last_registration_event_at = timezone.now() - timedelta(minutes=10)
        endpoint.save()
        FirmwareUpdate.objects.create(
            endpoint=endpoint,
            firmware=FirmwareFactory(version="v2.0.0"),
            status="FAILED",
            failure_reason="INTEGRITY FAILED",
        )
        for _ in range(2):
            EndpointOperationFactory(endpoint=endpoint, status=EndpointOperation.Status.QUEUED)
        EndpointOperationFactory(endpoint=endpoint, status=EndpointOperation.Status.CONFIRMED)
        never = EndpointFactory(endpoint="new", site=site, registered=False)
        login(client, site=site)

        html = client.get(detail("ep")).content.decode()
        assert "Update to v2.0.0 failed" in html and "INTEGRITY FAILED" in html
        assert "2 operations wait for the next wake-up" in html
        assert 'href="/fleet/endpoints/ep/operations/?status=pending"' in html
        assert '<span class="fnx-tab-count" title="2 pending operations">2</span>' in html
        assert "Not registered yet" not in html

        html = client.get(detail(never.endpoint)).content.decode()
        assert "Not registered yet" in html
        assert "No device information yet" in html
        assert "No application data yet" in html

    def test_hostile_values_are_escaped(self, client, resource_types):
        site = SiteFactory()
        endpoint = EndpointFactory(endpoint=HOSTILE, site=site, binding_mode="<U>")
        rt = ResourceTypeFactory(
            object_id=32769, resource_id=1, name="<b>name</b>", data_type=ResourceType.STRING
        )
        ResourceFactory(endpoint=endpoint, resource_type=rt, str_value="<script>x</script>")
        manufacturer = ResourceType.objects.get(object_id=3, resource_id=0)
        ResourceFactory(endpoint=endpoint, resource_type=manufacturer, str_value="<svg onload=1>")
        login(client, Role.OPERATOR, site=site)

        html = client.get(detail(HOSTILE)).content.decode()

        for raw in (HOSTILE, "<b>name</b>", "<script>x</script>", "<svg onload=1>", "<U>"):
            assert raw not in html
        assert "&lt;script&gt;x&lt;/script&gt;" in html
        assert "&lt;b&gt;name&lt;/b&gt;" in html


class TestReboot:
    def _reboot(self, client, name="ep", **data):
        return client.post(reverse("fleet:endpoint-reboot", args=[name]), data)

    @pytest.fixture
    def endpoint(self, resource_types):
        now = timezone.now()
        return EndpointFactory(
            endpoint="ep", site=SiteFactory(), last_registration_event_at=now, last_seen_at=now
        )

    def test_operator_queues_execute_3_0_4(self, client, endpoint, no_dispatch):
        user = login(client, Role.OPERATOR, site=endpoint.site).user
        html = client.get(detail("ep")).content.decode()
        assert 'data-bs-target="#ep-reboot-dialog"' in html
        assert 'action="/fleet/endpoints/ep/reboot/"' in html

        response = self._reboot(client, tab="config")

        assert response.status_code == 302
        assert response.url == detail("ep", "config")
        operation = EndpointOperation.objects.get()
        assert operation.operation_type == "execute"
        assert (operation.resource_type.object_id, operation.resource_type.resource_id) == (3, 4)
        assert operation.instance_id == 0
        assert operation.created_by == user
        page = client.get(response.url).content.decode()
        assert "Reboot of ep queued. It is sent to the endpoint now." in page

    def test_unknown_tab_redirects_to_overview(self, client, endpoint, no_dispatch):
        login(client, Role.ADMIN, site=endpoint.site)
        assert self._reboot(client, tab="../x").url == detail("ep")

    def test_viewer_is_forbidden_and_sees_no_action(self, client, endpoint):
        login(client, Role.VIEWER, site=endpoint.site)
        assert "ep-reboot-dialog" not in client.get(detail("ep")).content.decode()
        assert self._reboot(client).status_code == 403
        assert not EndpointOperation.objects.exists()

    def test_get_is_not_allowed(self, client, endpoint):
        login(client, Role.OPERATOR, site=endpoint.site)
        assert client.get(reverse("fleet:endpoint-reboot", args=["ep"])).status_code == 405

    def test_all_sites_is_read_only(self, client, endpoint):
        user = UserFactory()
        SiteMembershipFactory(user=user, site=endpoint.site, role=Role.OPERATOR)
        SiteMembershipFactory(user=user, role=Role.OPERATOR)
        client.force_login(user)
        use_site(client, "all")
        assert "ep-reboot-dialog" not in client.get(detail("ep")).content.decode()
        assert self._reboot(client).status_code == 403

        superuser = UserFactory(is_superuser=True)
        client.force_login(superuser)
        use_site(client, "all")
        assert self._reboot(client).status_code == 403
        assert not EndpointOperation.objects.exists()

    def test_superuser_reboots_in_unassigned(self, client, resource_types, no_dispatch):
        EndpointFactory(endpoint="loose")
        client.force_login(UserFactory(is_superuser=True))
        use_site(client, "unassigned")
        assert "ep-reboot-dialog" in client.get(detail("loose")).content.decode()

        assert self._reboot(client, "loose").status_code == 302
        assert EndpointOperation.objects.get().endpoint.endpoint == "loose"

    def test_endpoint_of_another_site_is_not_found(self, client, endpoint):
        login(client, Role.OPERATOR)
        assert self._reboot(client).status_code == 404
        assert not EndpointOperation.objects.exists()

    def test_csrf_is_required(self, endpoint):
        csrf_client = Client(enforce_csrf_checks=True)
        login(csrf_client, Role.OPERATOR, site=endpoint.site)
        assert self._reboot(csrf_client).status_code == 403


def test_endpoint_query_is_lenient():
    assert endpoint_query({"state": "x", "sort": "hw"}) == EndpointQuery(sort="status")
    assert endpoint_query({"q": " a ", "fw": "__none", "sort": "-fw"}) == EndpointQuery(
        q="a", fw="__none", sort="-fw"
    )


class TestTransportSecurity:
    def test_list_marks_unencrypted_and_detail_shows_badge(self, client, resource_types):
        site = SiteFactory()
        login(client, site=site)
        EndpointFactory(endpoint="secure", site=site, transport_security="dtls_x509")
        EndpointFactory(endpoint="legacy", site=site, transport_security="plaintext")
        page = client.get(LIST).content.decode()
        assert ">DTLS</span>" not in page and ">Unencrypted</span>" not in page
        assert page.count('aria-label="Connected over CoAP without encryption') == 1
        assert ">DTLS</span>" in client.get(detail("secure")).content.decode()
        assert ">Unencrypted</span>" in client.get(detail("legacy")).content.decode()

    @pytest.mark.parametrize(
        ("plaintext", "mtls", "expected"),
        [
            (False, True, []),
            (True, True, ["Unencrypted CoAP is enabled."]),
            (False, False, ["The firmware host does not require client certificates."]),
        ],
    )
    def test_security_banner(self, client, settings, plaintext, mtls, expected):
        settings.ALLOW_PLAINTEXT_COAP = plaintext
        settings.FW_REQUIRE_MTLS = mtls
        login(client)
        response = client.get(LIST)
        assert [w["title"] for w in response.context["security_warnings"]] == expected
        assert response.content.decode().count("fnx-sidebar-note") == len(expected)
