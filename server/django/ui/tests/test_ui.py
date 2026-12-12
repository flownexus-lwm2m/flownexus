#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.template import Context, Template
from django.urls import reverse

from sensordata.factories import SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import SiteMembership
from ui import app_discovery, customer_apps
from ui.customer_apps import CustomerAppConfig

Role = SiteMembership.Role
SAMPLE_URL = "/apps/sample/"


def _shell_labels(response):
    return [shell["label"] for shell in response.context["ui_shells"]]


@pytest.mark.django_db
class TestSwitchSite:
    def test_member_switches_site_and_returns(self, client):
        user = UserFactory()
        first, second = SiteFactory(), SiteFactory()
        SiteMembershipFactory(user=user, site=first)
        SiteMembershipFactory(user=user, site=second)
        client.force_login(user)

        response = client.post(
            reverse("ui:switch_site"), {"site": second.id, "next": "/fleet/?page=2"}
        )

        assert response.status_code == 302
        assert response.url == "/fleet/?page=2"
        assert client.session["current_site_id"] == second.id

    @pytest.mark.parametrize("key", ["unassigned", "all", "999999", "x"])
    def test_rejected_choices_keep_site(self, client, key):
        membership = SiteMembershipFactory()
        client.force_login(membership.user)
        client.get(reverse("fleet:index"))

        client.post(reverse("ui:switch_site"), {"site": key})

        assert client.session["current_site_id"] == membership.site.id

    def test_foreign_site_is_rejected(self, client):
        membership = SiteMembershipFactory()
        foreign = SiteFactory()
        client.force_login(membership.user)
        client.get(reverse("fleet:index"))

        client.post(reverse("ui:switch_site"), {"site": foreign.id})

        assert client.session["current_site_id"] == membership.site.id

    def test_superuser_switches_to_unassigned(self, client):
        client.force_login(UserFactory(is_superuser=True))

        client.post(reverse("ui:switch_site"), {"site": "unassigned"})

        assert client.session["current_site_id"] == "unassigned"

    def test_external_next_falls_back_to_root(self, client):
        membership = SiteMembershipFactory()
        client.force_login(membership.user)

        response = client.post(
            reverse("ui:switch_site"),
            {"site": membership.site.id, "next": "https://evil.example/"},
        )

        assert response.url == "/"

    def test_get_is_not_allowed(self, client):
        client.force_login(SiteMembershipFactory().user)

        assert client.get(reverse("ui:switch_site")).status_code == 405


@pytest.mark.django_db
class TestCustomerApps:
    def test_discover_reads_entry_points(self, monkeypatch):
        points = [
            SimpleNamespace(value="pump_monitor"),
            SimpleNamespace(value="acme.apps:AcmeConfig"),
        ]
        monkeypatch.setattr(app_discovery, "entry_points", lambda group: points)

        assert customer_apps.discover() == ["acme.apps.AcmeConfig", "pump_monitor"]

    def test_sample_app_is_installed_and_mounted(self):
        (app,) = customer_apps.installed()

        assert app.slug == "sample"
        assert app.url == SAMPLE_URL
        assert reverse("sample:index") == SAMPLE_URL

    @pytest.mark.parametrize("slug", ["", "Pump", "pump_monitor", "-pump", "fleet", "admin"])
    def test_invalid_slug_is_rejected(self, slug):
        config = type(
            "BadConfig", (CustomerAppConfig,), {"slug": slug, "name": "ui.tests.sample_app"}
        )("ui.tests.sample_app", apps.get_app_config("sample_app").module)

        with pytest.raises(ImproperlyConfigured):
            config.ready()

    def test_check_reports_entry_point_without_customer_config(self, monkeypatch):
        monkeypatch.setattr(customer_apps, "discover", lambda: ["ui.tests.sample_app", "fleet"])

        errors = customer_apps.check_registered_apps()

        assert [error.id for error in errors] == ["ui.E001"]
        assert "'fleet'" in errors[0].msg

    def test_duplicate_slugs_are_rejected(self, monkeypatch):
        app = apps.get_app_config("sample_app")
        monkeypatch.setattr(apps, "get_app_configs", lambda: [app, app])

        with pytest.raises(ImproperlyConfigured):
            customer_apps.installed()

    def test_customer_user_sees_branded_app_without_switcher(self, client):
        membership = SiteMembershipFactory(fleet_access=False)
        client.force_login(membership.user)

        response = client.get(SAMPLE_URL)

        assert response.status_code == 200
        assert "ui/base.html" in [t.name for t in response.templates]
        content = response.content.decode()
        assert 'data-bs-theme-primary="teal"' in content
        assert "<title>Sample - Sample App</title>" in content
        assert response.context["ui_shells"] == []
        assert reverse("fleet:index") not in content

    def test_fleet_user_sees_shell_switcher(self, client):
        client.force_login(SiteMembershipFactory(fleet_access=True).user)

        app_response = client.get(SAMPLE_URL)
        fleet_response = client.get(reverse("fleet:index"))

        assert _shell_labels(app_response) == ["Fleet", "Sample App"]
        assert [s["active"] for s in app_response.context["ui_shells"]] == [False, True]
        assert [s["active"] for s in fleet_response.context["ui_shells"]] == [True, False]
        assert f'href="{SAMPLE_URL}"' in fleet_response.content.decode()

    def test_superuser_sees_shell_switcher(self, client):
        client.force_login(UserFactory(is_superuser=True))

        assert _shell_labels(client.get(reverse("fleet:index"))) == ["Fleet", "Sample App"]

    def test_user_without_membership_is_forbidden(self, client):
        client.force_login(UserFactory())

        assert client.get(SAMPLE_URL).status_code == 403


