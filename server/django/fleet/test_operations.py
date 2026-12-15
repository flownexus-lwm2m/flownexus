#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Fleet-wide Operations page (step 3.4)."""

from datetime import UTC, datetime, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from fleet.test_endpoints import HOSTILE, login, resource_types, use_site
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import EndpointOperation, ResourceType, SiteMembership, UserProfile

Role = SiteMembership.Role
Status = EndpointOperation.Status
pytestmark = pytest.mark.django_db
__all__ = ["resource_types"]

URL = reverse("fleet:operations")


def html(response):
    return response.content.decode()


def op(endpoint, status=Status.CONFIRMED, age=None, **fields):
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    operation = EndpointOperationFactory(
        endpoint=endpoint, resource_type=battery, status=status, int_value=1, **fields
    )
    if age is not None:
        EndpointOperation.objects.filter(pk=operation.pk).update(
            timestamp_created=timezone.now() - age
        )
    return operation


@pytest.fixture
def fleet(resource_types):
    site = SiteFactory(name="Depot")
    now = timezone.now()
    alpha = EndpointFactory(
        endpoint="alpha", site=site, last_registration_event_at=now, last_seen_at=now
    )
    beta = EndpointFactory(endpoint="beta", site=site)
    other = EndpointFactory(endpoint="other", site=SiteFactory(name="Elsewhere"))
    return site, alpha, beta, other


def rows(response):
    return [row.operation for row in response.context["ops"].rows]


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
def test_roles_see_the_operations_of_their_site(client, fleet, role):
    site, alpha, beta, other = fleet
    mine = [op(alpha), op(beta)]
    op(other)
    login(client, role, site=site)
    response = client.get(URL)
    assert response.status_code == 200
    assert rows(response) == mine[::-1]
    assert response.context["ops"].endpoint_options == ("alpha", "beta")
    page = html(response)
    assert reverse("fleet:endpoint-tab", args=["alpha", "operations"]) in page
    assert "fnx-site-cell" not in page


def test_member_without_fleet_access_is_forbidden(client):
    membership = SiteMembershipFactory(role=Role.ADMIN, fleet_access=False)
    client.force_login(membership.user)
    assert client.get(URL).status_code == 403


def test_filters(client, fleet):
    site, alpha, beta, _ = fleet
    failed = op(alpha, Status.FAILED)
    queued = op(beta, Status.QUEUED)
    old = op(beta, Status.FAILED, age=timedelta(days=9))
    login(client, Role.VIEWER, site=site)
    assert rows(client.get(URL, {"endpoint": "beta"})) == [queued, old]
    assert rows(client.get(URL, {"endpoint": "other"})) == [queued, failed, old]
    assert rows(client.get(URL, {"status": "failed", "period": "7d"})) == [failed]
    response = client.get(URL, {"endpoint": "beta", "status": "pending"})
    assert rows(response) == [queued]
    assert response.context["ops"].filtered
    assert "endpoint=" not in response.context["ops"].reset_url


def test_tiles_toggle_and_match_their_filters(client, fleet):
    site, alpha, beta, _ = fleet
    op(alpha, Status.QUEUED)
    op(beta, Status.SENDING)
    op(alpha, Status.FAILED)
    op(beta, Status.FAILED, age=timedelta(days=8))
    login(client, Role.VIEWER, site=site)
    pending, failed = client.get(URL).context["tiles"]["items"]
    assert (pending.value, failed.value) == (2, 1)
    assert not pending.pressed
    assert pending.href == f"{URL}?status=pending"
    assert failed.href == f"{URL}?status=failed&period=7d"
    for tile, params in (
        (pending, {"status": "pending"}),
        (failed, {"status": "failed", "period": "7d"}),
    ):
        response = client.get(URL, params)
        assert len(rows(response)) == tile.value
        pressed = response.context["tiles"]["items"][0 if tile is pending else 1]
        assert pressed.pressed
        assert pressed.href == URL
        assert 'aria-current="true"' in html(response)


def test_queued_operations_wait_for_their_endpoint(client, fleet):
    site, alpha, beta, _ = fleet
    op(alpha, Status.QUEUED)
    op(beta, Status.QUEUED)
    login(client, Role.VIEWER, site=site)
    waits = {
        row.operation.endpoint.endpoint: row.wait for row in client.get(URL).context["ops"].rows
    }
    assert waits == {"alpha": None, "beta": "registration"}


def test_all_sites_shows_the_site(client, fleet):
    site, alpha, _, other = fleet
    user = UserFactory()
    for membership_site in (site, other.site):
        SiteMembershipFactory(user=user, site=membership_site)
    client.force_login(user)
    use_site(client, "all")
    op(alpha)
    op(other)
    response = client.get(URL)
    assert len(rows(response)) == 2
    assert "Elsewhere" in html(response)
    assert response.context["ops"].show_site


def test_empty(client, fleet):
    site, *_ = fleet
    login(client, Role.VIEWER, site=site)
    page = html(client.get(URL))
    assert "No operations yet" in page
    assert "No operations match" in html(client.get(URL, {"status": "failed"}))


def test_hostile_values_are_escaped(client, fleet):
    site, alpha, *_ = fleet
    alpha.endpoint = HOSTILE
    alpha.save()
    op(alpha, actor=f"user:{HOSTILE}")
    login(client, Role.VIEWER, site=site)
    for params in ({}, {"q": HOSTILE, "endpoint": HOSTILE}, {"endpoint": HOSTILE}):
        assert HOSTILE not in html(client.get(URL, params))


def test_custom_period_uses_the_day_boundaries_of_the_profile_time_zone(client, fleet):
    site, alpha, _, _ = fleet
    times = {
        "before": datetime(2026, 12, 14, 22, 30, tzinfo=UTC),
        "first": datetime(2026, 12, 14, 23, 30, tzinfo=UTC),
        "last": datetime(2026, 12, 15, 22, 30, tzinfo=UTC),
        "after": datetime(2026, 12, 15, 23, 30, tzinfo=UTC),
    }
    ops = {}
    for key, when in times.items():
        ops[key] = op(alpha)
        EndpointOperation.objects.filter(pk=ops[key].pk).update(timestamp_created=when)
    membership = login(client, Role.VIEWER, site=site)
    UserProfile.objects.create(user=membership.user, time_zone="Europe/Berlin")
    day = {"period": "custom", "from": "2026-12-15T00:00", "to": "2026-12-15T23:59:59"}

    assert rows(client.get(URL, day)) == [ops["last"], ops["first"]]
    utc = rows(client.get(URL, {**day, "tz": "UTC"}))
    assert utc == [ops["after"], ops["last"]]
    response = client.get(URL, day)
    assert 'name="tz" value="Europe/Berlin"' in html(response)
    assert "Europe/Berlin" in html(response)
