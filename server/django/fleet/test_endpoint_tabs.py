#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Endpoint detail tabs LwM2M, Operations, and Firmware, and the update actions (step 3.3b)."""

import re
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import pytest
from django.template import Template
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone

from fleet.lwm2m import CHART_POINTS
from fleet.test_endpoints import HOSTILE, detail, login, no_dispatch, resource_types, use_site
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
from sensordata.models import (
    EndpointOperation,
    FirmwareUpdate,
    Observation,
    Resource,
    ResourceType,
    SiteMembership,
)

Role = SiteMembership.Role
Status = EndpointOperation.Status
pytestmark = pytest.mark.django_db
__all__ = ["no_dispatch", "resource_types"]

WRITE = reverse("fleet:endpoint-write", args=["ep"])
READ = reverse("fleet:endpoint-read", args=["ep"])
EXECUTE = reverse("fleet:endpoint-execute", args=["ep"])
OBSERVE = reverse("fleet:observation-create", args=["ep"])
UNOBSERVE = reverse("fleet:observation-cancel", args=["ep"])
START = reverse("fleet:update-start")
CANCEL = reverse("fleet:update-cancel")
TABS = ("lwm2m", "observations", "operations", "firmware")


def rt(object_id, resource_id):
    return ResourceType.objects.get(object_id=object_id, resource_id=resource_id)


def value(endpoint, object_id, resource_id, **fields):
    return ResourceFactory(endpoint=endpoint, resource_type=rt(object_id, resource_id), **fields)


def html(response):
    return response.content.decode()


@pytest.fixture
def endpoint(resource_types):
    now = timezone.now()
    return EndpointFactory(
        endpoint="ep", site=SiteFactory(), last_registration_event_at=now, last_seen_at=now
    )


@pytest.fixture
def operator(client, endpoint):
    return login(client, Role.OPERATOR, site=endpoint.site).user


def all_sites(client, endpoint, superuser=False):
    if superuser:
        client.force_login(UserFactory(is_superuser=True))
    else:
        user = UserFactory()
        SiteMembershipFactory(user=user, site=endpoint.site, role=Role.OPERATOR)
        SiteMembershipFactory(user=user, role=Role.OPERATOR)
        client.force_login(user)
    use_site(client, "all")


def update(endpoint, firmware=None, status=FirmwareUpdate.Status.PENDING, **fields):
    return FirmwareUpdate.objects.create(
        endpoint=endpoint, firmware=firmware or FirmwareFactory(), status=status, **fields
    )


# --- Access ---


class TestAccess:
    @pytest.mark.parametrize("tab", TABS)
    @pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
    def test_roles_read_the_tabs(self, client, endpoint, tab, role):
        login(client, role, site=endpoint.site)
        response = client.get(detail("ep", tab))
        assert response.status_code == 200
        assert f'href="{detail("ep", tab)}" aria-current="page"' in html(response)

    def test_viewer_sees_no_actions(self, client, endpoint):
        value(endpoint, 3, 9, int_value=50)
        update(endpoint)
        login(client, Role.VIEWER, site=endpoint.site)
        for tab in TABS:
            page = html(client.get(detail("ep", tab)))
            assert "fleet-start-dialog" not in page
            assert "fleet-write-dialog" not in page
            assert "fleet-cancel-dialog" not in page

    def test_operator_sees_actions(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=50)
        value(endpoint, 1, 1, int_value=300)
        FirmwareFactory(version="v2.0.0")
        overview = html(client.get(detail("ep")))
        assert 'data-bs-target="#fleet-start-dialog"' in overview
        lwm2m = html(client.get(detail("ep", "lwm2m")))
        assert 'data-bs-target="#fleet-write-dialog" data-path="/1/0/1"' in lwm2m
        assert 'data-bs-target="#fleet-write-dialog" data-path="/3/0/9"' not in lwm2m
        assert 'data-bs-target="#fleet-exec-dialog" data-path="/3/0/4"' in lwm2m
        assert 'data-bs-target="#fleet-exec-dialog" data-path="/1/0/4"' in lwm2m

    def test_lwm2m_tab_shows_model_metadata(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=95)
        value(endpoint, 3, 7, int_value=3800, resource_instance_id=0)
        value(endpoint, 3303, 5700, float_value=21.5)
        page = html(client.get(detail("ep", "lwm2m")))
        assert '<span class="fnx-raw-name">Device</span>' in page
        assert '<span class="fnx-raw-name">Temperature</span>' in page
        assert ">Battery Level<" in page and "95 %" in page
        assert "Power Source Voltage [0]" in page and "3800 mV" in page
        assert '<span class="fnx-code">/3/0/7/0</span>' in page
        assert 'data-bs-target="#fleet-write-dialog" data-path="/3/0/7/0"' not in page
        overview = html(client.get(detail("ep")))
        assert "Temperature <span" in overview and ">Sensor Value<" in overview

    def test_superuser_and_all_sites(self, client, endpoint):
        all_sites(client, endpoint, superuser=True)
        for tab in TABS:
            page = html(client.get(detail("ep", tab)))
            assert "fleet-start-dialog" not in page
            assert "fleet-write-dialog" not in page
        client.force_login(UserFactory(is_superuser=True))
        use_site(client, endpoint.site.id)
        assert "fleet-start-dialog" in html(client.get(detail("ep", "firmware")))

    @pytest.mark.parametrize("tab", TABS)
    def test_other_site_is_not_found(self, client, endpoint, tab):
        login(client, Role.ADMIN)
        assert client.get(detail("ep", tab)).status_code == 404


# --- LwM2M ---


