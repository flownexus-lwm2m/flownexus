#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Account page: password, language, time zone, and memberships of every signed-in user."""

from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse

from sensordata.factories import SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import SiteMembership, UserProfile

Role = SiteMembership.Role
pytestmark = pytest.mark.django_db

ACCOUNT = reverse("account")
SAMPLE_URL = "/apps/sample/"
HOSTILE = '<img src=x onerror="alert(1)">'


def html(response):
    return response.content.decode()


def member(site, role=Role.VIEWER, fleet_access=True, **user):
    return SiteMembershipFactory(
        site=site, role=role, fleet_access=fleet_access, user=UserFactory(**user)
    )


def use_site(client, key):
    session = client.session
    session["current_site_id"] = key
    session.save()


@pytest.fixture
def site():
    return SiteFactory(name="Depot")


class TestAccount:
    def test_account_and_memberships(self, client, site):
        membership = member(site, Role.OPERATOR, username=HOSTILE, email="me@example.com")
        SiteMembershipFactory(
            user=membership.user, site=SiteFactory(name="Apps"), fleet_access=False
        )
        client.force_login(membership.user)
        use_site(client, site.id)

        response = client.get(ACCOUNT)

        assert response.status_code == 200
        content = html(response)
        assert HOSTILE not in content
        assert "me@example.com" in content
        assert [m.site.name for m in response.context["memberships"]] == ["Apps", "Depot"]
        assert "Apps only" in content
        assert "As a superuser" not in content

    def test_password_change(self, client, site):
        user = member(site).user
        client.force_login(user)

        wrong = client.post(
            ACCOUNT, {"old_password": "nope", "new_password1": "x", "new_password2": "x"}
        )
        assert wrong.status_code == 400
        same = client.post(
            ACCOUNT,
            {
                "old_password": "password123",
                "new_password1": "password123",
                "new_password2": "password123",
            },
        )
        assert "Choose a password you did not use here." in html(same)

        new = "a-much-better-secret"
        response = client.post(
            ACCOUNT, {"old_password": "password123", "new_password1": new, "new_password2": new}
        )
        assert response.status_code == 302
        user.refresh_from_db()
        assert user.check_password(new)
        assert client.get(ACCOUNT).status_code == 200

    def test_profile_requires_login(self, client):
        get_resp = client.get(ACCOUNT)
        assert get_resp.status_code == 302
        assert reverse("login") in get_resp.url

        post_resp = client.post(ACCOUNT, {})
        assert post_resp.status_code == 302
        assert reverse("login") in post_resp.url


class TestAccountPreferences:
    def test_form_offers_browser_default_languages_and_zones(self, client, site):
        client.force_login(member(site).user)
        response = client.get(ACCOUNT)
        form = response.context["preferences_form"]
        assert list(form.fields["language"].choices) == [
            ("", "Browser default"),
            ("en", "English"),
            ("de", "Deutsch"),
            ("zh-hans", "简体中文"),
        ]
        zones = [value for value, _ in form.fields["time_zone"].choices]
        assert zones[:2] == ["", "UTC"] and "Europe/Berlin" in zones
        assert not UserProfile.objects.exists()

    def test_save_applies_from_the_next_request(self, client, site):
        user = member(site).user
        client.force_login(user)
        response = client.post(
            ACCOUNT, {"form": "preferences", "language": "de", "time_zone": "Europe/Berlin"}
        )
        assert response.status_code == 302
        profile = UserProfile.objects.get(user=user)
        assert (profile.language, profile.time_zone) == ("de", "Europe/Berlin")

        page = html(client.get(ACCOUNT))
        assert "Sprache und Zeitzone gespeichert." in page
        assert '<option value="Europe/Berlin" selected>' in page
        assert '<option value="de" selected lang="de">' in page

    def test_empty_values_return_to_browser_defaults(self, client, site):
        user = member(site).user
        UserProfile.objects.create(user=user, language="de", time_zone="Asia/Tokyo")
        client.force_login(user)
        response = client.post(
            ACCOUNT,
            {"form": "preferences", "language": "", "time_zone": ""},
            headers={"accept-language": "en"},
        )
        assert response.status_code == 302
        profile = UserProfile.objects.get(user=user)
        assert (profile.language, profile.time_zone) == (None, None)
        assert "Language and time zone saved." in html(client.get(ACCOUNT))

    @pytest.mark.parametrize(
        "data", [{"language": "fr"}, {"time_zone": "Mars/Base"}, {"time_zone": "US/Eastern"}]
    )
    def test_invalid_values_are_rejected(self, client, site, data):
        user = member(site).user
        client.force_login(user)
        response = client.post(ACCOUNT, {"form": "preferences", **data})
        assert response.status_code == 400
        assert "is-invalid" in html(response)
        assert not UserProfile.objects.filter(user=user).exclude(language=None).exists()

    def test_password_form_still_works_beside_preferences(self, client, site):
        user = member(site).user
        client.force_login(user)
        response = client.post(
            ACCOUNT, {"old_password": "nope", "new_password1": "x", "new_password2": "x"}
        )
        assert response.status_code == 400
        assert not UserProfile.objects.filter(user=user).exists()

    def test_user_menu_links_to_preferences_with_current_language(self, client, site):
        client.force_login(member(site).user)
        page = html(client.get(ACCOUNT, headers={"accept-language": "de"}))
        assert f'href="{ACCOUNT}#preferences"' in page
        assert '<span class="ms-auto ps-3 small text-secondary" lang="de">Deutsch</span>' in page


