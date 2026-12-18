#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet Overview: summary, widgets, empty state, and the live-update contract (step 3.5)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from sensordata import insights
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    FirmwareFactory,
    ResourceFactory,
    SiteFactory,
    SiteMembershipFactory,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    FleetFirmwareSnapshot,
    FleetReachabilitySnapshot,
    ResourceType,
    Site,
    SiteMembership,
)
from sensordata.services import Principal
from sensordata.tasks import snapshot_fleet_state
from ui.charts import epoch

pytestmark = pytest.mark.django_db

OVERVIEW = reverse("fleet:index")


@pytest.fixture
def overview_data(client):
    call_command("sync_lwm2m_models")
    site = SiteFactory(name="Depot")
    membership = SiteMembershipFactory(
        role=SiteMembership.Role.VIEWER, site=site, fleet_access=True
    )
    client.force_login(membership.user)
    now = timezone.now()
    online = EndpointFactory(
        endpoint="online-a",
        site=site,
        firmware_version="v1.2.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=3600,
    )
    EndpointFactory(
        endpoint="online-b",
        site=site,
        firmware_version="v1.2.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=3600,
    )
    EndpointFactory(
        endpoint="old-fw",
        site=site,
        firmware_version="v1.0.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=3600,
    )
    EndpointFactory(
        endpoint="sleeping",
        site=site,
        firmware_version="v0.9.0",
        binding_mode="UQ",
        last_registration_event_at=now,
        last_seen_at=now - timedelta(minutes=5),
        lifetime=3600,
    )
    EndpointFactory(endpoint="never", site=site, registered=False)
    temp = ResourceType.objects.get(object_id=3303, resource_id=5700)
    for endpoint in (online, Endpoint.objects.get(endpoint="old-fw")):
        ResourceFactory(
            endpoint=endpoint,
            resource_type=temp,
            float_value=21.5,
            timestamp_created=now - timedelta(minutes=1),
        )
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    for endpoint, status in (
        (online, EndpointOperation.Status.CONFIRMED),
        (Endpoint.objects.get(endpoint="online-b"), EndpointOperation.Status.FAILED),
        (Endpoint.objects.get(endpoint="old-fw"), EndpointOperation.Status.AMBIGUOUS),
        (Endpoint.objects.get(endpoint="sleeping"), EndpointOperation.Status.QUEUED),
    ):
        EndpointOperationFactory(
            endpoint=endpoint, resource_type=battery, status=status, int_value=1
        )
    next_image = FirmwareFactory(version="v1.3.0")
    current_image = FirmwareFactory(version="v1.2.0")
    FirmwareUpdate.objects.create(
        endpoint=online,
        firmware=next_image,
        status=FirmwareUpdate.Status.DOWNLOADING,
    )
    FirmwareUpdate.objects.create(
        endpoint=Endpoint.objects.get(endpoint="online-b"),
        firmware=current_image,
        status=FirmwareUpdate.Status.SUCCEEDED,
        completed_at=now - timedelta(days=1),
    )
    FirmwareUpdate.objects.create(
        endpoint=Endpoint.objects.get(endpoint="old-fw"),
        firmware=current_image,
        status=FirmwareUpdate.Status.FAILED,
        completed_at=now - timedelta(days=2),
        failure_reason="Integrity check failure",
    )
    return site, online


def test_overview_renders_fleet_health_and_widget_links(client, overview_data):
    site, _ = overview_data

    response = client.get(OVERVIEW)
    page = response.content.decode()

    assert response.status_code == 200
    assert 'id="ov-data"' in page
    assert 'id="ov-asof"' in page
    assert "Firmware versions" in page
    assert "Telemetry activity" in page
    assert "Firmware updates" in page
    assert "Operations health" in page
    assert "values in this range · 4 of 4 registered endpoints reported in the last 24 h" in page
    assert "Online rate" in page
    assert 'data-widget="online"' in page
    assert "Crash rate" in page
    assert "Coredumps" in page
    assert "Fleet metrics" in page
    assert f"{reverse('fleet:endpoints')}?fw=v1.2.0" in page
    assert f"{reverse('fleet:endpoints')}?fw=__none" in page
    assert f"{reverse('fleet:operations')}?status=failed" in page
    assert f"{reverse('fleet:operations')}?status=unconfirmed" in page
    assert f"{reverse('fleet:firmware-updates')}?status=failed" in page
    assert "data-ui-live-target" in page
    assert f"topics=site.{site.pk}.summary" in page
    assert 'hx-select-oob="#ov-asof:outerHTML"' in page


