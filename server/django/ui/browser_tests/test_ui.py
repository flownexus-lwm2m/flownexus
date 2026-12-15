#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re

import pytest

from sensordata.factories import SiteMembershipFactory, UserFactory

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
SAMPLE_PATH = "/apps/sample/"
EVENTS = re.compile(r".*/events/\?.*")


@pytest.fixture(scope="session")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "timezone_id": "Asia/Tokyo", "locale": "en-US"}


@pytest.fixture
def member(transactional_db, login):
    membership = SiteMembershipFactory(fleet_access=False)
    login(membership.user)
    return membership


@pytest.fixture
def strict_csp(page):
    def with_strict_csp(route):
        if route.request.resource_type != "document":
            route.continue_()
            return
        response = route.fetch(max_redirects=0)
        headers = {**response.headers, "content-security-policy": STRICT_CSP}
        route.fulfill(response=response, headers=headers)

    page.route(
        re.compile(r".*/(apps/sample/|accounts/login/|admin/login/)(\?.*)?$"),
        with_strict_csp,
    )


def _without_stream_end(errors):
    """Drop the error that htmx logs when a stubbed event stream ends."""
    return [error for error in errors if error != "[object Event]"]


@pytest.fixture
def resync_count(page):
    page.add_init_script(
        "window.uiResyncs = 0;"
        "document.addEventListener('ui:resync', () => { window.uiResyncs += 1; });"
    )
    return lambda: page.evaluate("window.uiResyncs")


def _event_stream(body="", status=200):
    def handler(route):
        route.fulfill(status=status, content_type="text/event-stream", body=body)

    return handler


def test_login_page_works_under_strict_csp(
    page, live_server, transactional_db, strict_csp, console_errors
):
    SiteMembershipFactory(user=UserFactory(username="alice", password="secret-password-123"))

    page.route(EVENTS, _event_stream("retry: 600000\n\n"))
    page.goto(f"{live_server.url}/accounts/login/?next={SAMPLE_PATH}")
    page.get_by_label("Username").fill("alice")
    page.get_by_label("Password").fill("secret-password-123")
    page.get_by_role("button", name="Log in").click()

    page.wait_for_url(f"{live_server.url}{SAMPLE_PATH}")
    assert _without_stream_end(console_errors) == []


def test_admin_login_works_under_strict_csp(
    page, live_server, transactional_db, strict_csp, console_errors
):
    page.goto(f"{live_server.url}/admin/login/")
    page.wait_for_load_state("load")

    expect(page.get_by_label("Username:")).to_be_visible()
    expect(page.get_by_label("Password:")).to_be_visible()
    assert _without_stream_end(console_errors) == []


def test_times_follow_browser_timezone(page, live_server, member, strict_csp, console_errors):
    page.route(EVENTS, _event_stream("retry: 600000\n\n"))

    page.goto(f"{live_server.url}{SAMPLE_PATH}")

    time = page.locator("time[data-ui-time]")
    utc_hour = int(time.get_attribute("datetime")[11:13])
    tokyo_hour = (utc_hour + 9) % 24
    expect(time).to_have_attribute("title", re.compile(rf"{tokyo_hour:02d}:\d\d:\d\d\s+GMT\+9$"))
    expect(time).to_have_text(re.compile(rf"\b{tokyo_hour:02d}:\d\d:\d\d\b"))
    assert _without_stream_end(console_errors) == []


def test_customer_app_theme_css_overrides_accent(
    page, live_server, member, strict_csp, console_errors
):
    page.route(EVENTS, _event_stream("retry: 600000\n\n"))

    page.goto(f"{live_server.url}{SAMPLE_PATH}")

    accent = page.evaluate(
        "getComputedStyle(document.documentElement).getPropertyValue('--fnx-accent').trim()"
    )
    assert accent == "#0f766e"
    assert _without_stream_end(console_errors) == []


