#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet Overview: summary, widgets, empty state, and the live-update contract (step 3.5)."""

from datetime import timedelta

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
    UserFactory,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    ResourceType,
    SiteMembership,
)
from sensordata.services import Principal

pytestmark = pytest.mark.django_db

OVERVIEW = reverse("fleet:index")


@pytest.fixture
def overview_data(client):
    call_command("load_initial_resource_types")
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
    assert "readings · 4 of 4 registered endpoints reported in the last 24 h" in page
    assert "Online rate" in page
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


def test_overview_marks_trend_view_as_placeholder(client, overview_data):
    response = client.get(OVERVIEW, {"fwview": "trend"})
    page = response.content.decode()

    assert response.status_code == 200
    assert "Firmware version history is not available yet" in page
    assert "Over time" in page
    assert "Soon" in page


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


def test_overview_unassigned_scope_uses_unassigned_label(client):
    call_command("load_initial_resource_types")
    user = UserFactory(is_superuser=True, is_staff=True)
    client.force_login(user)
    EndpointFactory(endpoint="orphan", site=None, firmware_version="v1.0.0")
    session = client.session
    session["current_site_id"] = "unassigned"
    session.save()

    page = client.get(OVERVIEW).content.decode()

    assert "Reported in 3/0/3 by 1 endpoint in endpoints without a site" in page
    assert "Reported in 3/0/3 by 1 endpoint in this site" not in page


def test_operations_health_deduplicates_latest_bad_op_per_endpoint_in_db():
    call_command("load_initial_resource_types")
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


def test_fleet_list_views_subscribe_only_to_rendered_topics(client, overview_data):
    site, _ = overview_data
    ep_live = client.get(reverse("fleet:endpoints")).context["live_url"]
    ops_live = client.get(reverse("fleet:operations")).context["live_url"]
    assert f"site.{site.pk}.endpoints" in ep_live and f"site.{site.pk}.firmware" in ep_live
    assert f"site.{site.pk}.data" not in ep_live and f"site.{site.pk}.operations" not in ep_live
    assert f"site.{site.pk}.operations" in ops_live and f"site.{site.pk}.endpoints" in ops_live
    assert f"site.{site.pk}.data" not in ops_live and f"site.{site.pk}.firmware" not in ops_live