def test_overview_trend_view_without_snapshots_shows_empty_state(client, overview_data):
    response = client.get(OVERVIEW, {"fwview": "trend"})
    page = response.content.decode()

    assert response.status_code == 200
    assert "No firmware history yet" in page
    assert "No samples yet" in page
    assert 'data-widget="online"' in page
    assert "data-ui-chart=" not in page.split('data-widget="telemetry"')[0]


def _snapshot_at(when):
    with patch("sensordata.tasks.timezone.now", return_value=when):
        snapshot_fleet_state()


def test_snapshot_task_stores_counts_per_active_site(overview_data):
    site, online = overview_data
    other = SiteFactory(name="Yard")
    EndpointFactory(endpoint="yard-1", site=other, firmware_version="v2.0.0", registered=False)
    SiteFactory(name="Closed", is_active=False)
    FirmwareUpdate.objects.filter(endpoint__endpoint="old-fw").update(
        timestamp_created=timezone.now() + timedelta(minutes=1)
    )

    stored = snapshot_fleet_state()

    assert stored == Site.objects.filter(is_active=True).count()
    depot = FleetReachabilitySnapshot.objects.get(site=site)
    assert (depot.total, depot.online, depot.sleeping, depot.offline, depot.never) == (
        5,
        4,
        0,
        0,
        1,
    )
    assert depot.anomalies == 1
    yard = FleetReachabilitySnapshot.objects.get(site=other)
    assert (yard.total, yard.never) == (1, 1)
    versions = dict(
        FleetFirmwareSnapshot.objects.filter(site=site).values_list(
            "firmware_version", "endpoint_count"
        )
    )
    assert versions == {"v1.2.0": 2, "v1.0.0": 1, "v0.9.0": 1, "": 1}
    assert not FleetReachabilitySnapshot.objects.filter(site__name="Closed").exists()


def test_online_rate_series_samples_snapshot_runs_in_scope(overview_data):
    site, online = overview_data
    now = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    other = SiteFactory(name="Hidden")
    earlier, later = now - timedelta(hours=2), now - timedelta(hours=1)
    FleetReachabilitySnapshot.objects.create(
        site=site, captured_at=earlier, total=4, online=1, sleeping=1
    )
    FleetReachabilitySnapshot.objects.create(site=site, captured_at=later, total=5, online=4)
    FleetReachabilitySnapshot.objects.create(site=other, captured_at=later, total=100)
    principal = Principal.for_user(SiteMembership.objects.get(site=site).user)

    def series(step):
        return insights.online_rate_series(
            principal,
            scope=Endpoint.objects.filter(site=site),
            start=now - timedelta(hours=24),
            now=now,
            step=step,
        )

    fine = series(timedelta(minutes=15))
    coarse = series(timedelta(days=1))

    assert [(s.at, s.total, s.counts) for s in fine] == [
        (earlier, 4, {"online": 1, "sleeping": 1}),
        (later, 5, {"online": 4, "sleeping": 0}),
    ]
    assert [s.at for s in coarse] == [later]


def test_online_rate_series_handles_zero_endpoints(client, overview_data):
    site, _ = overview_data
    now = timezone.now()
    FleetReachabilitySnapshot.objects.create(site=site, captured_at=now, total=0)

    assert "No samples yet" in client.get(OVERVIEW).content.decode()


def test_firmware_series_sums_sites_per_snapshot_run(overview_data):
    site, _ = overview_data
    second = SiteFactory(name="Second")
    EndpointFactory(endpoint="second-1", site=second, firmware_version="v1.2.0")
    SiteMembershipFactory(
        user=SiteMembership.objects.get(site=site).user,
        site=second,
        role=SiteMembership.Role.VIEWER,
        fleet_access=True,
    )
    now = timezone.now().replace(hour=12, minute=0, second=0, microsecond=0)
    earlier, later = now - timedelta(hours=3), now - timedelta(hours=1)
    rows = (
        (site, earlier, {"v1.0.0": 4}),
        (site, later, {"v1.2.0": 3, "": 1}),
        (second, earlier, {"v1.2.0": 2}),
    )
    for target, when, counts in rows:
        FleetReachabilitySnapshot.objects.create(
            site=target, captured_at=when, total=sum(counts.values())
        )
        for version, count in counts.items():
            FleetFirmwareSnapshot.objects.create(
                site=target, captured_at=when, firmware_version=version, endpoint_count=count
            )
    principal = Principal.for_user(SiteMembership.objects.get(site=site).user)

    def series(scope, step):
        return insights.firmware_version_series(
            principal, scope=scope, start=now - timedelta(hours=24), now=now, step=step
        )

    both = series(Endpoint.objects.filter(site__in=[site, second]), timedelta(minutes=15))
    single = series(Endpoint.objects.filter(site=site), timedelta(minutes=15))
    coarse = series(Endpoint.objects.filter(site=site), timedelta(days=1))

    assert [(s.at, s.counts) for s in both] == [
        (earlier, {"v1.0.0": 4, "v1.2.0": 2}),
        (later, {"v1.2.0": 3, "": 1}),
    ]
    assert [s.counts for s in single] == [{"v1.0.0": 4}, {"v1.2.0": 3, "": 1}]
    assert [s.at for s in coarse] == [later]


