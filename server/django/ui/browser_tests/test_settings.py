#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Settings and Profile dialogs under strict CSP (P-004 step 3.6)."""

import re

import pytest
from django.urls import reverse

from api.models import ApiToken
from sensordata.factories import EndpointFactory, SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import Endpoint, Site, SiteMembership
from ui.browser_tests.test_fleet import _with_strict_csp

expect = pytest.importorskip("playwright.sync_api").expect

pytestmark = pytest.mark.browser
Role = SiteMembership.Role


BAD_REQUEST = "Failed to load resource: the server responded with a status of 400 (Bad Request)"


@pytest.fixture
def depot(transactional_db):
    return SiteFactory(name="Depot")


def _open(page, live_server, name):
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.route(f"{live_server.url}/account/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse(name)}")
    page.wait_for_load_state("load")


def test_members_and_tokens_dialogs(page, console_errors, live_server, login, depot):
    login(
        SiteMembershipFactory(site=depot, role=Role.ADMIN, user=UserFactory(username="alex")).user
    )
    SiteMembershipFactory(site=depot, role=Role.OPERATOR, user=UserFactory(username="tom"))
    newbie = UserFactory(username="newbie")
    _open(page, live_server, "fleet:settings")

    page.get_by_role("button", name="Change role of tom").click()
    dialog = page.get_by_role("dialog", name="Change membership")
    expect(dialog.get_by_label("Operator")).to_be_checked()
    dialog.get_by_label("Admin").check()
    with page.expect_navigation(wait_until="load"):
        dialog.get_by_role("button", name="Save").click()
    expect(page.locator("#ui-toasts")).to_contain_text("tom in Depot: Admin.")

    page.locator(".fnx-filterbar").get_by_role("button", name="Add member…").click()
    dialog = page.get_by_role("dialog", name="Add member to Depot")
    expect(dialog.get_by_label("Viewer")).to_be_checked()
    dialog.get_by_label("User", exact=True).select_option(value=str(newbie.pk))
    with page.expect_navigation(wait_until="load"):
        dialog.get_by_role("button", name="Add member").click()
    expect(page.locator("#ui-toasts")).to_contain_text("newbie added to Depot as Viewer.")

    with page.expect_navigation(wait_until="load"):
        page.get_by_role("link", name="API tokens").click()
    page.get_by_role("button", name="Create token…").click()
    dialog = page.get_by_role("dialog", name=re.compile("Create API token"))
    expect(dialog.get_by_label("Name")).to_be_focused()
    dialog.get_by_label("Name").fill("CI <b>pipeline</b>")
    dialog.get_by_label("Expires").select_option("")
    expect(dialog).to_contain_text("The token works until someone revokes it.")
    with page.expect_navigation(wait_until="load"):
        dialog.get_by_role("button", name="Create token").click()

    done = page.get_by_role("dialog", name="Token created")
    expect(done).to_be_visible()
    expect(page).to_have_url(re.compile(r"/fleet/settings/tokens/$"))
    raw = done.locator("#st-token-value").input_value()
    assert raw.startswith("fnx_")
    done.locator("#st-token-value").press("Enter")
    expect(done).to_be_visible()
    expect(done.locator("#st-token-value")).to_have_value(raw)
    expect(done.locator("code")).to_contain_text(f"Bearer {raw}")
    expect(done).to_contain_text("Token for CI <b>pipeline</b>")
    done.get_by_role("button", name="Done").click()
    expect(done).to_be_hidden()
    expect(page.locator("#st-token-value")).to_have_value("")

    page.get_by_role("button", name="Revoke token CI <b>pipeline</b>").click()
    revoke = page.get_by_role("dialog", name="Revoke token?")
    expect(revoke).to_contain_text(ApiToken.objects.get().prefix)
    with page.expect_navigation(wait_until="load"):
        revoke.get_by_role("button", name="Revoke token").click()
    expect(page.locator("#ui-toasts")).to_contain_text("revoked")
    assert ApiToken.objects.get().revoked_at is not None
    assert console_errors == []


