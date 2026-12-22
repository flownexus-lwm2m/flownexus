#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Dark mode persistence and keyboard/focus behavior of Fleet pages (P-004 step 3.7)."""

import re

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    ResourceFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import Endpoint, EndpointOperation, ResourceType, SiteMembership
from ui.browser_tests.settle import wait_for_settled
from ui.browser_tests.test_fleet import _with_strict_csp

expect = pytest.importorskip("playwright.sync_api").expect

pytestmark = pytest.mark.browser


@pytest.fixture
def keyboard_fleet(transactional_db, login):
    call_command("sync_lwm2m_models")
    site = SiteFactory(name="Depot")
    membership = SiteMembershipFactory(site=site, role=SiteMembership.Role.ADMIN, fleet_access=True)
    now = timezone.now()
    for name in ("alpha", "bravo", "charlie"):
        EndpointFactory(
            endpoint=name,
            site=site,
            firmware_version="v1.0.0",
            last_registration_event_at=now,
            last_seen_at=now,
            lifetime=300,
        )
    alpha = Endpoint.objects.get(endpoint="alpha")
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    ResourceFactory(endpoint=alpha, resource_type=battery, int_value=80)
    lifetime = ResourceType.objects.get(object_id=1, resource_id=1)
    ResourceFactory(endpoint=alpha, resource_type=lifetime, int_value=300)
    EndpointOperationFactory(
        endpoint=alpha,
        resource_type=battery,
        int_value=1,
        status=EndpointOperation.Status.CONFIRMED,
        created_by=membership.user,
    )
    SiteMembershipFactory(
        user=UserFactory(username="bob"),
        site=site,
        role=SiteMembership.Role.VIEWER,
        fleet_access=True,
    )
    UserFactory(username="newbie")
    login(membership.user)
    return membership


def _assert_focus_ring(page):
    state = page.evaluate(
        """() => {
          const el = document.activeElement;
          const cs = getComputedStyle(el);
          return {
            focusVisible: el.matches(':focus-visible'),
            outlineStyle: cs.outlineStyle,
            outlineWidth: parseFloat(cs.outlineWidth),
          };
        }"""
    )
    assert state["focusVisible"] is True
    assert state["outlineStyle"] != "none"
    assert state["outlineWidth"] >= 2


def _tab_to(page, selector, text=None, direction="forward", limit=60):
    tab = "Tab" if direction == "forward" else "Shift+Tab"
    for _ in range(limit):
        if page.evaluate(
            """([selector, text]) => {
              const el = document.activeElement;
              return Boolean(
                el && el.matches(selector) && (!text || (el.textContent || '').includes(text))
              );
            }""",
            [selector, text],
        ):
            return
        page.keyboard.press(tab)
    raise AssertionError(f"Could not reach {selector!r} ({text!r}) with {tab}")


@pytest.mark.parametrize(
    ("url_name", "args"),
    [
        ("fleet:endpoints", None),
        ("fleet:endpoint", ["alpha"]),
        ("fleet:firmware", None),
        ("fleet:operations", None),
        ("fleet:settings", None),
        ("account", None),
        ("fleet:issues", None),
        ("fleet:logs", None),
    ],
    ids=[
        "endpoints",
        "endpoint",
        "firmware",
        "operations",
        "settings",
        "profile",
        "issues",
        "logs",
    ],
)
def test_dark_mode_toggle_and_persistence_across_fleet_pages(
    page, console_errors, live_server, keyboard_fleet, url_name, args
):
    page.emulate_media(color_scheme="light")
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse(url_name, args=args)}")

    html = page.locator("html")
    expect(html).to_have_attribute("data-bs-theme", "light")

    page.get_by_role("button", name="Open user menu").click()
    dark = page.locator('button[data-ui-theme="dark"]')
    expect(dark).to_have_attribute("aria-pressed", "false")
    dark.click()
    expect(html).to_have_attribute("data-bs-theme", "dark")
    expect(dark).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("localStorage.getItem('fnx-theme')") == "dark"

    page.reload()
    expect(html).to_have_attribute("data-bs-theme", "dark")
    page.get_by_role("button", name="Open user menu").click()
    expect(page.locator('button[data-ui-theme="dark"]')).to_have_attribute("aria-pressed", "true")
    assert console_errors == []