@pytest.mark.django_db
class TestUiContext:
    def test_single_site_has_no_site_switcher(self, client):
        client.force_login(SiteMembershipFactory(role=Role.OPERATOR).user)

        response = client.get(SAMPLE_URL)

        assert response.context["ui_site_choices"] == []
        assert response.context["ui_role"] == Role.OPERATOR
        assert response.context["ui_role_label"] == "Operator"
        assert "data-ui-site-switcher" not in response.content.decode()

    def test_superuser_choices_include_all_and_unassigned(self, client):
        SiteFactory(name="Alpha")
        SiteFactory(name="Beta")
        client.force_login(UserFactory(is_superuser=True))

        response = client.get(SAMPLE_URL)

        assert response.context["ui_site_choices"][0] == ("all", "All sites")
        assert response.context["ui_site_choices"][-1] == ("unassigned", "Unassigned endpoints")
        assert response.context["ui_role_label"] == "Global admin"
        assert "data-ui-site-switcher" in response.content.decode()

    def test_client_strings_are_embedded_as_json(self, client):
        client.force_login(SiteMembershipFactory().user)

        content = client.get(SAMPLE_URL).content.decode()

        assert '<script id="ui-strings" type="application/json">' in content


class TestUiTimeTag:
    def render(self, value):
        return Template("{% load ui %}{% ui_time value %}").render(Context({"value": value}))

    def test_renders_utc_fallback_and_iso_datetime(self):
        html = self.render(datetime(2026, 12, 12, 9, 30, 15, tzinfo=UTC))

        assert html == (
            '<time datetime="2026-12-12T09:30:15Z" data-ui-time="datetime">'
            "2026-12-12 09:30 UTC</time>"
        )

    def test_none_renders_nothing(self):
        assert self.render(None) == ""


@pytest.mark.django_db
class TestLoginPage:
    def test_login_page_uses_ui_auth_base_without_inline_code(self, client):
        response = client.get(reverse("login"))

        assert response.status_code == 200
        assert "ui/auth_base.html" in [t.name for t in response.templates]
        content = response.content.decode()
        assert "https://" not in content
        assert "<style" not in content
        assert re.search(r"<script(?![^>]*\bsrc=)", content) is None
        assert re.search(r"\son[a-z]+=", content) is None

    def test_login_redirects_to_next(self, client):
        user = UserFactory(password="secret-password-123")

        response = client.post(
            reverse("login"),
            {"username": user.username, "password": "secret-password-123", "next": "/fleet/"},
        )

        assert response.status_code == 302
        assert response.url == "/fleet/"