class TestLwM2MCurrent:
    def test_groups_values_and_executables(self, client, endpoint, operator):
        value(endpoint, 3, 0, str_value="ACME")
        value(endpoint, 5, 3, int_value=0)
        values = client.get(detail("ep", "lwm2m")).context["values"]
        assert [group.path for group in values.groups] == ["/3", "/5"]
        paths = [row.path for row in values.groups[0].instances[0].rows]
        assert paths == ["/3/0/0", "/3/0/4", "/3/0/5", "/3/0/12"]
        assert values.groups[0].instances[0].rows[1].executable

    def test_filter_by_path_prefix_and_name(self, client, endpoint, operator):
        ResourceTypeFactory(object_id=30, resource_id=0, name="other", data_type="STRING")
        value(endpoint, 3, 1, str_value="M1")
        value(endpoint, 3, 13, int_value=1)
        value(endpoint, 30, 0, str_value="x")

        def paths(q):
            values = client.get(detail("ep", "lwm2m"), {"q": q}).context["values"]
            return [r.path for g in values.groups for i in g.instances for r in i.rows]

        assert "/30/0/0" not in paths("/3") and "/3/0/1" in paths("/3")
        assert paths("/3/0/1") == ["/3/0/1"]
        assert paths("model") == ["/3/0/1"]
        page = html(client.get(detail("ep", "lwm2m"), {"q": "nothing"}))
        assert "No resources match" in page and 'value="nothing"' in page

    def test_pending_icon(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=50)
        value(endpoint, 3, 13, int_value=1)
        EndpointOperationFactory(endpoint=endpoint, resource_type=rt(3, 9), status=Status.SENDING)
        EndpointOperationFactory(endpoint=endpoint, resource_type=rt(3, 13), status=Status.FAILED)
        values = client.get(detail("ep", "lwm2m")).context["values"]
        pending = {r.path: r.pending for r in values.groups[0].instances[0].rows}
        assert pending["/3/0/9"].status == Status.SENDING
        assert pending["/3/0/13"] is None
        page = html(client.get(detail("ep", "lwm2m")))
        assert page.count('class="fnx-st-link"') == 1

    def test_firmware_object_has_no_actions(self, client, endpoint, operator):
        value(endpoint, 5, 0, binary_value=b"\x01")
        value(endpoint, 5, 3, int_value=0)
        values = client.get(detail("ep", "lwm2m")).context["values"]
        rows = values.groups[0].instances[0].rows
        assert [r.path for r in rows] == ["/5/0/0", "/5/0/2", "/5/0/3"]
        assert not any(r.actions for r in rows)
        page = html(client.get(detail("ep", "lwm2m")))
        assert 'data-path="/5/0/' not in page
        assert "Open the Firmware tab" in page and f'href="{detail("ep", "firmware")}"' in page

    def test_empty(self, client, endpoint, operator):
        assert "No values yet" in html(client.get(detail("ep", "lwm2m")))


class TestLwM2MHistory:
    def get(self, client, **params):
        return client.get(detail("ep", "lwm2m"), {"view": "history", **params})

    def paths(self, client, **params):
        return [row["path"] for row in self.get(client, **params).context["history"]]

    def test_path_prefix_semantics(self, client, endpoint, operator):
        ResourceTypeFactory(object_id=30, resource_id=0, name="other", data_type="STRING")
        value(endpoint, 3, 1, str_value="M1")
        value(endpoint, 3, 13, int_value=1)
        value(endpoint, 30, 0, str_value="x")
        assert sorted(self.paths(client, path="/3")) == ["/3/0/1", "/3/0/13"]
        assert self.paths(client, path="/3/0/1") == ["/3/0/1"]
        assert len(self.paths(client)) == 3

    def test_overview_link_lands_on_history(self, client, endpoint, operator):
        temp = ResourceTypeFactory(object_id=3303, resource_id=5700, data_type="FLOAT")
        ResourceFactory(endpoint=endpoint, resource_type=temp, float_value=21.5)
        value(endpoint, 3, 9, int_value=50)
        page = html(client.get(detail("ep")))
        assert "lwm2m/?view=history&amp;path=%2F3303%2F0%2F5700" in page
        assert self.paths(client, path="/3303/0/5700") == ["/3303/0/5700"]

    def test_period_and_cursor(self, client, endpoint, operator):
        now = timezone.now()
        value(endpoint, 3, 9, int_value=1, timestamp_created=now - timedelta(days=10))
        for i in range(30):
            value(endpoint, 3, 9, int_value=i, timestamp_created=now - timedelta(minutes=i))
        assert len(self.paths(client, period="7d", limit=100)) == 30
        first = self.get(client)
        assert len(first.context["history"]) == 25
        second = client.get(first.context["page"].next_url)
        assert len(second.context["history"]) == 6

    def test_invalid_path_is_an_inline_error(self, client, endpoint, operator):
        response = self.get(client, path="/x/y")
        assert response.status_code == 200
        assert "Enter an LwM2M path" in html(response)
        assert response.context["history"] == []
        assert response.context["chart"] is None


