#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Safe rendering of untrusted Fleet values under strict CSP (P-004 step 3.7)."""

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from api.models import ApiToken
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import EndpointOperation, ResourceType, SiteMembership
from ui.browser_tests.settle import wait_for_settled
from ui.browser_tests.test_fleet import _with_strict_csp

expect = pytest.importorskip("playwright.sync_api").expect

pytestmark = pytest.mark.browser

PAYLOAD = '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script><b>bold</b>'
URL_PAYLOAD = '<img src=x onerror="window.__xss=1">bold'


@pytest.fixture
def payload_data(transactional_db, login):
    call_command("load_initial_resource_types")
    site = SiteFactory(name=f"Site {PAYLOAD}", description=f"Description {PAYLOAD}")
    user = UserFactory(username="payload-admin", is_superuser=True, is_staff=True)
    SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.ADMIN, fleet_access=True)
    now = timezone.now()
    endpoint_name = f"ep {URL_PAYLOAD}"
    endpoint = EndpointFactory(
        endpoint=endpoint_name,
        site=site,
        firmware_version="v1.0.0",
        last_registration_event_at=now,
        last_seen_at=now,
        lifetime=300,
    )
    resource_type = ResourceTypeFactory(
        object_id=19990, resource_id=0, name=f"rt {PAYLOAD}", data_type=ResourceType.STRING
    )
    ResourceFactory(endpoint=endpoint, resource_type=resource_type, str_value=f"value {PAYLOAD}")
    EndpointOperationFactory(
        endpoint=endpoint,
        resource_type=resource_type,
        str_value=f"op {PAYLOAD}",
        status=EndpointOperation.Status.CONFIRMED,
        created_by=user,
    )
    token = ApiToken(site=site, name=f"tok {PAYLOAD}", created_by=user)
    token.generate_key()
    token.save()
    login(user)
    return endpoint_name


def test_fleet_html_payloads_render_as_escaped_text(
    page, console_errors, live_server, payload_data
):
    endpoint_name = payload_data
    page.route(f"{live_server.url}/fleet/**", _with_strict_csp)
    cases = [
        (reverse("fleet:endpoints"), [f"ep {URL_PAYLOAD}"]),
        (
            reverse("fleet:endpoint", args=[endpoint_name]),
            [f"ep {URL_PAYLOAD}", f"rt {PAYLOAD}", f"value {PAYLOAD}"],
        ),
        (
            reverse("fleet:endpoint-tab", args=[endpoint_name, "operations"]),
            [f"ep {URL_PAYLOAD}", f"rt {PAYLOAD}", f"op {PAYLOAD}"],
        ),
        (
            reverse("fleet:endpoint-tab", args=[endpoint_name, "lwm2m"]),
            [f"rt {PAYLOAD}", f"value {PAYLOAD}"],
        ),
        (reverse("fleet:operations"), [f"ep {URL_PAYLOAD}", f"rt {PAYLOAD}", f"op {PAYLOAD}"]),
        (reverse("fleet:settings-sites"), [f"Site {PAYLOAD}", f"Description {PAYLOAD}"]),
        (reverse("fleet:settings-tokens"), [f"tok {PAYLOAD}"]),
    ]

    for path, expected_texts in cases:
        page.goto(f"{live_server.url}{path}")
        wait_for_settled(page)

        for text in expected_texts:
            expect(page.locator("body")).to_contain_text(text)
        expect(page.locator('img[src="x"]')).to_have_count(0)
        expect(page.locator("script", has_text="window.__xss")).to_have_count(0)
        assert page.evaluate("window.__xss") is None
        assert page.evaluate("window.__xss2") is None
        assert console_errors == []
