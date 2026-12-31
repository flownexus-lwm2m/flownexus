#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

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
    Firmware,
    FirmwareUpdate,
    ResourceType,
    SiteMembership,
)
from ui.browser_tests.settle import wait_for_settled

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
    wait_for_settled(page)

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
    call_command("sync_lwm2m_models")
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
    page.wait_for_load_state("load")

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
    page.wait_for_load_state("load")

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


def test_lwm2m_write_dialog_under_strict_csp(
    page, console_errors, live_server, operator_fleet, monkeypatch
):
    monkeypatch.setattr("sensordata.tasks.process_pending_operations.delay", lambda *a, **k: None)
    alpha = Endpoint.objects.get(endpoint="alpha")
    blob = ResourceTypeFactory(object_id=10241, resource_id=1, name="blob", data_type="OPAQUE")
    ResourceFactory(endpoint=alpha, resource_type=blob, binary_value=b"\x01")
    url = f"{live_server.url}{reverse('fleet:endpoint-tab', args=['alpha', 'lwm2m'])}"
    page.route(f"{live_server.url}/fleet/endpoints/alpha/**", _with_strict_csp)

    page.goto(url)
    group = page.locator("tbody[data-ui-collapsible]").first
    toggle = group.locator("[data-ui-collapse]")
    toggle.click()
    expect(group).to_have_class("fnx-raw-obj fnx-collapsed")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.click()

    page.get_by_role("button", name="Write blob (/10241/0/1)").click()
    dialog = page.get_by_role("dialog", name="Write resource")
    expect(dialog).to_be_visible()
    expect(dialog.locator('[data-fleet-text="path"]')).to_have_text("/10241/0/1")
    value = dialog.locator("#fleet-write-value")
    expect(value).to_have_value("01")
    value.fill("zz")
    dialog.get_by_role("button", name="Write").click()

    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Enter pairs of hex digits")
    expect(value).to_have_value("zz")
    assert not EndpointOperation.objects.exists()

    error = dialog.locator("#fleet-write-error")
    expect(error).to_be_visible()
    dialog.get_by_role("button", name="Close").click()
    expect(dialog).to_be_hidden()
    page.get_by_role("button", name="Write blob (/10241/0/1)").click()
    expect(dialog).to_be_visible()
    expect(error).to_be_hidden()
    expect(value).not_to_have_class(re.compile("is-invalid"))

    value.fill("0a0b")
    dialog.get_by_role("button", name="Write").click()
    expect(page).to_have_url(url)
    expect(page.locator("#ui-toasts")).to_contain_text("Write of /10241/0/1 queued.")
    expect(page.locator(".fnx-st-link")).to_have_count(1)
    assert EndpointOperation.objects.get().binary_value == b"\x0a\x0b"
    assert console_errors == [
        "Failed to load resource: the server responded with a status of 400 (Bad Request)"
    ]


def test_lwm2m_read_under_strict_csp(
    page, console_errors, live_server, operator_fleet, monkeypatch
):
    monkeypatch.setattr("sensordata.tasks.process_pending_operations.delay", lambda *a, **k: None)
    alpha = Endpoint.objects.get(endpoint="alpha")
    level = ResourceTypeFactory(object_id=3303, resource_id=5700, name="Sensor Value")
    ResourceFactory(endpoint=alpha, resource_type=level, float_value=21.5)
    url = f"{live_server.url}{reverse('fleet:endpoint-tab', args=['alpha', 'lwm2m'])}"
    page.route(f"{live_server.url}/fleet/endpoints/alpha/**", _with_strict_csp)

    page.goto(url)
    for name, path in (
        ("Read Sensor Value (/3303/0/5700)", "/3303/0/5700"),
        ("Read /3303/0", "/3303/0"),
    ):
        page.get_by_role("button", name=name, exact=True).click()
        expect(page.locator("#ui-toasts")).to_contain_text(f"Read of {path} queued.")
        expect(page).to_have_url(url)
        assert EndpointOperation.objects.latest("pk").target_path == path.strip("/")
    expect(page.locator(".fnx-st-link")).to_have_count(2)

    page.get_by_role("button", name="Read path…").click()
    dialog = page.get_by_role("dialog", name="Read a path")
    path = dialog.get_by_label("Path")
    expect(path).to_be_focused()
    path.fill("/3303")
    dialog.get_by_role("button", name="Read").click()
    expect(dialog).to_be_visible()
    expect(path).to_have_value("/3303")
    expect(dialog.locator("#fleet-read-error")).to_be_visible()
    path.fill("/3303/1")
    path.press("Enter")
    expect(page).to_have_url(url)
    expect(page.locator("#ui-toasts")).to_contain_text("Read of /3303/1 queued.")
    assert EndpointOperation.objects.count() == 3
    assert console_errors == [
        "Failed to load resource: the server responded with a status of 400 (Bad Request)"
    ]