class TestHistoryChart:
    def get(self, client, **params):
        return client.get(detail("ep", "lwm2m"), {"view": "history", **params})

    def test_numeric_resource_renders_line_chart(self, client, endpoint, operator):
        now = timezone.now()
        for minutes, level in ((30, 80), (20, 55), (10, 61)):
            value(
                endpoint, 3, 9, int_value=level, timestamp_created=now - timedelta(minutes=minutes)
            )
        response = self.get(client, path="/3/0/9")
        chart = response.context["chart"]
        assert (chart.minimum, chart.maximum, chart.latest, chart.count) == ("55", "80", "61", 3)
        assert not chart.step and not chart.downsampled and chart.changes is None
        spec = chart.chart.spec()
        assert (spec["kind"], spec["unit"], spec["band"]) == ("line", "%", None)
        assert [v for v in spec["series"][0]["values"] if v is not None] == [80, 55, 61]
        assert spec["zoom"] == "#lw-history-filter"
        page = html(response)
        assert "data-ui-chart=" in page and 'aria-label="Battery Level from 55 to 80' in page

    def test_boolean_resource_renders_step_chart(self, client, endpoint, operator):
        switch = ResourceTypeFactory(object_id=3342, resource_id=5500, data_type="BOOLEAN")
        now = timezone.now()
        for minutes, state in ((20, 0), (10, 1)):
            ResourceFactory(
                endpoint=endpoint,
                resource_type=switch,
                int_value=state,
                timestamp_created=now - timedelta(minutes=minutes),
            )
        chart = self.get(client, path="/3342/0/5500").context["chart"]
        assert chart.step and chart.changes == 1
        assert (chart.minimum, chart.maximum, chart.latest) == ("false", "true", "true")
        spec = chart.chart.spec()
        assert spec["kind"] == "step" and spec["yLabels"] == {"0": "false", "1": "true"}
        assert "<dt>Changes</dt>" in html(self.get(client, path="/3342/0/5500"))

    def test_single_value_draws_one_point(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=42)
        chart = self.get(client, path="/3/0/9").context["chart"]
        assert chart.minimum == chart.maximum == chart.latest == "42"
        spec = chart.chart.spec()
        assert [v for v in spec["series"][0]["values"] if v is not None] == [42]
        assert spec["decimals"] == 0

    def test_long_series_shows_mean_with_min_max_band(self, client, endpoint, operator):
        now = timezone.now()
        Resource.objects.bulk_create(
            ResourceFactory.build(
                endpoint=endpoint,
                resource_type=ResourceType.objects.get(object_id=3, resource_id=9),
                resource_instance_id=-1,
                int_value=i % 100,
                timestamp_created=now - timedelta(seconds=30 * i),
            )
            for i in range(CHART_POINTS + 50)
        )
        response = self.get(client, path="/3/0/9")
        chart = response.context["chart"]
        assert chart.count == CHART_POINTS + 50 and chart.downsampled
        assert chart.shown <= CHART_POINTS
        low, high = chart.chart.spec()["band"]
        assert min(v for v in low if v is not None) == 0
        assert max(v for v in high if v is not None) == 99
        assert "mean per interval" in html(response)

    def test_zoom_out_widens_custom_period(self, client, endpoint, operator):
        end = timezone.now() - timedelta(days=2)
        start = end - timedelta(hours=1)
        value(endpoint, 3, 9, int_value=1, timestamp_created=end - timedelta(minutes=5))
        value(endpoint, 3, 9, int_value=2)
        response = self.get(
            client,
            path="/3/0/9",
            period="custom",
            **{"from": start.isoformat(), "to": end.isoformat()},
        )
        url = response.context["zoom_out_url"]
        assert "period=custom" in url and "Zoom out" in html(response)
        same = self.get(
            client,
            path="/3/0/9",
            period="custom",
            **{"from": start.isoformat(), "to": start.isoformat()},
        ).context["zoom_out_url"]
        widened = parse_qs(urlsplit(same).query)
        assert widened["from"] != widened["to"]
        assert not self.get(client, path="/3/0/9").context["zoom_out_url"]

    @pytest.mark.parametrize("path", ["", "/3", "/3/0", "/3/0/1"])
    def test_no_chart_for_strings_or_several_resources(self, client, endpoint, operator, path):
        value(endpoint, 3, 1, str_value="M1")
        value(endpoint, 3, 9, int_value=50)
        response = self.get(client, path=path)
        assert response.context["history"]
        assert response.context["chart"] is None
        assert "fnx-history-chart" not in html(response)

    def test_short_period_presets(self, client, endpoint, operator):
        now = timezone.now()
        for minutes in (30, 120, 300):
            value(
                endpoint,
                3,
                9,
                int_value=minutes,
                timestamp_created=now - timedelta(minutes=minutes),
            )
        assert len(self.get(client, path="/3/0/9", period="1h").context["history"]) == 1
        response = self.get(client, path="/3/0/9", period="4h")
        assert len(response.context["history"]) == 2
        assert response.context["chart"].count == 2
        assert '<option value="4h" selected>' in html(response)

    def test_no_chart_without_values_in_period(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=5, timestamp_created=timezone.now() - timedelta(days=10))
        response = self.get(client, path="/3/0/9", period="24h")
        assert response.context["chart"] is None


class TestWriteExecute:
    def test_valid_write(self, client, endpoint, operator, no_dispatch):
        response = client.post(WRITE, {"path": "/1/0/1", "value": "42", "q": "life"})
        assert response.status_code == 302
        assert response.url == detail("ep", "lwm2m") + "?q=life"
        op = EndpointOperation.objects.get()
        assert (op.operation_type, op.int_value, op.created_by) == ("write", 42, operator)
        assert "Write of /1/0/1 queued" in html(client.get(response.url))

    def test_invalid_value_keeps_input(self, client, endpoint, operator):
        value(endpoint, 1, 1, int_value=300)
        value(endpoint, 3, 0, str_value="ACME")
        response = client.post(WRITE, {"path": "/1/0/1", "value": "abc<", "q": "lifetime"})
        page = html(response)
        assert response.status_code == 400
        assert response.context["values"].shown == 1
        assert 'name="q" value="lifetime"' in page
        assert "data-ui-open" in page and 'value="abc&lt;"' in page
        assert "Enter a whole number." in page
        assert not EndpointOperation.objects.exists()

    @pytest.mark.parametrize("path", ["/3/0/4", "/3/0/9"])
    def test_not_writable(self, client, endpoint, operator, path):
        response = client.post(WRITE, {"path": path, "value": "1"})
        assert response.status_code == 400
        assert "This resource cannot be written." in html(response)
        assert not EndpointOperation.objects.exists()

    def test_execute(self, client, endpoint, operator, no_dispatch):
        assert client.post(EXECUTE, {"path": "/3/0/12"}).status_code == 302
        assert EndpointOperation.objects.get().operation_type == "execute"
        response = client.post(EXECUTE, {"path": "/3/0/9"}, follow=True)
        assert "/3/0/9 cannot be executed." in html(response)
        assert EndpointOperation.objects.count() == 1

    def test_viewer_and_all_sites_are_denied(self, client, endpoint):
        login(client, Role.VIEWER, site=endpoint.site)
        assert client.post(WRITE, {"path": "/3/0/9", "value": "1"}).status_code == 403
        assert client.post(EXECUTE, {"path": "/3/0/4"}).status_code == 403
        all_sites(client, endpoint)
        assert client.post(WRITE, {"path": "/3/0/9", "value": "1"}).status_code == 403
        assert client.post(EXECUTE, {"path": "/3/0/4"}).status_code == 403
        assert not EndpointOperation.objects.exists()