def test_series_hide_sites_outside_the_principal(overview_data):
    site, _ = overview_data
    hidden = SiteFactory(name="Hidden")
    EndpointFactory(endpoint="hidden-1", site=hidden)
    now = timezone.now()
    FleetReachabilitySnapshot.objects.create(site=hidden, captured_at=now, total=3, online=3)
    FleetFirmwareSnapshot.objects.create(
        site=hidden, captured_at=now, firmware_version="v9", endpoint_count=3
    )
    principal = Principal.for_user(SiteMembership.objects.get(site=site).user)
    scope = Endpoint.objects.all()

    hour = {"start": now - timedelta(hours=1), "now": now, "step": timedelta(minutes=15)}
    assert insights.online_rate_series(principal, scope=scope, **hour) == []
    assert (
        insights.firmware_version_series(
            principal,
            scope=scope,
            start=now - timedelta(hours=1),
            now=now,
            step=timedelta(minutes=15),
        )
        == []
    )


def test_overview_renders_online_rate_and_firmware_trend(client, overview_data):
    now = timezone.now()
    _snapshot_at(now - timedelta(days=1))
    _snapshot_at(now - timedelta(minutes=30))
    _snapshot_at(now)

    page = client.get(OVERVIEW).content.decode()
    trend = client.get(OVERVIEW, {"fwview": "trend"}).content.decode()
    hour = client.get(OVERVIEW, {"fwview": "trend", "fwrange": "1h", "onrange": "1h"})

    assert "fnx-chart-stack" in page and "--fnx-status-ok-ui" in page
    other_range = client.get(OVERVIEW, {"onrange": "1h", "fwview": "trend"}).content.decode()
    assert "onrange=1h&amp;fwview=trend&amp;fwrange=4h" in other_range
    assert "No samples yet" not in page
    assert "&quot;--fnx-chart-seq-1&quot;" in trend
    assert "&quot;hatch&quot;:true" in trend
    assert 'aria-current="page">24 h<' in trend
    assert 'aria-current="page">1 h<' in hour.content.decode()
    assert hour.content.decode().count("fnx-chart-stack") == 2
    assert f"{reverse('fleet:endpoints')}?fw=v1.2.0" in trend
    assert "No firmware history yet" not in trend


def test_area_chart_ends_at_newest_sample_unless_stale():
    from fleet.overview import Layer, _area_chart

    step = timedelta(minutes=15)
    end = datetime(2026, 1, 1, 12, tzinfo=UTC)
    layers = [Layer(("online",), "Online", "x", "--c")]

    def chart_range(newest):
        sample = insights.Sample(newest, {"online": 1}, 1)
        return _area_chart(layers, [sample], end - step * 8, end, step, "", "k").x_range

    fresh_start, fresh_end = chart_range(end - timedelta(minutes=10))
    assert fresh_end == epoch(end - timedelta(minutes=10))
    assert fresh_end - fresh_start == (step * 8).total_seconds()
    assert chart_range(end - step * 3)[1] == epoch(end)


def test_area_chart_stacks_shares_and_breaks_at_missing_samples():
    from fleet.overview import Layer, _area_chart

    start = timezone.now().replace(microsecond=0)
    step = timedelta(minutes=15)
    samples = [
        insights.Sample(start + step * n, counts, sum(counts.values()))
        for n, counts in ((0, {"v2": 1, "v1": 3}), (1, {"v2": 2, "v1": 2}), (6, {"v2": 4}))
    ]
    layers = [Layer(("v1",), "v1", "x", "--a"), Layer(("v2",), "v2", "x", "--b")]

    chart = _area_chart(layers, samples, start, start + step * 8, step, "aria", "k")

    older, newest = (series.values for series in chart.series)
    assert older[:2] == [75, 50] and newest[:2] == [25, 50]
    assert older[2] is None and newest[2] is None
    assert newest[3:] == [100, 100]