def test_endpoints_keyboard_sort_selection_and_focus(
    page, console_errors, live_server, keyboard_fleet
):
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:endpoints')}")

    search = page.get_by_role("searchbox", name="Filter by name")
    search.focus()
    search.press("Tab")
    assert page.evaluate("() => document.activeElement.getAttribute('aria-label')") == "Firmware"
    _assert_focus_ring(page)

    _tab_to(page, "a.fnx-sort", text="Name")
    _assert_focus_ring(page)
    page.keyboard.press("Enter")
    expect(page).to_have_url(re.compile(r"sort=name"))
    expect(page.locator("th[aria-sort=ascending]")).to_have_text("Name")
    wait_for_settled(page)

    search = page.get_by_role("searchbox", name="Filter by name")
    search.focus()
    _tab_to(page, "input[data-ui-select]")
    _assert_focus_ring(page)
    page.keyboard.press("Space")

    checkbox = page.locator("input[data-ui-select]").first
    expect(checkbox).to_be_checked()
    selbar = page.locator("[data-ui-selbar]")
    expect(selbar).to_be_visible()
    expect(selbar.locator("[data-ui-selcount]")).to_have_text("1 selected")
    expect(page.locator("tbody tr.fnx-row-link").first).to_have_class("fnx-row-link fnx-selected")

    _tab_to(page, "[data-ui-selclear]", direction="backward")
    _assert_focus_ring(page)
    page.keyboard.press("Enter")
    expect(selbar).to_be_hidden()
    expect(checkbox).not_to_be_checked()
    assert page.evaluate("() => document.activeElement.matches('input[data-ui-select-all]')")
    assert console_errors == []


def test_endpoint_dialogs_keyboard_open_focus_and_escape(
    page, console_errors, live_server, keyboard_fleet
):
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:endpoint', args=['alpha'])}")

    reboot = page.get_by_role("button", name="Reboot")
    reboot.focus()
    reboot.press("Enter")
    dialog = page.get_by_role("dialog", name="Reboot the endpoint?")
    expect(dialog).to_be_visible()
    page.wait_for_function(
        """(sel) => {
          const dialog = document.querySelector(sel);
          return Boolean(dialog && dialog.contains(document.activeElement));
        }""",
        arg="#ep-reboot-dialog",
    )
    page.keyboard.press("Tab")
    assert dialog.evaluate("el => el.contains(document.activeElement)")
    _assert_focus_ring(page)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(reboot).to_be_focused()

    page.goto(f"{live_server.url}{reverse('fleet:endpoint-tab', args=['alpha', 'lwm2m'])}")
    write = page.get_by_role("button", name=re.compile(r"^Write ")).first
    write.focus()
    write.press("Enter")
    write_dialog = page.get_by_role("dialog", name="Write resource")
    expect(write_dialog).to_be_visible()
    value = write_dialog.locator("#fleet-write-value")
    expect(value).to_be_focused()
    _assert_focus_ring(page)
    page.keyboard.press("Escape")
    expect(write_dialog).to_be_hidden()
    expect(write).to_be_focused()
    assert console_errors == []


def test_settings_dialog_keyboard_escape_and_focus_return(
    page, console_errors, live_server, keyboard_fleet
):
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:settings')}")

    trigger = page.get_by_role("button", name="Add member…")
    trigger.focus()
    trigger.press("Enter")
    dialog = page.get_by_role("dialog", name="Add member to Depot")
    expect(dialog).to_be_visible()
    user_select = dialog.get_by_label("User", exact=True)
    expect(user_select).to_be_focused()
    _assert_focus_ring(page)
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_focused()
    assert console_errors == []


def test_operations_status_select_arrow_key_submits_filter(
    page, console_errors, live_server, keyboard_fleet
):
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:operations')}")

    status = page.get_by_label("Status")
    status.focus()
    _assert_focus_ring(page)
    status.press("ArrowDown")
    expect(page).to_have_url(re.compile(r"status=pending"))
    assert console_errors == []