class TestRead:
    def buttons(self, page):
        return re.findall(r'form="fleet-read-form" name="path" value="([^"]+)"', page)

    def test_buttons_on_instances_and_readable_resources(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=50)
        value(endpoint, 5, 3, int_value=0)
        page = html(client.get(detail("ep", "lwm2m")))
        assert set(self.buttons(page)) == {"/3/0", "/3/0/9", "/5/0", "/5/0/3"}
        assert "fleet-read-dialog" in page

        value(endpoint, 3, 9, int_value=60, instance_id=1)
        page = html(client.get(detail("ep", "lwm2m"), {"q": "/3"}))
        assert set(self.buttons(page)) == {"/3/0", "/3/0/9", "/3/1", "/3/1/9"}

    def test_resource_instance_reads_its_resource(self, client, endpoint, operator):
        value(endpoint, 3, 9, int_value=50, resource_instance_id=2)
        services.queue_read(services.Principal.for_user(operator), "ep", "/3/0/9")
        response = client.get(detail("ep", "lwm2m"))
        assert self.buttons(html(response)) == ["/3/0", "/3/0/9"]
        (group,) = response.context["values"].groups
        row = next(row for row in group.instances[0].rows if row.path == "/3/0/9/2")
        assert row.pending is not None

    def test_viewer_history_and_empty_tab(self, client, endpoint, operator):
        page = html(client.get(detail("ep", "lwm2m")))
        assert 'data-bs-target="#fleet-read-dialog"' in page
        assert self.buttons(page) == []
        value(endpoint, 3, 9, int_value=50)
        page = html(client.get(detail("ep", "lwm2m"), {"view": "history"}))
        assert 'data-bs-target="#fleet-read-dialog"' not in page
        login(client, Role.VIEWER, site=endpoint.site)
        assert "fleet-read" not in html(client.get(detail("ep", "lwm2m")))

    @pytest.mark.parametrize("path", ["/3/0", "/3/0/9", "/5/0"])
    def test_read_is_queued_and_pending(self, client, endpoint, operator, no_dispatch, path):
        value(endpoint, 3, 9, int_value=50)
        value(endpoint, 5, 3, int_value=0)
        response = client.post(READ, {"path": path, "q": "/3"}, follow=True)
        assert response.redirect_chain == [(f"{detail('ep', 'lwm2m')}?q=%2F3", 302)]
        page = html(response)
        assert f"Read of {path} queued. It is sent to the endpoint now." in page
        operation = EndpointOperation.objects.get()
        assert (operation.operation_type, operation.created_by) == ("read", operator)
        assert page.count('class="fnx-st-link"') == (0 if path == "/5/0" else 1)

        page = html(client.get(detail("ep", "operations"), {"type": "read"}))
        assert path in page and ">Read</span>" in page

    def test_operations_name_the_object_of_an_instance(self, client, endpoint, operator):
        EndpointOperationFactory(
            endpoint=endpoint, resource_type=None, object_id=3, operation_type="read"
        )
        EndpointOperationFactory(
            endpoint=endpoint, resource_type=None, object_id=4711, operation_type="read"
        )
        for url in (detail("ep", "operations"), reverse("fleet:operations")):
            page = html(client.get(url))
            assert f"<td>{rt(3, 9).object_name}</td>" in page
            assert "<td>Object 4711</td>" in page

    @pytest.mark.parametrize("path", ["", "/3", "/3/0/4", "/4711/0"])
    def test_rejected_path_reopens_the_dialog(self, client, endpoint, operator, path):
        response = client.post(READ, {"path": path})
        assert response.status_code == 400
        page = html(response)
        assert re.search(r'id="fleet-read-dialog"[^>]* data-ui-open', page)
        assert f'name="path" value="{path}"' in page
        assert not EndpointOperation.objects.exists()

    def test_viewer_all_sites_and_other_site_are_denied(self, client, endpoint):
        login(client, Role.VIEWER, site=endpoint.site)
        assert client.post(READ, {"path": "/3/0"}).status_code == 403
        all_sites(client, endpoint)
        assert client.post(READ, {"path": "/3/0"}).status_code == 403
        login(client, Role.OPERATOR)
        assert client.post(READ, {"path": "/3/0"}).status_code == 404
        assert not EndpointOperation.objects.exists()


# --- Observations ---


@pytest.fixture
def no_reconcile():
    with mock.patch("sensordata.tasks.reconcile_observations.delay") as delay:
        yield delay


