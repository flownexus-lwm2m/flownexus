#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Overview and live refresh under strict CSP (P-004 step 3.5)."""

import re
from datetime import timedelta

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    FirmwareFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    FleetFirmwareSnapshot,
    FleetReachabilitySnapshot,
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
def overview_site(transactional_db, login):
    call_command("sync_lwm2m_models")
    site = SiteFactory(name="Depot")
    membership = SiteMembershipFactory(
        role=SiteMembership.Role.OPERATOR, site=site, fleet_access=True
    )
    now = timezone.now()
    alpha = EndpointFactory(
        endpoint="alpha",
        site=site,
        firmware_version="v1.2.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=3600,
    )
    EndpointFactory(
        endpoint="bravo",
        site=site,
        firmware_version="v1.0.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=3600,
    )
    battery = ResourceType.objects.get(object_id=3, resource_id=9)
    EndpointOperationFactory(
        endpoint=alpha,
        resource_type=battery,
        status=EndpointOperation.Status.CONFIRMED,
        int_value=1,
    )
    login(membership.user)
    return site


def _with_strict_csp(route):
    response = route.fetch(max_redirects=0)
    headers = {**response.headers, "content-security-policy": STRICT_CSP}
    route.fulfill(response=response, headers=headers)


def _stream(topic, ids=()):
    payload = f'{{"ids": [{", ".join(str(i) for i in ids)}]}}'
    body = f"retry: 600000\n\nevent: {topic}\ndata: {payload}\n\n"

    def handler(route):
        route.fulfill(status=200, content_type="text/event-stream", body=body)

    return handler


def _without_stream_end(errors):
    """Drop the error that htmx logs when a stubbed event stream ends."""
    return [error for error in errors if error != "[object Event]"]


def test_overview_renders_with_data_under_strict_csp(
    page, console_errors, live_server, overview_site
):
    url = f"{live_server.url}{reverse('fleet:index')}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.route(re.compile(r".*/events/\?.*"), _stream(f"site.{overview_site.pk}.summary"))

    page.goto(url)
    wait_for_settled(page)

    expect(page.locator(".fnx-widget")).to_have_count(8)
    expect(page.locator("#w-firmware-title")).to_be_visible()
    expect(page.locator("#w-telemetry-title")).to_be_visible()
    expect(page.locator("#w-updates-title")).to_be_visible()
    expect(page.locator("#w-operations-title")).to_be_visible()
    expect(page.locator("#ov-asof")).to_be_visible()
    assert page.evaluate("htmx.config.allowEval") is False
    assert _without_stream_end(console_errors) == []


def test_overview_summary_event_refreshes_the_page(
    page, console_errors, live_server, overview_site
):
    url = f"{live_server.url}{reverse('fleet:index')}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.route(re.compile(r".*/events/\?.*"), _stream(f"site.{overview_site.pk}.summary"))

    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.goto(url)
        expect(page.locator("#ov-data")).to_be_visible()

    expect(page.locator("#ov-data")).to_be_visible()
    assert _without_stream_end(console_errors) == []


def test_live_refresh_preserves_filters_selection_and_focus(
    page, console_errors, live_server, overview_site
):
    url = f"{live_server.url}{reverse('fleet:endpoints')}?q=alpha"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(url)
    wait_for_settled(page)

    page.get_by_role("checkbox", name="Select alpha").check()
    search = page.get_by_role("searchbox", name="Filter by name")
    search.focus()
    search.evaluate("(element) => { element.value = 'alph'; }")
    expect(page.locator("[data-ui-selbar]")).to_be_visible()

    page.locator("#ep-live").evaluate("element => { element.dataset.beforeSwap = '1'; }")
    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.evaluate("htmx.trigger(document.querySelector('[data-ui-live-target]'), 'ui:refresh')")

    expect(page.locator("#ep-live")).not_to_have_attribute("data-before-swap", "1")
    expect(search).to_have_value("alph")
    expect(page.get_by_role("checkbox", name="Select alpha")).to_be_checked()
    expect(page.locator("[data-ui-selbar]")).to_be_visible()
    expect(search).to_be_focused()
    assert _without_stream_end(console_errors) == []