def test_operations_filter_under_strict_csp(page, console_errors, live_server, operator_fleet):
    alpha = Endpoint.objects.get(endpoint="alpha")
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    for status in (EndpointOperation.Status.FAILED, EndpointOperation.Status.CONFIRMED):
        EndpointOperationFactory(endpoint=alpha, resource_type=battery, status=status, int_value=1)
    url = f"{live_server.url}{reverse('fleet:endpoint-tab', args=['alpha', 'operations'])}"
    page.route(f"{live_server.url}/fleet/endpoints/alpha/**", _with_strict_csp)

    page.goto(url)
    rows = page.locator("#ops-list tbody tr")
    expect(rows).to_have_count(2)
    page.get_by_label("Status").select_option("failed")
    expect(page).to_have_url(re.compile(r"status=failed"))
    expect(rows).to_have_count(1)
    expect(rows.first.locator(".fnx-st")).to_have_attribute("title", re.compile("^Failed"))

    page.get_by_role("link", name="Reset filters").click()
    expect(rows).to_have_count(2)
    page.get_by_role("link", name="Created").click()
    expect(page.locator("th[aria-sort=ascending]")).to_have_text("Created")
    assert console_errors == []


def test_start_update_dialog_under_strict_csp(
    page, console_errors, live_server, operator_fleet, monkeypatch
):
    monkeypatch.setattr("sensordata.tasks.process_pending_operations.delay", lambda *a, **k: None)
    for version in ("v1.2.0", "v1.10.0"):
        FirmwareFactory(version=version)
    FirmwareFactory(version="v9.0.0", is_deleted=True)
    url = f"{live_server.url}{reverse('fleet:endpoint-tab', args=['alpha', 'firmware'])}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)

    page.goto(url)
    page.locator(".page-header").get_by_role("button", name="Start update…").click()
    dialog = page.get_by_role("dialog", name="Start firmware update")
    expect(dialog).to_be_visible()
    image = dialog.get_by_label("Firmware image")
    expect(image).to_have_value("v1.10.0")
    expect(image.locator("option")).to_have_text(["v1.10.0", "v1.2.0"])
    image.select_option("v1.2.0")
    dialog.get_by_role("button", name="Start update").click()

    expect(page).to_have_url(url)
    expect(page.locator("#ui-toasts")).to_contain_text("Update of alpha to v1.2.0 started.")
    page.wait_for_load_state("load")
    header = page.locator(".page-header")
    expect(header.get_by_role("button", name="Start update…")).to_have_count(0)
    update = FirmwareUpdate.objects.get()
    assert update.created_by == operator_fleet.user

    page.get_by_role("button", name="Cancel update…").click()
    page.get_by_role("dialog", name="Cancel the update?").get_by_role(
        "button", name="Cancel update"
    ).click()
    expect(page.locator("#ui-toasts")).to_contain_text("Update of alpha to v1.2.0 cancelled.")
    update.refresh_from_db()
    assert update.status == FirmwareUpdate.Status.CANCELLED
    assert console_errors == []