@pytest.mark.usefixtures("no_reconcile")
class TestObservations:
    def test_lists_attributes_status_and_last_notification(self, client, endpoint, operator):
        row = Observation.objects.create(
            endpoint=endpoint, path="/3/0/9", pmax=60, gt=5.5, status="ACTIVE"
        )
        page = html(client.get(detail("ep", "observations")))
        assert "/3/0/9" in page and "pmax=60" in page and "gt=5.5" in page
        assert "No notification yet" in page and f'data-observation="{row.pk}"' in page

        Observation.objects.update(status="FAILED", failure_reason="CoAP 4.05")
        assert "Failed: CoAP 4.05" in html(client.get(detail("ep", "observations")))

    def test_sleeping_endpoint_shows_what_a_pending_row_waits_for(self, client, endpoint, operator):
        Observation.objects.create(endpoint=endpoint, path="/3/0/9")
        endpoint.binding_mode = "UQ"
        endpoint.last_seen_at = endpoint.last_registration_event_at = timezone.now() - timedelta(
            hours=1
        )
        endpoint.save()
        assert "Starts at the next wake-up" in html(client.get(detail("ep", "observations")))

    def test_create_and_cancel(self, client, endpoint, operator):
        response = client.post(OBSERVE, {"path": "/3/0/9", "pmin": "10", "gt": "50", "lt": ""})
        assert response.status_code == 302 and response.url == detail("ep", "observations")
        row = Observation.objects.get()
        assert (row.path, row.pmin, row.pmax, row.gt, row.lt) == ("/3/0/9", 10, None, 50.0, None)
        assert "Observation of /3/0/9 requested." in html(client.get(response.url))

        for _attempt in range(2):
            response = client.post(UNOBSERVE, {"observation": row.pk}, follow=True)
            assert "Observation cancelled." in html(response)
        assert not Observation.objects.exists()

    def test_rejected_input_reopens_the_dialog(self, client, endpoint, operator):
        response = client.post(OBSERVE, {"path": "/3/0", "gt": "abc"})
        page = html(response)
        assert response.status_code == 400
        assert "data-ui-open" in page and 'value="abc"' in page
        assert "Only for a numeric resource." in page
        assert f'hx-get="{detail("ep", "observations")}"' in page
        assert not Observation.objects.exists()

    def test_viewer_all_sites_and_other_site_are_denied(self, client, endpoint):
        row = Observation.objects.create(endpoint=endpoint, path="/3/0/9")
        login(client, Role.VIEWER, site=endpoint.site)
        page = html(client.get(detail("ep", "observations")))
        assert "/3/0/9" in page and "fleet-observe-dialog" not in page
        assert client.post(OBSERVE, {"path": "/3/0"}).status_code == 403
        assert client.post(UNOBSERVE, {"observation": row.pk}).status_code == 403
        all_sites(client, endpoint)
        assert client.post(OBSERVE, {"path": "/3/0"}).status_code == 403
        login(client, Role.OPERATOR)
        assert client.post(UNOBSERVE, {"observation": row.pk}).status_code == 404
        assert Observation.objects.get() == row


# --- Operations ---


class TestOperations:
    @pytest.fixture
    def ops(self, endpoint):
        now = timezone.now()
        made = {}
        for i, status in enumerate(Status):
            op = EndpointOperationFactory(
                endpoint=endpoint,
                resource_type=rt(3, 9),
                status=status,
                int_value=i,
                actor=f"user:{status.lower()}",
            )
            EndpointOperation.objects.filter(pk=op.pk).update(
                timestamp_created=now - timedelta(days=i * 3)
            )
            made[status] = op
        return made

    def ids(self, client, **params):
        response = client.get(detail("ep", "operations"), params)
        return [row.operation.pk for row in response.context["ops"].rows]

    def test_status_filters(self, client, endpoint, operator, ops):
        assert set(self.ids(client, status="pending")) == {
            ops[Status.QUEUED].pk,
            ops[Status.SENDING].pk,
        }
        assert self.ids(client, status="unconfirmed") == [ops[Status.AMBIGUOUS].pk]
        for key, status in (
            ("confirmed", Status.CONFIRMED),
            ("failed", Status.FAILED),
            ("cancelled", Status.CANCELLED),
        ):
            assert self.ids(client, status=key) == [ops[status].pk]
        assert len(self.ids(client, status="bogus")) == len(Status)

    def test_type_filter(self, client, endpoint, operator, ops):
        execute = EndpointOperationFactory(
            endpoint=endpoint, resource_type=rt(3, 4), operation_type="execute"
        )
        assert self.ids(client, type="execute") == [execute.pk]
        fw = update(endpoint, send_uri_operation=ops[Status.CONFIRMED])
        assert fw.send_uri_operation_id and self.ids(client, type="fota") == [
            ops[Status.CONFIRMED].pk
        ]
        page = html(client.get(detail("ep", "operations"), {"type": "execute"}))
        assert ">Execute</span>" in page

    def test_period_and_custom_error(self, client, endpoint, operator, ops):
        assert len(self.ids(client, period="7d")) == 3
        now = timezone.now()
        response = client.get(
            detail("ep", "operations"),
            {"period": "custom", "from": now.isoformat(), "to": (now - timedelta(1)).isoformat()},
        )
        assert response.status_code == 200
        assert "The start must be before the end." in html(response)

    def test_actor_search_and_sort(self, client, endpoint, operator, ops):
        assert self.ids(client, q="FAILED") == [ops[Status.FAILED].pk]
        newest_first = self.ids(client)
        assert newest_first[0] == ops[list(Status)[0]].pk
        assert self.ids(client, sort="created") == newest_first[::-1]

    def test_pending_callout_and_badge(self, client, endpoint, operator, ops):
        page = html(client.get(detail("ep", "operations")))
        assert "?status=pending" in page and "Show pending" in page
        page = html(client.get(detail("ep", "operations"), {"status": "pending"}))
        assert "Show pending" not in page

    def test_empty(self, client, endpoint, operator):
        assert "No operations yet" in html(client.get(detail("ep", "operations")))


