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
from django.test import RequestFactory
from django.urls import reverse

from core.middleware import SiteContextMiddleware
from fleet.access import fleet_role_required
from sensordata.factories import SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import SiteMembership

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
