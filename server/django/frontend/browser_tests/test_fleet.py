#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from urllib.parse import urlsplit

import pytest
from django.urls import reverse

from sensordata.factories import UserFactory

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
    response = route.fetch()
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

    expect(page.locator(".page-title")).to_have_text("Fleet")
    expect(page.locator("html")).to_have_attribute("data-bs-theme", color_scheme)
    assert page.evaluate("htmx.config.allowEval") is False
    assert page.evaluate("typeof tabler.init") == "function"
    assert requested_hosts == {urlsplit(live_server.url).netloc}
    assert console_errors == []