# --- Firmware ---


class TestStartUpdate:
    def post(self, client, version, name="ep", **extra):
        return client.post(START, {"endpoint": name, "firmware": version, **extra})

    def test_happy_path_records_actor(self, client, endpoint, operator, no_dispatch):
        FirmwareFactory(version="v2.0.0")
        response = self.post(client, "v2.0.0", next="/fleet/endpoints/ep/")
        assert response.url == "/fleet/endpoints/ep/"
        fw = FirmwareUpdate.objects.get()
        assert fw.created_by == operator
        assert fw.send_uri_operation.actor == f"user:{operator.username}"
        assert fw.send_uri_operation.created_by == operator
        assert "Update of ep to v2.0.0 started." in html(client.get(response.url))

    def test_unsafe_next_falls_back(self, client, endpoint, operator, no_dispatch):
        FirmwareFactory(version="v2.0.0")
        assert self.post(client, "v2.0.0", next="https://evil.example/").url == detail(
            "ep", "firmware"
        )

    def test_busy_endpoint(self, client, endpoint, operator, no_dispatch):
        update(endpoint)
        FirmwareFactory(version="v2.0.0")
        response = self.post(client, "v2.0.0")
        assert "already has an active update" in html(client.get(response.url))
        assert FirmwareUpdate.objects.count() == 1
        page = html(client.get(detail("ep", "firmware")))
        assert "An update is already running" in page
        assert 'data-bs-target="#fleet-start-dialog">' not in page

    def test_deleted_image(self, client, endpoint, operator):
        FirmwareFactory(version="v2.0.0", is_deleted=True)
        response = self.post(client, "v2.0.0")
        assert "is deleted or unknown" in html(client.get(response.url))
        assert not FirmwareUpdate.objects.exists()
        dialog = client.get(detail("ep", "firmware")).context["start"]
        assert dialog.images == []

    def test_images_newest_first_installed_disabled(self, client, endpoint, operator):
        value(endpoint, 3, 3, str_value="v1.10.0")
        for version in ("v1.2.0", "v1.10.0", "v1.9.0"):
            FirmwareFactory(version=version)
        dialog = client.get(detail("ep", "firmware")).context["start"]
        assert [i.version for i in dialog.images] == ["v1.10.0", "v1.9.0", "v1.2.0"]
        assert dialog.images[0].installed and dialog.selected == "v1.9.0"
        page = html(client.get(detail("ep", "firmware")))
        assert '#tabler-refresh"></use></svg>Start update</button>' in page

    def test_viewer_and_all_sites_are_denied(self, client, endpoint):
        FirmwareFactory(version="v2.0.0")
        login(client, Role.VIEWER, site=endpoint.site)
        assert self.post(client, "v2.0.0").status_code == 403
        all_sites(client, endpoint)
        assert self.post(client, "v2.0.0").status_code == 403
        all_sites(client, endpoint, superuser=True)
        assert self.post(client, "v2.0.0").status_code == 403
        assert not FirmwareUpdate.objects.exists()

    def test_other_site_is_not_found(self, client, endpoint):
        FirmwareFactory(version="v2.0.0")
        login(client, Role.OPERATOR)
        assert self.post(client, "v2.0.0").status_code == 404


class TestCancelUpdate:
    def test_cancel_active_records_actor(self, client, endpoint, operator):
        fw = update(endpoint, status=FirmwareUpdate.Status.DOWNLOADING)
        page = html(client.get(detail("ep", "firmware")))
        assert "fleet-cancel-dialog" in page and "Active update" in page
        response = client.post(CANCEL, {"endpoint": "ep", "update": fw.pk})
        fw.refresh_from_db()
        assert fw.status == FirmwareUpdate.Status.CANCELLED
        assert fw.cancelled_by == operator
        assert "cancelled" in html(client.get(response.url))

    def test_update_ending_during_cancel_is_not_reported_as_cancelled(
        self, client, endpoint, operator, monkeypatch
    ):
        fw = update(endpoint, status=FirmwareUpdate.Status.UPDATING)
        cancel = services.cancel_firmware_update

        def ends_first(update, **kwargs):
            FirmwareUpdate.objects.filter(pk=update.pk).update(
                status=FirmwareUpdate.Status.SUCCEEDED
            )
            return cancel(update, **kwargs)

        monkeypatch.setattr(services, "cancel_firmware_update", ends_first)
        response = client.post(CANCEL, {"endpoint": "ep", "update": fw.pk})
        fw.refresh_from_db()
        assert fw.status == FirmwareUpdate.Status.SUCCEEDED and fw.cancelled_by is None
        page = html(client.get(response.url))
        assert "nothing to cancel" in page and "cancelled." not in page

    def test_inactive_is_not_cancelled(self, client, endpoint, operator):
        fw = update(endpoint, status=FirmwareUpdate.Status.SUCCEEDED)
        response = client.post(CANCEL, {"endpoint": "ep", "update": fw.pk})
        fw.refresh_from_db()
        assert fw.status == FirmwareUpdate.Status.SUCCEEDED and fw.cancelled_by is None
        assert "nothing to cancel" in html(client.get(response.url))

    def test_viewer_denied_and_other_endpoint_not_found(self, client, endpoint):
        fw = update(endpoint, status=FirmwareUpdate.Status.DOWNLOADING)
        login(client, Role.VIEWER, site=endpoint.site)
        assert client.post(CANCEL, {"endpoint": "ep", "update": fw.pk}).status_code == 403
        login(client, Role.OPERATOR, site=endpoint.site)
        other = EndpointFactory(endpoint="other", site=endpoint.site)
        response = client.post(CANCEL, {"endpoint": other.endpoint, "update": fw.pk})
        assert response.status_code == 404
        fw.refresh_from_db()
        assert fw.status == FirmwareUpdate.Status.DOWNLOADING


