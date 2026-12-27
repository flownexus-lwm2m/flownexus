#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Responsive overflow checks of all Fleet pages (P-004 step 3.7)."""

from types import SimpleNamespace

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from api.models import ApiToken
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
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    ResourceType,
    SiteMembership,
    UserProfile,
)
from ui.browser_tests.settle import wait_for_settled
from ui.browser_tests.test_fleet import _with_strict_csp

# Layout checks do not depend on the live refresh after the stream opens
LAYOUT_QUIET_MS = 100

expect = pytest.importorskip("playwright.sync_api").expect

pytestmark = pytest.mark.browser

VIEWPORTS = [
    pytest.param({"width": 1440, "height": 900}, id="desktop-1440x900"),
    pytest.param({"width": 960, "height": 900}, id="half-screen-960x900"),
    pytest.param({"width": 390, "height": 844}, id="mobile-390x844"),
]

PAGES = [
    pytest.param("fleet:index", None, id="overview"),
    pytest.param("fleet:endpoints", None, id="endpoints"),
    pytest.param("fleet:endpoint", ["alpha"], id="endpoint-overview"),
    pytest.param("fleet:endpoint-tab", ["alpha", "firmware"], id="endpoint-firmware"),
    pytest.param("fleet:endpoint-tab", ["alpha", "operations"], id="endpoint-operations"),
    pytest.param("fleet:endpoint-tab", ["alpha", "lwm2m"], id="endpoint-lwm2m"),
    pytest.param("fleet:endpoint-tab", ["alpha", "observations"], id="endpoint-observations"),
    pytest.param("fleet:endpoint-tab", ["alpha", "config"], id="endpoint-config"),
    pytest.param("fleet:firmware", None, id="firmware-images"),
    pytest.param("fleet:firmware-updates", None, id="firmware-updates"),
    pytest.param("fleet:firmware-rollouts", None, id="firmware-rollouts"),
    pytest.param("fleet:operations", None, id="operations"),
    pytest.param("fleet:issues", None, id="issues"),
    pytest.param("fleet:logs", None, id="logs"),
    pytest.param("fleet:settings", None, id="settings-members"),
    pytest.param("fleet:settings-tokens", None, id="settings-tokens"),
    pytest.param("fleet:settings-sites", None, id="settings-sites-users"),
    pytest.param("account", None, id="profile"),
]


@pytest.fixture
def fleet_pages(transactional_db, login, client):
    call_command("sync_lwm2m_models")
    now = timezone.now()
    depot = SiteFactory(
        name="Depot",
        description="Main production depot for the northern region with a long description",
    )
    yard = SiteFactory(name="Yard North", description="Secondary yard")
    admin = UserFactory(username="admin", is_superuser=True, is_staff=True)
    SiteMembershipFactory(user=admin, site=depot, role=SiteMembership.Role.ADMIN, fleet_access=True)
    SiteMembershipFactory(user=admin, site=yard, role=SiteMembership.Role.ADMIN, fleet_access=True)
    SiteMembershipFactory(
        user=UserFactory(username="bob"),
        site=yard,
        role=SiteMembership.Role.VIEWER,
        fleet_access=True,
    )
    alpha = EndpointFactory(
        endpoint="alpha",
        site=depot,
        firmware_version="v1.2.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=300,
    )
    bravo = EndpointFactory(
        endpoint="bravo-with-a-long-name-for-half-screen-layout",
        site=depot,
        firmware_version="v1.0.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=300,
    )
    charlie = EndpointFactory(
        endpoint="charlie",
        site=yard,
        firmware_version="v1.2.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=300,
    )
    EndpointFactory(endpoint="unassigned-1")

    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    text_type = ResourceTypeFactory(
        object_id=19990, resource_id=0, name="status_text", data_type=ResourceType.STRING
    )
    ResourceFactory(endpoint=alpha, resource_type=battery, int_value=80)
    ResourceFactory(endpoint=alpha, resource_type=text_type, str_value="all good")
    EndpointOperationFactory(
        endpoint=alpha,
        resource_type=battery,
        int_value=1,
        status=EndpointOperation.Status.CONFIRMED,
        created_by=admin,
    )
    EndpointOperationFactory(
        endpoint=bravo,
        resource_type=text_type,
        str_value="failed write",
        status=EndpointOperation.Status.FAILED,
        created_by=admin,
    )

    old_image = FirmwareFactory(version="v1.0.0")
    new_image = FirmwareFactory(version="v1.2.0")
    FirmwareUpdate.objects.create(
        endpoint=alpha,
        firmware=new_image,
        status=FirmwareUpdate.Status.SUCCEEDED,
        result=FirmwareUpdate.Result.RESULT_SUCCESS,
        created_by=admin,
    )
    FirmwareUpdate.objects.create(
        endpoint=bravo,
        firmware=new_image,
        status=FirmwareUpdate.Status.FAILED,
        result=FirmwareUpdate.Result.RESULT_UPDATE_FAILED,
        failure_reason="Download failed",
        created_by=admin,
    )
    FirmwareUpdate.objects.create(
        endpoint=charlie,
        firmware=old_image,
        status=FirmwareUpdate.Status.DOWNLOADING,
        state=FirmwareUpdate.State.STATE_DOWNLOADING,
        created_by=admin,
    )

    token = ApiToken(site=depot, name="Deployment pipeline", created_by=admin)
    token.generate_key()
    token.save()

    login(admin)
    session = client.session
    session["current_site_id"] = depot.id
    session.save()
    return SimpleNamespace(alpha=alpha, admin=admin)


