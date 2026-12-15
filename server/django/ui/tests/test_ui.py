#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import html
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from django.template import Context, Template, TemplateSyntaxError
from django.template.loader import get_template
from django.test import RequestFactory
from django.urls import reverse

from sensordata.factories import (
    EndpointFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import Endpoint, SiteMembership
from sensordata.pagination import Listing, Ordering, SortKey
from ui import app_discovery, customer_apps, formatting, listing, states, version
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

    def test_stale_session_key_falls_back_to_a_site(self, client):
        membership = SiteMembershipFactory()
        client.force_login(membership.user)
        session = client.session
        session["current_site_id"] = "unassigned"
        session.save()

        client.get(reverse("fleet:index"))

        assert client.session["current_site_id"] == membership.site.id

    @pytest.mark.parametrize(
        ("next_url", "secure", "expected"),
        [
            ("https://evil.example/phish", False, "/"),
            ("http://evil.example/phish", False, "/"),
            ("//evil.example/phish", False, "/"),
            ("javascript:alert(1)", False, "/"),
            ("http://testserver/fleet/", True, "/"),
            ("/fleet/", False, "/fleet/"),
            ("http://testserver/fleet/?selected=1", False, "http://testserver/fleet/?selected=1"),
            ("https://testserver/fleet/", True, "https://testserver/fleet/"),
        ],
    )
    def test_next_url_is_validated(self, client, next_url, secure, expected):
        membership = SiteMembershipFactory()
        client.force_login(membership.user)

        response = client.post(
            reverse("ui:switch_site"),
            {"site": membership.site.id, "next": next_url},
            secure=secure,
        )

        assert response.status_code == 302
        assert response.url == expected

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
        assert "/static/sample_app/theme.css" in content
        assert "tabler-theme.min.js" not in content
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

    def test_superuser_choices_include_all_sites(self, client):
        SiteFactory(name="Alpha")
        SiteFactory(name="Beta")
        client.force_login(UserFactory(is_superuser=True))

        response = client.get(SAMPLE_URL)

        assert response.context["ui_site_choices"][0] == ("all", "All sites")
        assert "unassigned" not in dict(response.context["ui_site_choices"])
        assert response.context["ui_role_label"] == "Global admin"
        assert "data-ui-site-switcher" in response.content.decode()

    def test_client_strings_are_embedded_as_json(self, client):
        client.force_login(SiteMembershipFactory().user)

        content = client.get(SAMPLE_URL).content.decode()

        assert '<script id="ui-strings" type="application/json">' in content

    def test_non_superuser_does_not_see_django_admin_link(self, client):
        client.force_login(SiteMembershipFactory(role=SiteMembership.Role.ADMIN).user)

        response = client.get(SAMPLE_URL)

        assert response.status_code == 200
        assert reverse("admin:index") not in response.content.decode()
        assert "Django Admin" not in response.content.decode()

    def test_superuser_sees_django_admin_link(self, client):
        client.force_login(UserFactory(is_superuser=True, is_staff=True))

        response = client.get(SAMPLE_URL)

        assert response.status_code == 200
        content = response.content.decode()
        assert reverse("admin:index") in content
        assert "Django Admin" in content


class TestUiTimeTag:
    def render(self, value, extra=""):
        return Template(f"{{% load ui %}}{{% ui_time value {extra}%}}").render(
            Context({"value": value})
        )

    def test_renders_utc_fallback_and_iso_datetime(self):
        html = self.render(datetime(2026, 12, 12, 9, 30, 15, tzinfo=UTC))

        assert html == (
            '<time datetime="2026-12-12T09:30:15Z" data-ui-time="event" '
            'title="2026-12-12 09:30:15 UTC">2026-12-12 09:30:15 UTC</time>'
        )

    @pytest.mark.parametrize(
        ("kind", "expected_text"),
        [
            ("recent", "2026-12-12 09:30 UTC"),
            ("date", "2026-12-12"),
            ("clock", "09:30:15 UTC"),
        ],
    )
    def test_renders_other_kinds(self, kind, expected_text):
        html = self.render(datetime(2026, 12, 12, 9, 30, 15, tzinfo=UTC), f'"{kind}" ')

        assert f'data-ui-time="{kind}"' in html
        assert f">{expected_text}</time>" in html

    def test_unknown_kind_raises(self):
        with pytest.raises(TemplateSyntaxError):
            self.render(datetime(2026, 12, 12, 9, 30, 15, tzinfo=UTC), '"bogus" ')

    def test_none_renders_nothing(self):
        assert self.render(None) == ""


@pytest.mark.django_db
class TestHomeRedirect:
    def test_fleet_user_redirects_to_fleet(self, client):
        client.force_login(SiteMembershipFactory(fleet_access=True).user)

        response = client.get(reverse("ui:home"))

        assert response.status_code == 302
        assert response.url == reverse("fleet:index")

    def test_superuser_redirects_to_fleet(self, client):
        client.force_login(UserFactory(is_superuser=True))

        response = client.get(reverse("ui:home"))

        assert response.status_code == 302
        assert response.url == reverse("fleet:index")

    def test_customer_user_redirects_to_first_customer_app(self, client):
        client.force_login(SiteMembershipFactory(fleet_access=False).user)

        response = client.get(reverse("ui:home"))

        assert response.status_code == 302
        assert response.url == SAMPLE_URL

    def test_customer_user_without_apps_is_forbidden(self, client, monkeypatch):
        client.force_login(SiteMembershipFactory(fleet_access=False).user)
        monkeypatch.setattr(customer_apps, "installed", lambda: [])

        assert client.get(reverse("ui:home")).status_code == 403

    def test_user_without_membership_is_forbidden(self, client):
        client.force_login(UserFactory())

        assert client.get(reverse("ui:home")).status_code == 403


@pytest.mark.django_db
class TestAuthTemplates:
    def test_password_change_uses_ui_auth_base(self, client):
        user = UserFactory(password="old-password-123")
        client.force_login(user)

        response = client.get(reverse("password_change"))

        assert response.status_code == 200
        assert "ui/auth_base.html" in [t.name for t in response.templates]
        content = response.content.decode()
        assert "<style" not in content
        assert re.search(r"<script(?![^>]*\bsrc=)", content) is None

        done = client.post(
            reverse("password_change"),
            {
                "old_password": "old-password-123",
                "new_password1": "new-strong-password-456",
                "new_password2": "new-strong-password-456",
            },
            follow=True,
        )
        assert done.status_code == 200
        assert "ui/auth_base.html" in [t.name for t in done.templates]
        assert "Password changed" in done.content.decode()

    def test_logged_out_template_comes_from_ui_before_admin(self):
        template = get_template("registration/logged_out.html")

        assert Path(template.origin.name).parts[-4:] == (
            "ui",
            "templates",
            "registration",
            "logged_out.html",
        )


class TestStatesAndTemplateTags:
    def test_states_resolve_with_wait_and_context(self):
        st = states.resolve("operation", "QUEUED", wait=states.wait_for("sleeping"))
        assert (st.icon, st.tone) == ("zzz", states.Tone.SLEEPING)

        fota = states.resolve("fota", "updating", target="v2.0.0")
        assert "v2.0.0" in fota.label
        assert fota.tone == states.Tone.PROGRESS

        fallback = states.resolve("update", "FAILED")
        assert "no reason reported" in fallback.help

    def test_state_badge_variants(self):
        pill = Template('{% load ui %}{% state_badge "reachability" "online" %}').render(Context())
        assert 'class="status fnx-tone-ok"' in pill
        assert "#tabler-circle-check" in pill

        dense = Template(
            '{% load ui %}{% state_badge "operation" "AMBIGUOUS" variant="icon" %}'
        ).render(Context())
        assert 'class="fnx-st fnx-tone-unknown"' in dense
        assert '<span class="visually-hidden">Unconfirmed</span>' in dense

        with pytest.raises(TemplateSyntaxError):
            Template('{% load ui %}{% state_badge "reachability" "online" variant="bad" %}').render(
                Context()
            )

    def test_icon_accessibility_and_missing_tag(self):
        decorative = Template('{% load ui %}{% icon "cpu" %}').render(Context())
        assert 'aria-hidden="true"' in decorative
        labelled = Template('{% load ui %}{% icon "cpu" label="Device" %}').render(Context())
        assert 'role="img" aria-label="Device"' in labelled

        dash = Template("{% load ui %}{% missing %}").render(Context())
        assert 'class="fnx-muted"' in dash and "—" in dash

    @pytest.mark.parametrize(
        ("part", "total", "expected"),
        [(0, 0, "0 %"), (0, 10, "0 %"), (1, 1000, "<1 %"), (1, 200, "1 %"), (3, 4, "75 %")],
    )
    def test_percent_rounding(self, part, total, expected):
        assert formatting.percent(part, total) == expected
        rendered = Template("{% load ui %}{{ p|percent:t }}").render(
            Context({"p": part, "t": total})
        )
        assert rendered == html.escape(expected)

    def test_query_url_resets_cursor_and_clears_empty(self):
        request = RequestFactory().get("/fleet/endpoints/?q=pump&cursor=abc&state=online")
        assert (
            listing.query_url(request, state="", sort="-fw") == "/fleet/endpoints/?q=pump&sort=-fw"
        )
        url = Template('{% load ui %}{% query_url state="" sort="-fw" %}').render(
            Context({"request": request})
        )
        assert url == "/fleet/endpoints/?q=pump&amp;sort=-fw"

    def test_empty_state_sizes_and_actions(self):
        row = Template(
            '{% load ui %}{% empty_state "inbox" "Nothing" size="row" colspan=4 '
            'action_url="/x" action_label="Reset" %}'
        ).render(Context())
        assert '<td colspan="4">' in row
        assert 'href="/x"' in row and "Reset" in row

        with pytest.raises(TemplateSyntaxError):
            Template('{% load ui %}{% empty_state "inbox" "Nothing" size="bad" %}').render(
                Context()
            )


@pytest.mark.django_db
class TestListingHelpers:
    def test_period_from_params_and_validation(self):
        now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
        preset = listing.Period.from_params({"period": "7d"}, now=now)
        assert preset.start == now - timedelta(days=7)
        assert preset.error == ""

        invalid = listing.Period.from_params(
            {"period": "custom", "from": "2026-12-14T12:00:00Z", "to": "2026-12-13T12:00:00Z"}
        )
        assert invalid.error
        assert listing.parse_instant("2026-12-14T12:00:00") is None

    def test_cursor_list_falls_back_on_invalid_cursor_and_limit(self):
        for i in range(3):
            EndpointFactory(endpoint=f"ep-{i}")
        qs = Endpoint.objects.all()
        ordering = Ordering("ep", (SortKey("endpoint"), SortKey("pk")))

        req = RequestFactory().get("/fleet/endpoints/?cursor=garbage&limit=999")
        page = listing.cursor_list(req, Listing(qs, ordering))

        assert page.limit == listing.DEFAULT_LIMIT
        assert len(page.items) == 3
        assert page.next_url is None and page.previous_url is None


class TestIconSpriteAndVersion:
    def test_sprite_matches_manifest_and_covers_all_referenced_icons(self):
        repo_root = Path(__file__).resolve().parents[4]
        manifest = json.loads((repo_root / "devtools/vendor_frontend.json").read_text())
        manifest_icons = set(next(e["sprite"]["icons"] for e in manifest if "sprite" in e))
        svg_text = (
            repo_root / "server/django/staticfiles/vendor/tabler-icons/tabler-sprite.svg"
        ).read_text()
        sprite_icons = set(re.findall(r'id="tabler-([a-z0-9-]+)"', svg_text))
        assert sprite_icons == manifest_icons

        from fleet.navigation import NAVIGATION

        referenced = {ic for table in states.STATES.values() for _, ic, _, _ in table.values()}
        referenced |= {item.icon for item in NAVIGATION}
        for app_dir in ("ui", "fleet"):
            for tpl in (repo_root / "server/django" / app_dir).rglob("*.html"):
                for match in re.finditer(
                    r'\{%\s*(?:icon|empty_state)\s+"([a-z0-9-]+)"', tpl.read_text()
                ):
                    referenced.add(match.group(1))
        assert referenced <= sprite_icons

    def test_app_version_prefers_env_var(self, monkeypatch):
        version.app_version.cache_clear()
        monkeypatch.setenv("APP_VERSION", "v0.6.0-test")
        assert version.app_version() == "v0.6.0-test"
        version.app_version.cache_clear()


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