class TestFirmwareTab:
    def test_retry_only_on_newest_failed(self, client, endpoint, operator):
        old = update(endpoint, FirmwareFactory(version="v1.0.0"), FirmwareUpdate.Status.FAILED)
        new = update(endpoint, FirmwareFactory(version="v1.1.0"), FirmwareUpdate.Status.FAILED)
        rows = client.get(detail("ep", "firmware")).context["update_rows"]
        assert [(r.update.pk, r.retry) for r in rows] == [(new.pk, True), (old.pk, False)]
        page = html(client.get(detail("ep", "firmware")))
        assert page.count('data-fleet-image="v1.1.0"') == 2
        assert 'data-fleet-image="v1.0.0"' not in page

        update(endpoint, FirmwareFactory(version="v1.2.0"), FirmwareUpdate.Status.SUCCEEDED)
        rows = client.get(detail("ep", "firmware")).context["update_rows"]
        assert not any(r.retry for r in rows)

    def test_from_version_is_the_version_before_each_update(self, client, endpoint, operator):
        now = timezone.now()

        def report(version, hours_ago):
            value(
                endpoint,
                3,
                3,
                str_value=version,
                timestamp_created=now - timedelta(hours=hours_ago),
            )

        def started(version, hours_ago, status=FirmwareUpdate.Status.SUCCEEDED):
            fw = update(endpoint, FirmwareFactory(version=version), status)
            FirmwareUpdate.objects.filter(pk=fw.pk).update(
                timestamp_created=now - timedelta(hours=hours_ago)
            )
            return fw

        first = started("v1.0.0", 10)
        report("v1.0.0", 8)
        second = started("v1.1.0", 6)
        report("v1.1.0", 4)
        third = started("v1.2.0", 2, FirmwareUpdate.Status.FAILED)
        rows = client.get(detail("ep", "firmware")).context["update_rows"]
        assert {r.update.pk: r.update.from_version for r in rows} == {
            third.pk: "v1.1.0",
            second.pk: "v1.0.0",
            first.pk: None,
        }

    def test_from_version_and_steps(self, client, endpoint, operator):
        value(endpoint, 3, 3, str_value="v1.0.0")
        fw = update(endpoint, status=FirmwareUpdate.Status.DOWNLOADED)
        response = client.get(detail("ep", "firmware"))
        assert response.context["active"].from_version == "v1.0.0"
        assert [s.current for s in response.context["active_timeline"].steps] == [
            False,
            False,
            True,
            False,
            False,
            False,
        ]
        assert fw.firmware.version in html(response)

    def test_failed_update_shows_its_timeline(self, client, endpoint, operator):
        start = timezone.now() - timedelta(hours=1)
        write = EndpointOperationFactory(
            endpoint=endpoint,
            resource_type=rt(5, 1),
            operation_type="write",
            str_value="coap://host/secret.bin",
            status=Status.CONFIRMED,
            last_attempt=start + timedelta(minutes=1),
            timestamp_confirmed=start + timedelta(minutes=2),
        )
        fw = update(
            endpoint,
            status=FirmwareUpdate.Status.FAILED,
            send_uri_operation=write,
            state=1,
            result=5,
            failure_reason="<b>Bad</b> image",
            completed_at=start + timedelta(minutes=5),
        )
        FirmwareUpdate.objects.filter(pk=fw.pk).update(timestamp_created=start)
        for minute, resource, code in ((3, 3, 1), (3, 5, 0), (4, 3, 1), (5, 5, 5)):
            at = start + timedelta(minutes=minute)
            value(endpoint, 5, resource, int_value=code, timestamp_created=at)

        response = client.get(detail("ep", "firmware"))
        row = response.context["update_rows"][0]
        assert [(m.label, m.path, m.detail) for m in row.timeline.messages] == [
            ("Update started", "", "System"),
            ("Write package URI", "5/0/1", "Sent"),
            ("Write package URI", "5/0/1", "Confirmed"),
            ("State", "5/0/3", "Downloading (1)"),
            ("Result", "5/0/5", "Integrity check failure (5)"),
            ("Failed", "", ""),
        ]
        page = html(response)
        assert f'aria-expanded="false" aria-controls="update-{fw.pk}-timeline"' in page
        assert '<div class="fnx-callout-body">&lt;b&gt;Bad&lt;/b&gt; image</div>' in page
        assert '<li class="step-item active fnx-tone-error">' in page
        assert "secret.bin" not in page

    def test_overview_links_land(self, client, endpoint, operator):
        update(endpoint)
        EndpointOperationFactory(endpoint=endpoint, resource_type=rt(3, 9))
        page = html(client.get(detail("ep")))
        assert f'href="{detail("ep", "firmware")}"' in page
        assert f'href="{detail("ep", "operations")}?status=pending"' in page


# --- Review fixes ---


