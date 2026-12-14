#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from urllib.parse import urlsplit

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from sensordata.factories import EndpointFactory, SiteMembershipFactory, UserFactory
from sensordata.models import EndpointOperation, SiteMembership

expect = pytest.importorskip("playwright.sync_api").expect

pytestmark = pytest.mark.browser

STRICT_CSP = "; ".join(
    [
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self'",
        "img-src 'self' data:",
        "object-src 'none'",
        "base-uri 'self'",
    ]
)


@pytest.fixture
def superuser(transactional_db, login):
    login(UserFactory(is_superuser=True, is_staff=True))


@pytest.fixture
def requested_hosts(page):
    hosts = set()
    page.on("request", lambda request: hosts.add(urlsplit(request.url).netloc))
    return hosts


def _with_strict_csp(route):
    response = route.fetch(max_redirects=0)
    headers = {**response.headers, "content-security-policy": STRICT_CSP}
    route.fulfill(response=response, headers=headers)


@pytest.mark.parametrize("color_scheme", ["light", "dark"])
def test_fleet_placeholder_loads_same_origin(
    page, console_errors, requested_hosts, live_server, superuser, color_scheme
):
    url = f"{live_server.url}{reverse('fleet:index')}"
    page.emulate_media(color_scheme=color_scheme)
    page.route(url, _with_strict_csp)

    page.goto(url)
    page.wait_for_load_state("networkidle")

    expect(page.locator(".page-title")).to_have_text("Overview")
    expect(page.locator("html")).to_have_attribute("data-bs-theme", color_scheme)
    assert page.evaluate("htmx.config.allowEval") is False
    assert page.evaluate("typeof tabler.init") == "function"
    assert requested_hosts == {urlsplit(live_server.url).netloc}
    assert console_errors == []


def test_theme_toggle_persists_and_url_theme_params_are_ignored(
    page, console_errors, live_server, superuser
):
    url = f"{live_server.url}{reverse('fleet:index')}?theme-primary=red&theme-base=slate"
    page.emulate_media(color_scheme="light")
    page.route(f"{live_server.url}{reverse('fleet:index')}*", _with_strict_csp)

    page.goto(url)
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "light")
    assert page.evaluate("document.documentElement.getAttribute('data-bs-theme-primary')") is None
    assert page.evaluate("localStorage.getItem('tabler-theme-primary')") is None

    page.get_by_role("button", name="Open user menu").click()
    page.locator('[data-ui-theme="dark"]').click()
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "dark")
    assert page.evaluate("localStorage.getItem('fnx-theme')") == "dark"

    page.reload()
    expect(page.locator("html")).to_have_attribute("data-bs-theme", "dark")
    assert console_errors == []


@pytest.fixture
def operator_fleet(transactional_db, login):
    call_command("load_initial_resource_types")
    membership = SiteMembershipFactory(role=SiteMembership.Role.OPERATOR, fleet_access=True)
    now = timezone.now()
    for name in ("alpha", "bravo", "charlie"):
        EndpointFactory(
            endpoint=name,
            site=membership.site,
            last_registration_event_at=now,
            last_seen_at=now,
            lifetime=300,
        )
    login(membership.user)
    return membership


def test_endpoint_list_selection_under_strict_csp(
    page, console_errors, live_server, operator_fleet
):
    url = f"{live_server.url}{reverse('fleet:endpoints')}"
    page.route(f"{url}*", _with_strict_csp)

    page.goto(url)

    rows = page.locator("tbody tr.fnx-row-link")
    expect(rows).to_have_count(3)
    selbar = page.locator("[data-ui-selbar]")
    expect(selbar).to_be_hidden()

    page.get_by_role("checkbox", name="Select bravo").check()
    expect(selbar).to_be_visible()
    expect(selbar.locator("[data-ui-selcount]")).to_have_text("1 selected")
    expect(rows.nth(1)).to_have_class("fnx-row-link fnx-selected")
    select_all = page.locator("[data-ui-select-all]")
    assert select_all.evaluate("box => box.indeterminate") is True

    select_all.check()
    expect(selbar.locator("[data-ui-selcount]")).to_have_text("3 selected")
    with page.expect_download() as download:
        selbar.get_by_role("button", name="Export selected").click()
    lines = open(download.value.path(), encoding="utf-8-sig").read().splitlines()
    assert [line.split(",")[0] for line in lines[1:]] == ["alpha", "bravo", "charlie"]

    selbar.get_by_role("button", name="Clear selection").click()
    expect(selbar).to_be_hidden()

    page.get_by_role("link", name="Name").click()
    expect(page).to_have_url(f"{url}?sort=name")
    expect(page.locator("th[aria-sort=ascending]")).to_have_text("Name")

    rows.nth(2).locator("td").nth(4).click()
    expect(page).to_have_url(f"{url}charlie/")
    assert console_errors == []


def test_endpoint_detail_reboot_dialog_under_strict_csp(
    page, console_errors, live_server, operator_fleet, monkeypatch
):
    monkeypatch.setattr("sensordata.tasks.process_pending_operations.delay", lambda *a, **k: None)
    url = f"{live_server.url}{reverse('fleet:endpoint', args=['alpha'])}"
    page.route(f"{live_server.url}/fleet/endpoints/alpha/**", _with_strict_csp)

    page.goto(url)

    expect(page.locator("h1.page-title")).to_have_text("alpha")
    expect(page.locator('.fnx-tabs a[aria-current="page"]')).to_contain_text("Overview")
    page.locator(".fnx-tabs").get_by_role("link", name="Config").click()
    expect(page).to_have_url(f"{url}config/")
    expect(page.locator(".fnx-empty-icon")).to_be_visible()

    page.get_by_role("button", name="Reboot").click()
    dialog = page.get_by_role("dialog", name="Reboot the endpoint?")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Cancel").click()
    expect(dialog).to_be_hidden()
    assert not EndpointOperation.objects.exists()

    page.get_by_role("button", name="Reboot").click()
    dialog.get_by_role("button", name="Reboot").click()
    expect(page).to_have_url(f"{url}config/")
    expect(page.locator("#ui-toasts")).to_contain_text("Reboot of alpha queued.")
    assert EndpointOperation.objects.get().endpoint.endpoint == "alpha"
    assert console_errors == []