def test_sites_and_users_dialogs(page, console_errors, live_server, login, depot):
    login(UserFactory(is_superuser=True, username="root"))
    yard = SiteFactory(name="Yard")
    EndpointFactory(endpoint="loose-1")
    EndpointFactory(endpoint="loose-2")
    EndpointFactory(site=yard, endpoint="yard-1")
    _open(page, live_server, "fleet:settings-sites")

    expect(page.locator(".fnx-callout.fnx-tone-warning")).to_contain_text(
        "2 endpoints are in the default site Default"
    )
    page.get_by_role("button", name="Move…").click()
    move = page.locator("#st-move-dialog")
    expect(move).to_be_visible()
    expect(move.get_by_role("heading", name="Move endpoints")).to_be_visible()
    list_ = move.locator("[data-st-move-list]")
    expect(list_.locator("label:visible")).to_have_count(2)
    move.get_by_role("button", name="Move endpoints").click()
    expect(move.locator("[data-st-move-to]")).to_have_class(re.compile("is-invalid"))
    move.get_by_label("From").select_option(label="Yard (1)")
    expect(list_.locator("label:visible")).to_have_text(["yard-1"])
    move.get_by_label("From").select_option(index=0)
    move.get_by_label("To").select_option(label="Depot")
    expect(move).to_contain_text("Members of Depot get access")
    move.get_by_label("Select all shown").check()
    expect(move.locator("[data-st-move-count]")).to_have_text("2 / 2")
    with page.expect_navigation(wait_until="load"):
        move.get_by_role("button", name="Move endpoints").click()
    expect(page.locator("#ui-toasts")).to_contain_text("2 endpoints moved to Depot.")
    assert Endpoint.objects.filter(site=depot).count() == 2

    page.get_by_role("button", name="Create user…").click()
    user = page.get_by_role("dialog", name="Create user")
    expect(user.get_by_label("Role")).to_be_disabled()
    user.get_by_label("Site").select_option(label="Depot")
    expect(user.get_by_label("Role")).to_be_enabled()
    user.get_by_label("Username").fill("new-hire")
    user.get_by_label("Password", exact=True).fill("12345678")
    user.get_by_label("Repeat password").fill("12345678")
    with page.expect_navigation(wait_until="load"):
        user.get_by_role("button", name="Create user").click()
    user = page.get_by_role("dialog", name="Create user")
    expect(user).to_be_visible()
    expect(user).to_contain_text("This password is entirely numeric.")
    expect(user.get_by_label("Repeat password")).to_be_focused()
    expect(page).to_have_url(re.compile(r"/fleet/settings/sites/$"))
    user.get_by_role("button", name="Cancel").click()
    expect(user).to_be_hidden()
    page.get_by_role("button", name="Create user…").click()
    expect(user.get_by_label("Username")).to_have_value("")
    expect(user.locator(".is-invalid")).to_have_count(0)
    assert console_errors == [BAD_REQUEST]


def test_admin_moves_endpoints_from_the_default_site(
    page, console_errors, live_server, login, depot
):
    admin = UserFactory(username="alex")
    SiteMembershipFactory(site=depot, role=Role.ADMIN, user=admin, fleet_access=True)
    SiteMembershipFactory(site=Site.default(), role=Role.ADMIN, user=admin, fleet_access=True)
    EndpointFactory(endpoint="loose-1")
    EndpointFactory(endpoint="loose-2")
    login(admin)
    _open(page, live_server, "fleet:endpoints")
    page.locator("[data-ui-site-switcher] .fnx-site-btn").click()
    with page.expect_navigation(wait_until="load"):
        page.locator(".fnx-site-menu").get_by_role("button", name="Default").click()

    page.get_by_role("checkbox", name="Select loose-1").check()
    page.get_by_role("button", name="Move to site…").click()
    dialog = page.get_by_role("dialog", name="Move endpoints to another site")
    expect(dialog).to_contain_text("Selected endpoints of Default: 1")
    dialog.get_by_label("To").select_option(label="Depot")
    with page.expect_navigation(wait_until="load"):
        dialog.get_by_role("button", name="Move endpoints").click()
    expect(page.locator("#ui-toasts")).to_contain_text("1 endpoint moved to Depot.")
    assert Endpoint.objects.get(endpoint="loose-1").site == depot
    assert Endpoint.objects.get(endpoint="loose-2").site.is_default
    assert console_errors == []


def test_profile_password_and_time_zone(page, console_errors, live_server, login, depot):
    login(SiteMembershipFactory(site=depot, role=Role.VIEWER).user)
    page.context.clear_permissions()
    _open(page, live_server, "account")

    expect(page.locator("[data-ui-tz]")).not_to_have_text("")
    page.get_by_label("Current password").fill("wrong")
    page.get_by_label("New password", exact=True).fill("a-much-better-secret")
    page.get_by_label("Repeat new password").fill("a-much-better-secret")
    with page.expect_navigation(wait_until="load"):
        page.get_by_role("button", name="Change password").click()
    expect(page.get_by_label("Current password")).to_have_class(re.compile("is-invalid"))
    expect(page.get_by_role("table")).to_contain_text("Depot")
    assert console_errors == [BAD_REQUEST]