class TestReviewFixes:
    def test_object_5_write_and_execute_are_rejected(self, client, endpoint, operator, no_dispatch):
        response = client.post(WRITE, {"path": "/5/0/1", "value": "coap://evil/fw.bin"})
        assert response.status_code == 400
        assert "Start or cancel an update on the Firmware tab." in html(response)
        response = client.post(EXECUTE, {"path": "/5/0/2"}, follow=True)
        assert "Start or cancel an update on the Firmware tab." in html(response)
        assert not EndpointOperation.objects.exists()

    def test_out_of_range_integer_is_a_validation_error(self, client, endpoint, operator):
        response = client.post(WRITE, {"path": "/1/0/1", "value": str(2**63)})
        assert response.status_code == 400
        assert "Enter a whole number." in html(response)
        assert not EndpointOperation.objects.exists()

    def test_neutral_cancel_trigger_and_callouts(self, client, endpoint, operator):
        page = html(client.get(detail("ep", "firmware")))
        assert "No usable firmware images" in page
        assert "fnx-callout fnx-tone-unknown mb-0" in page and "fnx-tone-warning" not in page
        update(endpoint, status=FirmwareUpdate.Status.DOWNLOADING)
        page = html(client.get(detail("ep", "firmware")))
        assert 'class="btn" data-bs-toggle="modal" data-bs-target="#fleet-cancel-dialog"' in page
        assert "btn-outline-danger" not in page

    def test_installed_image_matches_normalized_version(self, client, endpoint, operator):
        value(endpoint, 3, 3, str_value="V2.0.0_rc1")
        FirmwareFactory(version="v2.0.0-rc1")
        response = client.get(detail("ep", "firmware"))
        dialog = response.context["start"]
        assert dialog.images[0].installed and dialog.selected == ""
        page = html(response)
        assert "Every image is already installed" in page
        assert '#tabler-refresh"></use></svg>Start update</button>' not in page
        assert response.context["newest_installed"]

    def test_overview_history_link_of_resource_instance(self, client, endpoint, operator):
        multi = ResourceTypeFactory(object_id=3303, resource_id=5701, data_type="STRING")
        ResourceFactory(
            endpoint=endpoint, resource_type=multi, resource_instance_id=1, str_value="x"
        )
        page = html(client.get(detail("ep")))
        assert "path=%2F3303%2F0%2F5701%2F1" in page

    def test_from_version_ignores_resource_instances(self, client, endpoint, operator):
        now = timezone.now()
        value(endpoint, 3, 3, str_value="v1.0.0", timestamp_created=now - timedelta(hours=3))
        value(
            endpoint,
            3,
            3,
            str_value="bogus",
            resource_instance_id=0,
            timestamp_created=now - timedelta(hours=2),
        )
        fw = update(endpoint, status=FirmwareUpdate.Status.SUCCEEDED)
        rows = client.get(detail("ep", "firmware")).context["update_rows"]
        assert [(r.update.pk, r.update.from_version) for r in rows] == [(fw.pk, "v1.0.0")]

    def test_operation_filters_include_hook(self, client, endpoint, operator):
        response = client.get(detail("ep", "operations"))
        extra = Template('<select name="endpoint" id="hooked"></select>')
        rendered = render_to_string(
            "fleet/partials/operation_filters.html",
            {"ops": response.context["ops"], "extra_filters_template": extra},
            request=response.wsgi_request,
        )
        assert 'id="hooked"' in rendered
        assert 'id="hooked"' not in html(response)

    def test_failed_write_refresh_url_targets_get_tab(self, client, endpoint, operator):
        response = client.post(WRITE, {"path": "/1/0/1", "value": "bad", "q": "bat"})
        page = html(response)
        assert response.status_code == 400
        assert f'hx-get="{detail("ep", "lwm2m")}?q=bat"' in page
        assert f'hx-get="{WRITE}"' not in page

    def test_tabs_subscribe_only_to_rendered_topics_and_tag_endpoint_id(
        self, client, endpoint, operator
    ):
        sid = endpoint.site.pk
        expected = {
            "overview": {
                f"site.{sid}.{k}" for k in ("endpoints", "data", "operations", "firmware")
            },
            "firmware": {f"site.{sid}.{k}" for k in ("firmware", "endpoints")},
            "operations": {f"site.{sid}.{k}" for k in ("operations", "endpoints")},
            "lwm2m": {f"site.{sid}.{k}" for k in ("data", "operations", "endpoints")},
            "observations": {f"site.{sid}.{k}" for k in ("data", "operations", "endpoints")},
            "config": {f"site.{sid}.{k}" for k in ("endpoints", "firmware")},
        }
        for tab, want in expected.items():
            url = detail("ep") if tab == "overview" else detail("ep", tab)
            response = client.get(url)
            page = html(response)
            assert f'data-ui-live-id="{endpoint.pk}"' in page
            live = response.context["live_url"]
            topics_param = live.split("topics=", 1)[1]
            assert set(topics_param.replace("%2C", ",").split(",")) == want


def test_hostile_values_are_escaped(client, endpoint, operator):
    hostile_rt = ResourceTypeFactory(object_id=40, resource_id=1, name=HOSTILE, data_type="STRING")
    ResourceFactory(endpoint=endpoint, resource_type=hostile_rt, str_value=HOSTILE)
    EndpointOperationFactory(
        endpoint=endpoint, resource_type=hostile_rt, str_value=HOSTILE, actor=f"user:{HOSTILE}"
    )
    update(endpoint, status=FirmwareUpdate.Status.FAILED, failure_reason=HOSTILE)
    Observation.objects.create(
        endpoint=endpoint, path="/40/0/1", status="FAILED", failure_reason=HOSTILE
    )
    for response in (
        client.get(detail("ep", "lwm2m")),
        client.get(detail("ep", "lwm2m"), {"view": "history", "path": HOSTILE}),
        client.get(detail("ep", "operations"), {"q": HOSTILE}),
        client.get(detail("ep", "operations")),
        client.get(detail("ep", "firmware")),
        client.post(WRITE, {"path": HOSTILE, "value": HOSTILE}),
        client.get(detail("ep", "observations")),
        client.post(OBSERVE, {"path": HOSTILE, "gt": HOSTILE}),
    ):
        assert HOSTILE not in html(response)
    assert "&lt;img src=x" in html(client.get(detail("ep", "firmware")))