class TestAppsOnlyMember:
    """A site member without fleet access uses the same page."""

    @pytest.fixture
    def apps_user(self, client, site):
        user = member(site, fleet_access=False, username="ada").user
        client.force_login(user)
        return user

    def test_get(self, client, apps_user):
        response = client.get(ACCOUNT)
        assert response.status_code == 200
        content = html(response)
        assert 'id="preferences"' in content
        assert 'name="old_password"' in content
        assert "Apps only" in content
        assert reverse("ui:switch_site") not in content
        assert reverse("fleet:index") not in content

    def test_save_language_and_time_zone(self, client, apps_user):
        response = client.post(
            ACCOUNT, {"form": "preferences", "language": "de", "time_zone": "Europe/Berlin"}
        )
        assert response.status_code == 302
        assert response.url == ACCOUNT
        profile = UserProfile.objects.get(user=apps_user)
        assert (profile.language, profile.time_zone) == ("de", "Europe/Berlin")
        assert "Sprache und Zeitzone gespeichert." in html(client.get(ACCOUNT))

    def test_change_password(self, client, apps_user):
        new = "a-much-better-secret"
        with mock.patch("ui.views.log_audit") as audit:
            response = client.post(
                ACCOUNT,
                {"old_password": "password123", "new_password1": new, "new_password2": new},
            )
        assert response.status_code == 302
        apps_user.refresh_from_db()
        assert apps_user.check_password(new)
        assert audit.call_args.args[0] == "auth.password_changed"
        assert client.get(ACCOUNT).status_code == 200

    def test_user_menu_offers_profile_and_language(self, client, apps_user):
        content = html(client.get(SAMPLE_URL))
        assert f'href="{ACCOUNT}"' in content
        assert f'href="{ACCOUNT}#preferences"' in content
        assert reverse("password_change") not in content

    def test_only_own_profile_changes(self, client, apps_user, site):
        other = member(site, username="bob").user
        UserProfile.objects.create(user=other, language="en", time_zone="UTC")
        client.post(
            ACCOUNT,
            {"form": "preferences", "language": "de", "time_zone": "Asia/Tokyo", "user": other.pk},
        )
        other_profile = UserProfile.objects.get(user=other)
        assert (other_profile.language, other_profile.time_zone) == ("en", "UTC")
        assert UserProfile.objects.get(user=apps_user).time_zone == "Asia/Tokyo"

    def test_lists_only_own_active_memberships(self, client, apps_user, site):
        member(SiteFactory(name="Elsewhere"), username="carol")
        SiteMembershipFactory(
            user=apps_user, site=SiteFactory(name="Closed", is_active=False), fleet_access=False
        )
        response = client.get(ACCOUNT)
        assert [m.site.name for m in response.context["memberships"]] == ["Depot"]
        assert "Elsewhere" not in html(response)


class TestAccessAndRedirects:
    def test_user_without_membership_can_open(self, client):
        client.force_login(UserFactory())
        response = client.get(ACCOUNT)
        assert response.status_code == 200
        assert "You are not a member of any site yet" in html(response)

    def test_csrf_is_enforced(self, site):
        csrf_client = Client(enforce_csrf_checks=True)
        user = member(site).user
        csrf_client.force_login(user)
        response = csrf_client.post(ACCOUNT, {"form": "preferences", "language": "de"})
        assert response.status_code == 403
        assert not UserProfile.objects.filter(user=user, language="de").exists()

    def test_fleet_profile_redirects_permanently(self, client, site):
        client.force_login(member(site).user)
        response = client.get(reverse("fleet:profile"))
        assert response.status_code == 301
        assert response.url == ACCOUNT

    def test_fleet_profile_redirect_ignores_query(self, client, site):
        client.force_login(member(site).user)
        response = client.get(reverse("fleet:profile") + "?next=https://evil.example/")
        assert response.url == ACCOUNT

    def test_anonymous_fleet_profile_goes_to_login(self, client):
        response = client.get(reverse("fleet:profile"))
        assert response.status_code == 302
        assert reverse("login") in response.url
