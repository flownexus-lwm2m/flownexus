#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from django.urls import reverse

from sensordata.factories import (
    EndpointFactory,
    EventFactory,
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import ResourceType

expect = pytest.importorskip("playwright.sync_api").expect

pytestmark = pytest.mark.browser

PAYLOAD = '<img src=x onerror="window.__xss=1">'
RAW_SAMPLES = bytes([10, 20, 30, 40, 50, 60, 70, 80])
RAW_MARKER = f"<raw: {len(RAW_SAMPLES)} bytes>"


@pytest.fixture
def seeded(transactional_db, login):
    site = SiteFactory(name=f"site {PAYLOAD}")
    endpoint = EndpointFactory(endpoint=f"ep {PAYLOAD}", site=site)
    rt_str = ResourceTypeFactory(
        object_id=19990, resource_id=0, name=f"rt {PAYLOAD}", data_type=ResourceType.STRING
    )
    rt_raw = ResourceTypeFactory(
        object_id=10300, resource_id=99, name="pm_press_raw", data_type=ResourceType.OPAQUE
    )
    ResourceFactory(endpoint=endpoint, resource_type=rt_str, str_value=f"value {PAYLOAD}")
    event = EventFactory(endpoint=endpoint, event_type=f"evt {PAYLOAD}")
    ResourceFactory(
        endpoint=endpoint, resource_type=rt_str, str_value=f"event value {PAYLOAD}", event=event
    )
    pump_event = EventFactory(endpoint=endpoint, event_type="10300")
    ResourceFactory(
        endpoint=endpoint, resource_type=rt_raw, binary_value=RAW_SAMPLES, event=pump_event
    )
    user = UserFactory()
    SiteMembershipFactory(user=user, site=site, can_view_data_analysis=True)
    login(user)
    return SimpleNamespace(rt_str=rt_str)


def _url(live_server, name, **params):
    return f"{live_server.url}{reverse(name)}?{urlencode(params)}"


def _assert_rendered_as_text(page, console_errors):
    page.wait_for_load_state("networkidle")
    expect(page.locator('img[src="x"]')).to_have_count(0)
    assert page.evaluate("window.__xss") is None
    assert page.evaluate("typeof Chart") == "function"
    assert console_errors == []


@pytest.mark.parametrize("all_types", [False, True], ids=["string-type", "all-types"])
def test_data_values_table(page, console_errors, live_server, seeded, all_types):
    resource_type = "all" if all_types else seeded.rt_str.id
    page.goto(
        _url(
            live_server,
            "frontend:data_analysis",
            mode="values",
            endpoint="all",
            resource_type=resource_type,
            time_range="all",
        )
    )

    table = page.locator("#string-values-table-body")
    expect(table).to_contain_text(f"value {PAYLOAD}")
    expect(table).to_contain_text(f"ep {PAYLOAD}")
    if all_types:
        expect(table).to_contain_text(RAW_MARKER)
    _assert_rendered_as_text(page, console_errors)


def test_data_events_table(page, console_errors, live_server, seeded):
    page.goto(
        _url(live_server, "frontend:data_analysis", mode="events", endpoint="all", time_range="all")
    )

    table = page.locator("#event-table-body")
    expect(table).to_contain_text(f"evt {PAYLOAD}")
    expect(table).to_contain_text(f"rt {PAYLOAD}:")
    expect(table).to_contain_text(f"event value {PAYLOAD}")
    expect(table).to_contain_text(f"ep {PAYLOAD}")
    expect(table).to_contain_text(RAW_MARKER)
    _assert_rendered_as_text(page, console_errors)


def test_pump_monitor_table_and_detail(page, console_errors, live_server, seeded):
    page.goto(_url(live_server, "frontend:pump_monitor", endpoint="all", time_range="all"))

    rows = page.locator("#event-table-body .pm-row")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text(f"site {PAYLOAD}")
    expect(rows.first).to_contain_text(f"ep {PAYLOAD}")
    rows.first.click()

    expect(page.locator("#detail-site")).to_have_text(f"site {PAYLOAD}")
    expect(page.locator("#detail-endpoint")).to_have_text(f"ep {PAYLOAD}")
    expect(page.locator("#detail-samples")).to_have_text(str(len(RAW_SAMPLES)))
    points = "Chart.getChart('pressureChart').data.datasets[0].data.length"
    assert page.evaluate(points) == len(RAW_SAMPLES)
    _assert_rendered_as_text(page, console_errors)