def test_custom_period_apply_under_strict_csp(page, console_errors, live_server, operator_fleet):
    alpha = Endpoint.objects.get(endpoint="alpha")
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    now = timezone.now()
    for days in (1, 10):
        op = EndpointOperationFactory(endpoint=alpha, resource_type=battery, int_value=days)
        EndpointOperation.objects.filter(pk=op.pk).update(
            timestamp_created=now - timedelta(days=days)
        )
        ResourceFactory(
            endpoint=alpha,
            resource_type=battery,
            int_value=days,
            timestamp_created=now - timedelta(days=days),
        )
    since = (now - timedelta(days=5)).astimezone().strftime("%Y-%m-%dT%H:%M:%S")
    page.route(f"{live_server.url}/fleet/endpoints/alpha/**", _with_strict_csp)
    base = f"{live_server.url}/fleet/endpoints/alpha"

    for path, rows in (
        ("operations/", "#ops-list tbody tr"),
        ("lwm2m/?view=history", ".fnx-raw-table tbody tr"),
    ):
        page.goto(f"{base}/{path}")
        expect(page.locator(rows)).to_have_count(2)
        apply = page.get_by_role("button", name="Apply")
        expect(apply).to_be_hidden()
        page.get_by_label("Period").select_option("custom")
        expect(apply).to_be_visible()
        page.get_by_label("From").fill(since)
        apply.click()
        expect(page).to_have_url(re.compile(r"period=custom&from=[^&]+"))
        expect(page.locator(rows)).to_have_count(1)
        expect(page.get_by_label("From")).to_have_value(since)
    assert console_errors == []


@pytest.fixture
def firmware_admin(transactional_db, login):
    call_command("sync_lwm2m_models")
    membership = SiteMembershipFactory(
        user=UserFactory(is_superuser=True, is_staff=True), fleet_access=True
    )
    login(membership.user)
    return membership


def test_firmware_image_dialogs_under_strict_csp(
    page, console_errors, live_server, firmware_admin, settings, tmp_path
):
    settings.MEDIA_ROOT = tmp_path
    busy = FirmwareFactory(version="v1.0.0")
    FirmwareFactory(version="v0.9.0")
    FirmwareUpdate.objects.create(
        endpoint=EndpointFactory(endpoint="busy", site=SiteFactory(name="Yard")),
        firmware=busy,
        status=FirmwareUpdate.Status.DOWNLOADING,
    )
    url = f"{live_server.url}{reverse('fleet:firmware')}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(url)

    page.locator(".fnx-filterbar").get_by_role("button", name="Upload image…").click()
    upload = page.get_by_role("dialog", name="Upload firmware image")
    expect(upload.get_by_label("Version")).to_be_focused()
    upload.get_by_label("Version").fill("v2.0.0")
    upload.get_by_label("File").set_input_files(
        files=[
            {
                "name": "big.bin",
                "mimeType": "application/octet-stream",
                "buffer": b"x" * (1024 * 1024 + 1),
            }
        ]
    )
    expect(upload).to_contain_text("The file is larger than 1 MB.")
    upload.get_by_role("button", name="Upload").click()
    expect(upload).to_be_visible()
    upload.get_by_role("button", name="Cancel").click()
    expect(upload).to_be_hidden()
    page.locator(".fnx-filterbar").get_by_role("button", name="Upload image…").click()
    expect(upload.get_by_label("Version")).to_have_value("")
    expect(upload.locator(".is-invalid")).to_have_count(0)
    upload.get_by_label("Version").fill("v2.0.0")
    upload.get_by_label("File").set_input_files(
        files=[{"name": "app.bin", "mimeType": "application/octet-stream", "buffer": b"x" * 8}]
    )
    upload.get_by_role("button", name="Upload").click()
    expect(page.locator("#ui-toasts")).to_contain_text("Image v2.0.0 uploaded.")
    page.wait_for_load_state("load")

    page.get_by_role("button", name="Delete image v1.0.0").click()
    delete = page.get_by_role("dialog", name="Delete image v1.0.0?")
    expect(delete).to_contain_text("An active update uses v1.0.0")
    expect(delete.locator(".modal-footer").get_by_role("button", name="Close")).to_be_visible()
    expect(delete.get_by_role("button", name="View active updates in all sites")).to_be_visible()
    expect(delete.get_by_role("button", name="Delete image")).to_be_hidden()
    delete.get_by_role("button", name="View active updates in all sites").click()
    expect(page).to_have_url(re.compile(r"/fleet/firmware/updates/\?status=active&fw=v1\.0\.0$"))
    expect(page.locator("#update-list .fnx-raw-objrow")).to_contain_text("busy")
    page.goto(url)
    page.wait_for_load_state("load")

    page.get_by_role("button", name="Delete image v0.9.0").click()
    delete = page.get_by_role("dialog", name="Delete image v0.9.0?")
    delete.get_by_role("button", name="Delete image").click()
    expect(page.locator("#ui-toasts")).to_contain_text("Image v0.9.0 deleted.")
    expect(page.get_by_role("button", name="Delete image v0.9.0")).to_have_count(0)
    page.wait_for_load_state("load")

    page.get_by_label("Show deleted").check()
    expect(page).to_have_url(re.compile(r"deleted=1"))
    page.wait_for_load_state("load")
    page.get_by_role("button", name="Restore image v0.9.0").click()
    expect(page.locator("#ui-toasts")).to_contain_text("Image v0.9.0 restored.")
    assert console_errors == []