def test_live_refresh_preserves_deleted_firmware_row_versions(
    page, console_errors, live_server, transactional_db, login
):
    site = SiteFactory(name="Depot")
    user = UserFactory(is_superuser=True, is_staff=True)
    SiteMembershipFactory(user=user, site=site, fleet_access=True)
    FirmwareFactory(version="v1.0.0", is_deleted=True)
    FirmwareFactory(version="v2.0.0", is_deleted=True)
    login(user)

    url = f"{live_server.url}{reverse('fleet:firmware')}?deleted=1"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(url)
    wait_for_settled(page)

    restore_versions = page.locator("form[action$='/restore/'] input[name='version']")
    expect(restore_versions).to_have_count(2)
    before = restore_versions.evaluate_all("els => els.map(el => el.value)")
    assert set(before) == {"v1.0.0", "v2.0.0"}

    page.locator("#fw-live").evaluate("el => { el.dataset.beforeSwap = '1'; }")
    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.evaluate("htmx.trigger(document.querySelector('[data-ui-live-target]'), 'ui:refresh')")

    expect(page.locator("#fw-live")).not_to_have_attribute("data-before-swap", "1")
    after = restore_versions.evaluate_all("els => els.map(el => el.value)")
    assert after == before
    assert console_errors == []


def test_live_refresh_preserves_custom_period_range(
    page, console_errors, live_server, overview_site
):
    url = f"{live_server.url}{reverse('fleet:operations')}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(url)
    wait_for_settled(page)

    page.get_by_label("Period").select_option("custom")
    range_box = page.locator("[data-ui-period-range]")
    expect(range_box).to_be_visible()
    page.get_by_label("From").fill("2026-01-15T08:30:15")

    page.locator("#ops-live").evaluate("el => { el.dataset.beforeSwap = '1'; }")
    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.evaluate("htmx.trigger(document.querySelector('[data-ui-live-target]'), 'ui:refresh')")

    expect(page.locator("#ops-live")).not_to_have_attribute("data-before-swap", "1")
    expect(page.get_by_label("Period")).to_have_value("custom")
    expect(range_box).to_be_visible()
    expect(page.get_by_label("From")).to_have_value("2026-01-15T08:30:15")
    hidden_from = page.locator("input[type='hidden'][name='from']").input_value()
    assert hidden_from == "2026-01-15T08:30:15"
    zone = page.evaluate("Intl.DateTimeFormat().resolvedOptions().timeZone")
    assert page.locator("input[type='hidden'][name='tz']").input_value() == zone
    assert console_errors == []


def test_resync_while_modal_open_keeps_modal_and_defers_refresh(
    page, console_errors, live_server, transactional_db, login
):
    site = SiteFactory(name="Depot")
    user = UserFactory(is_superuser=True, is_staff=True)
    SiteMembershipFactory(user=user, site=site, fleet_access=True)
    FirmwareFactory(version="v1.0.0")
    login(user)

    url = f"{live_server.url}{reverse('fleet:firmware')}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(url)
    wait_for_settled(page)

    page.locator(".fnx-filterbar").get_by_role("button", name="Upload image…").click()
    dialog = page.get_by_role("dialog", name="Upload firmware image")
    expect(dialog).to_be_visible()

    page.locator("#fw-live").evaluate("el => { el.dataset.beforeSwap = '1'; }")
    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.evaluate("htmx.trigger(document.body, 'ui:resync')")

    expect(dialog).to_be_visible()
    expect(page.locator("#fw-live")).to_have_attribute("data-before-swap", "1")

    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        dialog.get_by_role("button", name="Cancel").click()

    expect(dialog).to_be_hidden()
    expect(page.locator(".modal-backdrop")).to_have_count(0)
    expect(page.locator("#fw-live")).not_to_have_attribute("data-before-swap", "1")
    assert console_errors == []


def test_endpoint_detail_filters_sse_events_by_endpoint_id(
    page, console_errors, live_server, overview_site
):
    alpha = Endpoint.objects.get(endpoint="alpha")
    bravo = Endpoint.objects.get(endpoint="bravo")
    url = f"{live_server.url}{reverse('fleet:endpoint', args=['alpha'])}"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)

    hx_requests = []
    page.on(
        "request",
        lambda req: (
            hx_requests.append(req.url) if req.headers.get("hx-request") == "true" else None
        ),
    )

    page.route(
        re.compile(r".*/events/\?.*"),
        _stream(f"site.{overview_site.pk}.endpoints", ids=[bravo.pk]),
    )
    page.goto(url)
    wait_for_settled(page)
    page.wait_for_timeout(400)
    assert len(hx_requests) == 1  # first-open refresh only; the bravo event adds none

    page.route(
        re.compile(r".*/events/\?.*"),
        _stream(f"site.{overview_site.pk}.endpoints", ids=[alpha.pk]),
    )
    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.reload()

    assert len(hx_requests) == 2
    assert console_errors == []