def test_sse_outage_pauses_polls_and_resyncs(page, live_server, member, strict_csp, resync_count):
    page.clock.install()
    page.route(EVENTS, _event_stream(status=503))
    page.goto(f"{live_server.url}{SAMPLE_PATH}")
    indicator = page.locator("#ui-live-status")

    page.clock.run_for(3000)
    expect(indicator).to_be_hidden()

    page.clock.run_for(5000)
    expect(indicator).to_be_visible()
    expect(indicator.locator('[data-ui-live="reconnecting"]')).to_be_visible()
    expect(indicator.locator('[data-ui-live="stopped"]')).to_be_hidden()
    expect(indicator).to_contain_text("Reconnecting…")

    assert resync_count() == 0
    page.clock.run_for(30000)
    assert resync_count() == 1

    page.unroute(EVENTS)
    page.route(EVENTS, _event_stream("retry: 600000\n\n"))
    page.clock.run_for(130000)

    expect(indicator).to_be_hidden()
    assert resync_count() > 1


@pytest.mark.parametrize("mode", ["403", "login_redirect"])
def test_sse_4xx_or_login_redirect_stops_retries(page, live_server, member, strict_csp, mode):
    requests_seen = 0

    def fail_stream(route):
        nonlocal requests_seen
        requests_seen += 1
        if mode == "403":
            route.fulfill(status=403, content_type="text/plain", body="forbidden")
        else:
            route.fulfill(
                status=302,
                headers={"Location": f"{live_server.url}/accounts/login/?next=/events/"},
            )

    page.route(EVENTS, fail_stream)
    page.goto(f"{live_server.url}{SAMPLE_PATH}")

    stopped = page.locator('#ui-live-status [data-ui-live="stopped"]')
    expect(stopped).to_be_visible()
    expect(stopped).to_contain_text(re.compile(r"Live updates stopped since \d{2}:\d{2}"))
    expect(stopped.locator("[data-ui-reload]")).to_be_visible()

    count_after_stop = requests_seen
    page.wait_for_timeout(1500)
    assert requests_seen == count_after_stop


def test_stream_rollover_fires_resync_once(page, live_server, member, strict_csp, resync_count):
    requests_seen = 0

    def rollover(route):
        nonlocal requests_seen
        requests_seen += 1
        body = "retry: 300\n\n" if requests_seen == 1 else "retry: 600000\n\n"
        route.fulfill(status=200, content_type="text/event-stream", body=body)

    page.route(EVENTS, rollover)
    with page.expect_response(lambda r: r.request.headers.get("hx-request") == "true"):
        page.goto(f"{live_server.url}{SAMPLE_PATH}")
        page.wait_for_function("() => window.uiResyncs >= 1")

    assert requests_seen >= 2
    assert resync_count() == 1


def test_server_resync_event_refreshes(page, live_server, member, strict_csp):
    page.route(EVENTS, _event_stream('retry: 600000\n\nevent: resync\ndata: {"ids": []}\n\n'))

    with page.expect_response(lambda r: r.request.headers.get("hx-request") == "true") as refresh:
        page.goto(f"{live_server.url}{SAMPLE_PATH}")

    assert refresh.value.status == 200


@pytest.mark.parametrize(
    ("status", "text"),
    [(500, "The request failed"), (403, "You do not have permission")],
)
def test_failed_refresh_shows_one_toast_and_keeps_content(
    page, live_server, member, strict_csp, status, text
):
    page.route(EVENTS, _event_stream("retry: 600000\n\n"))
    page.goto(f"{live_server.url}{SAMPLE_PATH}")
    before = page.locator("#sample-refresh").inner_text()
    page.route(
        re.compile(rf".*{SAMPLE_PATH}$"),
        lambda route: (
            route.fulfill(status=status, body="error")
            if route.request.headers.get("hx-request")
            else route.continue_()
        ),
    )

    for _ in range(2):
        with page.expect_response(lambda r: r.request.headers.get("hx-request") == "true"):
            page.evaluate("htmx.trigger(document.body, 'ui:resync')")

    toasts = page.locator("#ui-toasts .toast")
    expect(toasts).to_have_count(1)
    expect(toasts).to_contain_text(text)
    expect(page.locator("#sample-refresh")).to_have_text(before)