def test_firmware_updates_start_and_cancel_under_strict_csp(
    page, console_errors, live_server, operator_fleet, monkeypatch
):
    monkeypatch.setattr("sensordata.tasks.process_pending_operations.delay", lambda *a, **k: None)
    for version in ("v1.2.0", "v1.10.0"):
        FirmwareFactory(version=version)
    Endpoint.objects.filter(endpoint="alpha").update(firmware_version="v1.10.0")
    url = f"{live_server.url}{reverse('fleet:firmware-updates')}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(url)

    page.locator(".fnx-filterbar").get_by_role("button", name="Start update…").click()
    dialog = page.get_by_role("dialog", name="Start firmware update")
    endpoint = dialog.get_by_label("Endpoint")
    expect(endpoint).to_be_focused()
    dialog.get_by_role("button", name="Start update").click()
    expect(dialog).to_be_visible()
    endpoint.select_option("alpha")
    image = dialog.get_by_label("Firmware image")
    expect(image.locator("option[value='v1.10.0']")).to_be_disabled()
    expect(image).to_have_value("v1.2.0")
    dialog.get_by_role("button", name="Start update").click()

    expect(page).to_have_url(url)
    expect(page.locator("#ui-toasts")).to_contain_text("Update of alpha to v1.2.0 started.")
    page.wait_for_load_state("load")
    page.get_by_role("button", name="Cancel update of alpha to v1.2.0").click()
    cancel = page.get_by_role("dialog", name="Cancel the update?")
    expect(cancel).to_contain_text("alpha")
    cancel.get_by_role("button", name="Cancel update").click()
    expect(page.locator("#ui-toasts")).to_contain_text("Update of alpha to v1.2.0 cancelled.")
    assert FirmwareUpdate.objects.get().status == FirmwareUpdate.Status.CANCELLED

    Firmware.objects.filter(version="v1.2.0").update(is_deleted=True)
    page.goto(url)
    page.wait_for_load_state("load")
    page.locator(".fnx-filterbar").get_by_role("button", name="Start update…").click()
    endpoint.select_option("alpha")
    expect(image.locator("option")).to_have_text(["v1.10.0 (installed)"])
    expect(dialog).to_contain_text("Every image is already installed on this endpoint.")
    expect(dialog.get_by_role("button", name="Start update")).to_be_disabled()
    endpoint.select_option("bravo")
    expect(image).to_have_value("v1.10.0")
    expect(dialog.get_by_role("button", name="Start update")).to_be_enabled()
    assert console_errors == []