FINISHED = """() => {
    const times = [...document.querySelectorAll("time[data-ui-time]")];
    const widths = [...document.querySelectorAll("[data-ui-width]")];
    return {
        times: times.length,
        widths: widths.length,
        unformatted: times.filter(
            (el) => el.textContent !== window.ui.fmt.time(new Date(el.dateTime), el.dataset.uiTime)
        ).length,
        unsized: widths.filter((el) => !el.style.width).length,
    };
}"""


def test_page_is_finished_before_first_paint(page, live_server, overview_site):
    record = f"() => {{ window.finishedAtLoad = ({FINISHED})(); }}"
    page.add_init_script(f"document.addEventListener('DOMContentLoaded', {record});")
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:endpoints')}")

    state = page.evaluate("window.finishedAtLoad")
    assert state["times"] > 0 and state["widths"] > 0
    assert state["unformatted"] == 0 and state["unsized"] == 0


def test_live_refresh_is_finished_before_first_paint(page, live_server, overview_site):
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.goto(f"{live_server.url}{reverse('fleet:endpoints')}")
    wait_for_settled(page)
    record = f"() => queueMicrotask(() => {{ window.finishedAtSwap = ({FINISHED})(); }})"
    page.evaluate(f"document.addEventListener('htmx:afterSwap', {record}, {{ once: true }})")

    with page.expect_response(
        lambda response: response.request.headers.get("hx-request") == "true"
    ):
        page.evaluate("htmx.trigger(document.querySelector('[data-ui-live-target]'), 'ui:refresh')")

    page.wait_for_function("window.finishedAtSwap !== undefined")
    state = page.evaluate("window.finishedAtSwap")
    assert state["times"] > 0 and state["widths"] > 0
    assert state["unformatted"] == 0 and state["unsized"] == 0


def test_firmware_trend_shows_area_chart_under_strict_csp(
    page, console_errors, live_server, overview_site
):
    now = timezone.now()
    for step in range(16):
        when = now - timedelta(minutes=15 * (15 - step))
        new = min(step, 10)
        FleetReachabilitySnapshot.objects.create(
            site=overview_site, captured_at=when, total=12, online=6 + step % 4, sleeping=3
        )
        for version, count in (("v1.2.0", new), ("v1.0.0", 10 - new), ("", 2)):
            FleetFirmwareSnapshot.objects.create(
                site=overview_site, captured_at=when, firmware_version=version, endpoint_count=count
            )
    url = f"{live_server.url}{reverse('fleet:index')}?fwview=trend&fwrange=4h"
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    page.route(re.compile(r".*/events/\?.*"), _stream("none"))

    page.goto(url)

    widget = page.locator('[data-widget="firmware"]')
    expect(widget.locator(".fnx-chart canvas")).to_be_visible()
    box = widget.locator(".u-over").bounding_box()
    page.mouse.move(box["x"] + box["width"] * 0.3, box["y"] + 20)
    expect(widget.locator(".fnx-chart-tip")).to_contain_text("v1.2.0")
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.7, box["y"] + 20)
    page.mouse.up()
    widget.get_by_role("button", name="Reset zoom").click()
    expect(widget.get_by_role("button", name="Reset zoom")).to_be_hidden()

    page.evaluate("window.scrollTo(0, 200); window.notReloaded = true")
    widget.get_by_role("link", name="24 h").click()
    expect(page).to_have_url(re.compile("fwrange=24h"))
    expect(page.locator('[data-widget="firmware"] .fnx-chart canvas')).to_be_visible()
    assert page.evaluate("window.notReloaded") is True
    # The range request replaces a still-loading refresh (hx-sync); htmx logs that abort.
    aborts = ("htmx:afterRequest", "htmx:sendAbort")
    errors = [e for e in _without_stream_end(console_errors) if not e.startswith(aborts)]
    assert errors == []
