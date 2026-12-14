#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re

import pytest
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.template.loader import render_to_string
from django.test import RequestFactory
from django.urls import reverse

from core.middleware import SiteContextMiddleware
from fleet.access import capabilities, fleet_access_required, fleet_role_required, scoped_endpoints
from fleet.summary import FleetCounts, summary_tiles
from sensordata.factories import (
    EndpointFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import SiteMembership
from sensordata.services import Capability

Role = SiteMembership.Role


@pytest.mark.django_db
class TestFleetAccess:
    def test_anonymous_redirects_to_login(self, client):
        response = client.get(reverse("fleet:index"))

        assert response.status_code == 302
        assert response.url.startswith(reverse("login"))

    def test_member_without_fleet_access_is_forbidden(self, client):
        membership = SiteMembershipFactory(role=Role.ADMIN, fleet_access=False)
        client.force_login(membership.user)

        assert client.get(reverse("fleet:index")).status_code == 403

    def test_staff_without_membership_is_forbidden(self, client):
        client.force_login(UserFactory(is_staff=True))

        assert client.get(reverse("fleet:index")).status_code == 403

    def test_viewer_with_fleet_access_sees_fleet(self, client):
        membership = SiteMembershipFactory(role=Role.VIEWER, fleet_access=True)
        client.force_login(membership.user)

        response = client.get(reverse("fleet:index"))

        assert response.status_code == 200
        assert "Viewer" in response.content.decode()

    def test_switches_away_from_site_without_fleet_access(self, client):
        user = UserFactory()
        fleet_site = SiteFactory(name="Fleet Site")
        customer_site = SiteFactory(name="Customer Site")
        SiteMembershipFactory(user=user, site=fleet_site, fleet_access=True)
        SiteMembershipFactory(user=user, site=customer_site, fleet_access=False)
        client.force_login(user)
        session = client.session
        session["current_site_id"] = customer_site.id
        session.save()

        response = client.get(reverse("fleet:index"))

        assert response.status_code == 302
        assert response.url == reverse("fleet:index")
        assert client.session["current_site_id"] == fleet_site.id
        response = client.get(reverse("fleet:index"))
        assert response.status_code == 200
        assert response.context["ui_site_choices"] == []
        assert "Customer Site" not in response.content.decode()

    def _user_in_all_mode(self, client, customer_site=True):
        user = UserFactory()
        SiteMembershipFactory(user=user, site=SiteFactory(name="Fleet A"), fleet_access=True)
        SiteMembershipFactory(
            user=user, site=SiteFactory(name="Other"), fleet_access=not customer_site
        )
        client.force_login(user)
        session = client.session
        session["current_site_id"] = "all"
        session.save()
        return user

    def test_all_sites_with_customer_site_switches_to_fleet_site(self, client):
        self._user_in_all_mode(client)

        response = client.get(reverse("fleet:index"))

        assert response.status_code == 302
        assert client.session["current_site_id"] != "all"

    def test_all_sites_allowed_when_every_site_has_fleet_access(self, client):
        self._user_in_all_mode(client, customer_site=False)

        assert client.get(reverse("fleet:index")).status_code == 200

    def test_htmx_request_on_customer_site_is_denied(self, client):
        self._user_in_all_mode(client)

        response = client.get(reverse("fleet:index"), headers={"HX-Request": "true"})

        assert response.status_code == 403
        assert client.session["current_site_id"] == "all"

    def test_site_switcher_omits_all_sites_with_customer_site(self, client):
        user = UserFactory()
        for name in ("Fleet A", "Fleet B"):
            SiteMembershipFactory(user=user, site=SiteFactory(name=name), fleet_access=True)
        SiteMembershipFactory(user=user, site=SiteFactory(name="Customer"), fleet_access=False)
        client.force_login(user)

        response = client.get(reverse("fleet:index"), follow=True)

        labels = [label for _, label in response.context["ui_site_choices"]]
        assert labels == ["Fleet A", "Fleet B"]

    def test_site_switcher_offers_all_sites_when_every_site_has_fleet_access(self, client):
        self._user_in_all_mode(client, customer_site=False)

        response = client.get(reverse("fleet:index"))

        assert response.context["ui_site_choices"][0][0] == "all"

    def test_superuser_page_uses_only_self_hosted_assets(self, client):
        client.force_login(UserFactory(is_superuser=True, is_staff=True))

        response = client.get(reverse("fleet:index"))

        assert response.status_code == 200
        templates = [t.name for t in response.templates]
        assert "fleet/base.html" in templates
        assert "ui/base.html" in templates
        content = response.content.decode()
        assert "/static/vendor/tabler/tabler.min.css" in content
        assert "/static/vendor/htmx/htmx.min.js" in content
        assert "/static/ui/ui.js" in content
        assert "https://" not in content
        assert "<style" not in content
        executable = re.compile(r'<script(?![^>]*\bsrc=)(?![^>]*type="application/json")')
        assert executable.search(content) is None
        assert re.search(r"\son[a-z]+=", content) is None


def _call_with_site_context(view, user, site_key=None):
    request = RequestFactory().get("/fleet/test/")
    request.user = user
    SessionMiddleware(lambda r: None).process_request(request)
    if site_key:
        request.session["current_site_id"] = site_key
    return SiteContextMiddleware(view)(request)


@pytest.mark.django_db
class TestFleetRoleRequired:
    @pytest.fixture
    def operator_view(self):
        return fleet_role_required(Role.OPERATOR)(lambda request: HttpResponse("ok"))

    @pytest.mark.parametrize(
        ("role", "fleet_access", "allowed"),
        [
            (Role.VIEWER, True, False),
            (Role.OPERATOR, True, True),
            (Role.ADMIN, True, True),
            (Role.ADMIN, False, False),
        ],
    )
    def test_requires_role_and_fleet_access(self, operator_view, role, fleet_access, allowed):
        membership = SiteMembershipFactory(role=role, fleet_access=fleet_access)

        if allowed:
            assert _call_with_site_context(operator_view, membership.user).status_code == 200
        else:
            with pytest.raises(PermissionDenied):
                _call_with_site_context(operator_view, membership.user)

    @pytest.mark.parametrize(("role", "allowed"), [(Role.VIEWER, True), (Role.OPERATOR, False)])
    def test_all_sites_mode_allows_only_viewer_role(self, role, allowed):
        user = UserFactory()
        for _ in range(2):
            SiteMembershipFactory(user=user, role=Role.ADMIN, fleet_access=True)
        view = fleet_role_required(role)(lambda request: HttpResponse("ok"))

        if allowed:
            assert _call_with_site_context(view, user, "all").status_code == 200
        else:
            with pytest.raises(PermissionDenied):
                _call_with_site_context(view, user, "all")

    def test_superuser_passes(self, operator_view):
        user = UserFactory(is_superuser=True)
        SiteFactory()

        assert _call_with_site_context(operator_view, user).status_code == 200


@pytest.mark.django_db
class TestCapabilitiesAndScope:
    def _caps(self, user, site_key=None):
        seen = {}

        def capture(request):
            seen["caps"] = capabilities(request)
            return HttpResponse("ok")

        _call_with_site_context(capture, user, site_key)
        return seen["caps"]

    def test_role_capabilities_single_vs_all_sites(self):
        user = UserFactory()
        s1, s2 = SiteFactory(), SiteFactory()
        SiteMembershipFactory(user=user, site=s1, role=Role.ADMIN, fleet_access=True)
        SiteMembershipFactory(user=user, site=s2, role=Role.VIEWER, fleet_access=True)

        admin_caps = self._caps(user, str(s1.id))
        assert (admin_caps.can_write, admin_caps.can_admin, admin_caps.can_view_settings) == (
            True,
            True,
            True,
        )
        assert not admin_caps.can_manage_firmware

        viewer_caps = self._caps(user, str(s2.id))
        assert (viewer_caps.can_write, viewer_caps.can_admin, viewer_caps.can_view_settings) == (
            False,
            False,
            False,
        )

        all_caps = self._caps(user, "all")
        assert (all_caps.can_write, all_caps.can_admin, all_caps.can_view_settings) == (
            False,
            False,
            True,
        )

    def test_superuser_capabilities_without_concrete_site(self):
        su = UserFactory(is_superuser=True)
        caps_empty = self._caps(su)
        assert not caps_empty.can_admin
        assert caps_empty.can_view_settings
        assert caps_empty.can_manage_firmware

        caps_unassigned = self._caps(su, "unassigned")
        assert not caps_unassigned.can_admin
        assert caps_unassigned.can_write
        assert caps_unassigned.can_view_settings

    def test_scoped_endpoints_respects_shell_sites_and_capability(self):
        user = UserFactory()
        s1, s2 = SiteFactory(), SiteFactory()
        SiteMembershipFactory(user=user, site=s1, role=Role.OPERATOR, fleet_access=True)
        SiteMembershipFactory(user=user, site=s2, role=Role.VIEWER, fleet_access=True)
        ep1 = EndpointFactory(endpoint="ep-1", site=s1)
        ep2 = EndpointFactory(endpoint="ep-2", site=s2)
        EndpointFactory(endpoint="ep-unassigned", site=None)

        result = {}

        @fleet_access_required
        def capture(request):
            result["read"] = list(scoped_endpoints(request, Capability.READ))
            result["operate"] = list(scoped_endpoints(request, Capability.OPERATE))
            return HttpResponse("ok")

        _call_with_site_context(capture, user, "all")
        assert result["read"] == [ep1, ep2]
        assert result["operate"] == [ep1]

        _call_with_site_context(capture, user, str(s1.id))
        assert result["read"] == [ep1]

        su = UserFactory(is_superuser=True)
        _call_with_site_context(capture, su, "unassigned")
        assert [e.endpoint for e in result["read"]] == ["ep-unassigned"]


@pytest.mark.django_db
class TestNavigationAndPlaceholders:
    def test_settings_nav_and_route_are_gated_by_role(self, client):
        viewer = SiteMembershipFactory(role=Role.VIEWER, fleet_access=True).user
        client.force_login(viewer)
        index_html = client.get(reverse("fleet:index")).content.decode()
        assert 'data-ui-nav="overview"' in index_html
        assert 'data-ui-nav="settings"' not in index_html
        assert 'class="fnx-topbar-mark d-lg-none" href="/fleet/"' in index_html
        assert client.get(reverse("fleet:settings")).status_code == 403

        admin = SiteMembershipFactory(role=Role.ADMIN, fleet_access=True).user
        client.force_login(admin)
        assert 'data-ui-nav="settings"' in client.get(reverse("fleet:index")).content.decode()
        assert client.get(reverse("fleet:settings")).status_code == 200

    @pytest.mark.parametrize("url_name", ["fleet:issues", "fleet:logs"])
    def test_diagnostic_placeholders_render_soon_empty_state(self, client, url_name):
        client.force_login(SiteMembershipFactory(role=Role.VIEWER, fleet_access=True).user)

        response = client.get(reverse(url_name))

        assert response.status_code == 200
        content = response.content.decode()
        assert "Soon" in content
        assert 'aria-current="page"' in content


class TestSummaryTiles:
    def test_link_and_filter_modes(self):
        counts = FleetCounts(total=10, online=6, sleeping=2, offline=1, never=1, anomalies=0)
        links = summary_tiles(counts, lambda s: f"/e?state={s}" if s else "/e", mode="link")
        assert links.anomaly.icon == "activity"
        assert links.anomaly.tone == "unknown"
        assert all(t.go_icon == "chevron-right" for t in links.states)

        counts_bad = FleetCounts(
            total=10, online=6, sleeping=2, offline=1, never=1, anomalies=2, failed_updates=2
        )
        filters = summary_tiles(
            counts_bad,
            lambda s: f"/e?state={s}" if s else "/e",
            mode="filter",
            active="offline",
        )
        assert filters.anomaly.icon == "alert-triangle"
        assert filters.anomaly.tone == "warning"
        offline = next(t for t in filters.states if t.key == "offline")
        assert offline.pressed and offline.go_icon == "x" and offline.href == "/e"

        html = render_to_string("fleet/partials/summary_tiles.html", {"tiles": filters})
        assert "style=" not in html
        assert "data-ui-width=" in html
        assert "/e?state=never" in html
