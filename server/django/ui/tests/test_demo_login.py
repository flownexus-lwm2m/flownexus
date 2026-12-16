#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from unittest import mock

import pytest
from django.test import Client
from django.urls import reverse

from sensordata.factories import SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import SiteMembership

Role = SiteMembership.Role
LOGIN = reverse("login")
DEMO_LOGIN = reverse("demo-login")
PROFILE = reverse("fleet:profile")
PASSWORD_CHANGE = reverse("password_change")
BUTTON = "Continue as visitor"

pytestmark = pytest.mark.django_db


@pytest.fixture
def demo_user(settings):
    settings.DEMO_USER = "demo"
    user = UserFactory(username="demo")
    SiteMembershipFactory(user=user, site=SiteFactory(name="Demo"), role=Role.VIEWER)
    return user


class TestFeatureOff:
    def test_button_hidden_and_endpoint_404(self, client, settings):
        settings.DEMO_USER = ""
        UserFactory(username="demo")

        assert BUTTON not in client.get(LOGIN).content.decode()
        assert client.post(DEMO_LOGIN).status_code == 404


class TestFeatureOn:
    def test_button_visible(self, client, demo_user):
        response = client.get(LOGIN)

        assert response.status_code == 200
        assert response.context["demo_login_enabled"] is True
        assert BUTTON in response.content.decode()

    def test_post_logs_in_with_short_session(self, client, demo_user, settings):
        settings.DEMO_SESSION_AGE = 900
        with mock.patch("core.audit.log_audit") as audit:
            response = client.post(DEMO_LOGIN, {"next": "/fleet/"})

        assert response.status_code == 302
        assert response.url == "/fleet/"
        assert int(client.session["_auth_user_id"]) == demo_user.pk
        assert client.session.get_expiry_age() == 900
        assert audit.call_args.args[0] == "auth.login_succeeded"

    @pytest.mark.parametrize("next_url", ["https://evil.example/", "//evil.example/", ""])
    def test_rejects_open_redirect(self, client, demo_user, next_url):
        response = client.post(DEMO_LOGIN, {"next": next_url})

        assert response.status_code == 302
        assert response.url == "/"

    def test_get_not_allowed(self, client, demo_user):
        assert client.get(DEMO_LOGIN).status_code == 405

    def test_csrf_required(self, demo_user):
        assert Client(enforce_csrf_checks=True).post(DEMO_LOGIN).status_code == 403


def _missing(user):
    user.delete()


def _inactive(user):
    user.is_active = False
    user.save()


def _superuser(user):
    user.is_superuser = True
    user.save()


def _staff(user):
    user.is_staff = True
    user.save()


def _no_fleet_access(user):
    user.site_memberships.update(fleet_access=False)


def _inactive_site(user):
    for membership in user.site_memberships.all():
        membership.site.is_active = False
        membership.site.save()


def _operator(user):
    SiteMembershipFactory(user=user, role=Role.OPERATOR)


def _admin(user):
    SiteMembershipFactory(user=user, role=Role.ADMIN, fleet_access=False)


@pytest.mark.parametrize(
    "spoil",
    [_missing, _inactive, _superuser, _staff, _no_fleet_access, _inactive_site, _operator, _admin],
)
def test_fail_closed(client, demo_user, spoil):
    spoil(demo_user)

    response = client.get(LOGIN)
    assert response.context["demo_login_enabled"] is False
    assert BUTTON not in response.content.decode()
    assert client.post(DEMO_LOGIN).status_code == 403
    assert "_auth_user_id" not in client.session


class TestMutationBlocks:
    def test_profile_post_forbidden(self, client, demo_user):
        client.force_login(demo_user)
        password = {
            "old_password": "password123",
            "new_password1": "a-much-better-secret",
            "new_password2": "a-much-better-secret",
        }

        assert client.post(PROFILE, password).status_code == 403
        preferences = {"form": "preferences", "language": "de", "time_zone": "UTC"}
        assert client.post(PROFILE, preferences).status_code == 403
        demo_user.refresh_from_db()
        assert demo_user.check_password("password123")

    def test_profile_page_hides_forms(self, client, demo_user):
        client.force_login(demo_user)

        response = client.get(PROFILE)

        assert response.status_code == 200
        content = response.content.decode()
        assert 'id="preferences"' not in content
        assert 'name="old_password"' not in content
        assert "Visitor access" in content
        assert response.context["ui_preferences_url"] == ""

    def test_password_change_forbidden(self, client, demo_user):
        client.force_login(demo_user)

        assert client.get(PASSWORD_CHANGE).status_code == 403
        assert client.post(PASSWORD_CHANGE, {}).status_code == 403

    def test_other_users_unaffected(self, client, demo_user):
        other = SiteMembershipFactory(role=Role.VIEWER).user
        client.force_login(other)

        assert client.get(PASSWORD_CHANGE).status_code == 200
        content = client.get(PROFILE).content.decode()
        assert 'id="preferences"' in content