def test_update_timeline_stays_open_over_a_live_refresh(
    page, console_errors, live_server, operator_fleet
):
    FirmwareUpdate.objects.create(
        endpoint=Endpoint.objects.get(endpoint="alpha"),
        firmware=FirmwareFactory(version="v1.2.0"),
        status=FirmwareUpdate.Status.FAILED,
        failure_reason="Flash is full",
        completed_at=timezone.now(),
    )
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:firmware-updates')}")
    wait_for_settled(page)

    toggle = page.get_by_role("button", name="Timeline of the update of alpha to v1.2.0")
    reason = page.locator("#update-list").get_by_text("Flash is full", exact=True)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(reason).to_be_hidden()
    toggle.focus()
    page.keyboard.press("Enter")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(reason).to_be_visible()

    live = page.locator("#fw-live")
    live.evaluate("element => { element.dataset.beforeSwap = '1'; }")
    page.evaluate("htmx.trigger(document.querySelector('[data-ui-live-target]'), 'ui:refresh')")
    expect(live).not_to_have_attribute("data-before-swap", "1")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(toggle).to_be_focused()
    expect(reason).to_be_visible()
    assert console_errors == []


def test_fleet_operations_tiles_and_filters_under_strict_csp(
    page, console_errors, live_server, operator_fleet
):
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    for name, status in (
        ("alpha", EndpointOperation.Status.QUEUED),
        ("bravo", EndpointOperation.Status.FAILED),
        ("charlie", EndpointOperation.Status.CONFIRMED),
    ):
        EndpointOperationFactory(
            endpoint=Endpoint.objects.get(endpoint=name),
            resource_type=battery,
            int_value=1,
            status=status,
        )
    url = f"{live_server.url}{reverse('fleet:operations')}"
    page.route(f"{url}*", _with_strict_csp)
    page.goto(url)
    rows = page.locator("#ops-list tbody tr")
    expect(rows).to_have_count(3)

    page.get_by_role("link", name=re.compile("Pending")).click()
    expect(page).to_have_url(re.compile(r"status=pending"))
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("alpha")
    page.get_by_role("link", name=re.compile("Pending")).click()
    expect(page).to_have_url(url)
    expect(rows).to_have_count(3)
    page.wait_for_load_state("load")

    page.get_by_label("Endpoint").select_option("bravo")
    expect(page).to_have_url(re.compile(r"endpoint=bravo"))
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text("bravo")
    assert console_errors == []


def test_history_chart_shows_values_and_drag_zooms_the_period(
    page, console_errors, live_server, operator_fleet
):
    alpha = Endpoint.objects.get(endpoint="alpha")
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    now = timezone.now()
    for minutes, level in ((20, 11), (10, 55), (0, 99)):
        ResourceFactory(
            endpoint=alpha,
            resource_type=battery,
            int_value=level,
            timestamp_created=now - timedelta(minutes=minutes),
        )
    tab = reverse("fleet:endpoint-tab", args=["alpha", "lwm2m"])
    page.set_viewport_size({"width": 1800, "height": 900})
    page.route(f"{live_server.url}/fleet/endpoints/alpha/**", _with_strict_csp)

    page.goto(f"{live_server.url}{tab}?view=history&path=/3/0/9")
    box = page.locator(".fnx-chart .u-over").bounding_box()
    page.mouse.move(box["x"] + box["width"] - 1, box["y"] + 20)
    expect(page.locator(".fnx-chart-tip strong")).to_have_text("99 %")

    page.mouse.move(box["x"] + box["width"] * 0.4, box["y"] + 20)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] - 1, box["y"] + 20)
    page.mouse.up()
    expect(page).to_have_url(re.compile(r"period=custom&from=.+&to=.+"))
    start = page.get_by_role("textbox", name="From")
    zoomed_from = start.input_value()
    page.get_by_role("link", name="Zoom out").click()
    expect(start).not_to_have_value(zoomed_from)
    assert console_errors == []