@pytest.mark.parametrize("viewport", VIEWPORTS)
@pytest.mark.parametrize(("url_name", "args"), PAGES)
def test_fleet_page_no_horizontal_overflow(
    page, console_errors, live_server, fleet_pages, viewport, url_name, args
):
    page.set_viewport_size(viewport)
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    response = page.goto(f"{live_server.url}{reverse(url_name, args=args)}")
    assert response is not None and response.status < 400
    wait_for_settled(page, quiet_ms=LAYOUT_QUIET_MS)

    overflow = page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          clientWidth: document.documentElement.clientWidth,
        })"""
    )
    assert overflow["scrollWidth"] <= overflow["clientWidth"], (
        f"{url_name} overflows at {viewport}: {overflow['scrollWidth']} > {overflow['clientWidth']}"
    )
    assert console_errors == []


def test_wrapped_filter_bar_keeps_the_action_next_to_the_count(page, live_server, fleet_pages):
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{live_server.url}{reverse('fleet:firmware-updates')}?status=succeeded")
    wait_for_settled(page, quiet_ms=LAYOUT_QUIET_MS)
    count = page.locator(".fnx-filterbar .fnx-result-count").bounding_box()
    action = page.locator(".fnx-filterbar .fnx-export").bounding_box()
    assert action["y"] <= count["y"] < action["y"] + action["height"]
    assert action["x"] > count["x"]


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_operations_endpoint_name_stays_in_its_column(
    page, console_errors, live_server, fleet_pages, viewport
):
    bravo = Endpoint.objects.get(endpoint__startswith="bravo")
    bravo.endpoint = "bravo-" + "x" * 80
    bravo.save(update_fields=["endpoint"])
    page.set_viewport_size(viewport)
    page.goto(f"{live_server.url}{reverse('fleet:operations')}")
    wait_for_settled(page, quiet_ms=LAYOUT_QUIET_MS)
    overlaps = page.evaluate(
        """() => [...document.querySelectorAll('.fnx-ops-table tbody td .fnx-ep-name')]
          .filter((a) =>
            a.getBoundingClientRect().right > a.closest('td').getBoundingClientRect().right + 1)
          .map((a) => a.textContent.trim())"""
    )
    assert overlaps == []
    assert console_errors == []


# Controls cut by their own box (nowrap, not a deliberate ellipsis) or pushed out of the
# viewport; scrolling containers (tables, tabs) are exempt.
CLIPPED_CONTROLS = """() => [...document.querySelectorAll(
    '.btn, .nav-link, .dropdown-item, .form-label, .page-title, th, .badge'
  )].filter((el) => {
    if (!el.offsetParent || el.closest('.table-responsive, .fnx-tabs, .modal, .dropdown-menu')) {
      return false;
    }
    const box = el.getBoundingClientRect();
    const clipped = el.scrollWidth > el.clientWidth + 1
      && getComputedStyle(el).textOverflow !== 'ellipsis';
    return clipped || box.left < -1 || box.right > window.innerWidth + 1;
  })
  .map((el) => el.textContent.trim().slice(0, 60))"""


@pytest.mark.parametrize("viewport", VIEWPORTS)
@pytest.mark.parametrize(("url_name", "args"), PAGES)
def test_fleet_page_in_german_fits(
    page, console_errors, live_server, fleet_pages, viewport, url_name, args
):
    UserProfile.objects.create(user=fleet_pages.admin, language="de")
    page.set_viewport_size(viewport)
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    response = page.goto(f"{live_server.url}{reverse(url_name, args=args)}")
    assert response is not None and response.status < 400
    wait_for_settled(page, quiet_ms=LAYOUT_QUIET_MS)
    expect(page.locator("html")).to_have_attribute("lang", "de")

    overflow = page.evaluate(
        "() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]"
    )
    assert overflow[0] <= overflow[1], f"{url_name} overflows in German at {viewport}"
    assert page.evaluate(CLIPPED_CONTROLS) == []
    assert console_errors == []