def test_overview_empty_site_shows_first_use_state(client):
    membership = SiteMembershipFactory(role=SiteMembership.Role.VIEWER, fleet_access=True)
    client.force_login(membership.user)

    response = client.get(OVERVIEW)
    page = response.content.decode()

    assert response.status_code == 200
    assert "No endpoints in this site yet" in page
    assert 'id="ov-data"' not in page
    assert "Firmware versions" not in page
    assert 'id="ov-asof"' in page
    assert "data-ui-live-target" in page


def test_overview_escapes_hostile_firmware_and_operation_values(client, overview_data):
    site, online = overview_data
    endpoint = Endpoint.objects.get(endpoint="online-b")
    endpoint.firmware_version = '<script>alert("fw")</script>'
    endpoint.save(update_fields=["firmware_version"])
    operation = EndpointOperation.objects.filter(endpoint=endpoint).first()
    operation.operation_type = '<img src=x onerror="alert(1)">'
    operation.save(update_fields=["operation_type"])

    page = client.get(OVERVIEW).content.decode()

    assert '<script>alert("fw")</script>' not in page
    assert "&lt;script&gt;alert(&quot;fw&quot;)&lt;/script&gt;" in page
    assert '<img src=x onerror="alert(1)">' not in page
    assert "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;" in page


def test_operations_health_deduplicates_latest_bad_op_per_endpoint_in_db():
    call_command("sync_lwm2m_models")
    site = SiteFactory()
    user = SiteMembershipFactory(role=SiteMembership.Role.VIEWER, site=site, fleet_access=True).user
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    now = timezone.now()

    expected_latest = []
    for index in range(4):
        ep = EndpointFactory(endpoint=f"ep-{index}", site=site)
        older = EndpointOperationFactory(
            endpoint=ep,
            resource_type=battery,
            status=EndpointOperation.Status.FAILED,
            int_value=1,
        )
        EndpointOperation.objects.filter(pk=older.pk).update(
            timestamp_created=now - timedelta(hours=10 + index)
        )
        newer = EndpointOperationFactory(
            endpoint=ep,
            resource_type=battery,
            status=EndpointOperation.Status.AMBIGUOUS,
            int_value=2,
        )
        EndpointOperation.objects.filter(pk=newer.pk).update(
            timestamp_created=now - timedelta(hours=index + 1)
        )
        expected_latest.append(newer.pk)

    health = insights.operations_health(
        Principal.for_user(user), scope=Endpoint.objects.filter(site=site), now=now
    )

    assert health.failed == 4
    assert health.unconfirmed == 4
    assert health.bad_endpoints == 4
    assert [op.pk for op in health.affected] == expected_latest[:3]


def test_operations_health_counts_pending_outside_window(client, overview_data):
    site, online = overview_data
    resource_type = ResourceType.objects.get(object_id=3, resource_id=9)
    old = EndpointOperationFactory(
        endpoint=online, resource_type=resource_type, status=EndpointOperation.Status.QUEUED
    )
    created = timezone.now() - timedelta(days=10)
    EndpointOperation.objects.filter(pk=old.pk).update(timestamp_created=created)
    EndpointOperationFactory(
        endpoint=online, resource_type=resource_type, status=EndpointOperation.Status.SENDING
    )

    health = insights.operations_health(
        Principal.for_user(SiteMembership.objects.get(site=site).user),
        scope=Endpoint.objects.filter(site=site),
        now=timezone.now(),
    )
    page = client.get(OVERVIEW).content.decode()

    assert health.pending == 3
    assert health.oldest_pending == created
    assert "3 operations pending" in page
    assert "oldest: " in page
    assert f"{reverse('fleet:operations')}?status=pending" in page


def test_fleet_list_views_subscribe_only_to_rendered_topics(client, overview_data):
    site, _ = overview_data
    ep_live = client.get(reverse("fleet:endpoints")).context["live_url"]
    ops_live = client.get(reverse("fleet:operations")).context["live_url"]
    assert f"site.{site.pk}.endpoints" in ep_live and f"site.{site.pk}.firmware" in ep_live
    assert f"site.{site.pk}.data" not in ep_live and f"site.{site.pk}.operations" not in ep_live
    assert f"site.{site.pk}.operations" in ops_live and f"site.{site.pk}.endpoints" in ops_live
    assert f"site.{site.pk}.data" not in ops_live and f"site.{site.pk}.firmware" not in ops_live
