#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Settings (Members, API tokens, Sites & Users, Audit) and Profile (P-004 step 3.6)."""

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from api.models import ApiToken, hash_token
from fleet.test_endpoints import HOSTILE, use_site
from sensordata.factories import EndpointFactory, SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import Endpoint, Site, SiteMembership, UserProfile
from ui.views import ALL_SITES_KEY

Role = SiteMembership.Role
User = get_user_model()
pytestmark = pytest.mark.django_db

MEMBERS = reverse("fleet:settings")
TOKENS = reverse("fleet:settings-tokens")
SITES = reverse("fleet:settings-sites")
AUDIT = reverse("fleet:settings-audit")
PROFILE = reverse("fleet:profile")


def html(response):
    return response.content.decode()


def member(site, role=Role.VIEWER, **user):
    return SiteMembershipFactory(site=site, role=role, user=UserFactory(**user))


@pytest.fixture
def site():
    return SiteFactory(name="Depot")


@pytest.fixture
def admin(client, site):
    membership = member(site, Role.ADMIN, username="alex")
    client.force_login(membership.user)
    return membership


@pytest.fixture
def superuser(client):
    user = UserFactory(username="root", is_superuser=True)
    client.force_login(user)
    return user


def token(site, name="CI", **fields):
    item = ApiToken(site=site, name=name, **fields)
    item.generate_key()
    item.save()
    return item


class TestAccess:
    @pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR])
    def test_below_admin_sees_403_empty_state(self, client, site, role):
        client.force_login(member(site, role).user)

        for url in (MEMBERS, TOKENS, AUDIT):
            response = client.get(url)
            assert response.status_code == 403
            assert "Settings need the Admin role" in html(response)

    @pytest.mark.parametrize(
        ("url_name", "data"),
        [
            ("fleet:member-save", {"role": "VIEWER"}),
            ("fleet:member-remove", {"membership": "1"}),
            ("fleet:token-create", {"name": "x", "scope": "read"}),
            ("fleet:token-revoke", {"token": "1"}),
        ],
    )
    def test_operator_cannot_change_members_or_tokens(self, client, site, url_name, data):
        client.force_login(member(site, Role.OPERATOR).user)

        assert client.post(reverse(url_name), data).status_code == 403

    @pytest.mark.parametrize(
        "url_name",
        ["fleet:site-create", "fleet:site-edit", "fleet:user-create", "fleet:user-superuser"],
    )
    def test_site_admin_cannot_manage_sites_and_users(self, client, admin, url_name):
        assert client.get(SITES).status_code == 404
        assert client.post(reverse(url_name), {"name": "x"}).status_code == 403

    def test_tabs_of_admin_and_superuser(self, client, admin, site):
        content = html(client.get(MEMBERS))
        assert 'data-ui-tab="members"' in content
        assert 'data-ui-tab="tokens"' in content
        assert 'data-ui-tab="sites"' not in content
        assert 'aria-current="page"' in content

        client.force_login(UserFactory(is_superuser=True))
        use_site(client, site.id)
        assert 'data-ui-tab="sites"' in html(client.get(MEMBERS))

    def test_audit_is_a_placeholder(self, client, admin):
        response = client.get(AUDIT)

        assert response.status_code == 200
        assert "The audit log is not available here yet" in html(response)
        assert "Soon" in html(response)


class TestMembers:
    def test_admins_first_then_name_and_own_row_has_no_actions(self, client, admin, site):
        member(site, Role.VIEWER, username="aaron")
        member(site, Role.ADMIN, username="zoe")
        member(site, Role.OPERATOR, username=HOSTILE)
        member(SiteFactory(), Role.ADMIN, username="elsewhere")

        response = client.get(MEMBERS)

        rows = [m.user.username for m in response.context["rows"]]
        assert rows == ["alex", "zoe", HOSTILE, "aaron"]
        content = html(response)
        assert HOSTILE not in content
        assert "&lt;img" in content
        assert "Another admin or a superuser changes your own membership" in content
        assert f'data-membership="{admin.pk}"' not in content

    def test_filters(self, client, admin, site):
        member(site, Role.VIEWER, username="tom", email="tom@acme.test")
        member(site, Role.OPERATOR, username="maria")

        assert [
            m.user.username for m in client.get(MEMBERS, {"q": "ACME.test"}).context["rows"]
        ] == ["tom"]
        assert [
            m.user.username for m in client.get(MEMBERS, {"role": "OPERATOR"}).context["rows"]
        ] == ["maria"]
        assert len(client.get(MEMBERS, {"role": "bogus"}).context["rows"]) == 3

    def test_add_change_and_remove(self, client, admin, site):
        user = UserFactory(username="new")
        assert user in client.get(MEMBERS).context["candidates"]

        response = client.post(
            reverse("fleet:member-save"),
            {"user": user.pk, "role": "OPERATOR", "fleet_access": "on", "next": MEMBERS},
        )
        assert response.status_code == 302
        membership = SiteMembership.objects.get(user=user, site=site)
        assert (membership.role, membership.fleet_access) == (Role.OPERATOR, True)

        client.post(reverse("fleet:member-save"), {"membership": membership.pk, "role": "ADMIN"})
        membership.refresh_from_db()
        assert (membership.role, membership.fleet_access) == (Role.ADMIN, False)

        client.post(reverse("fleet:member-remove"), {"membership": membership.pk})
        assert not SiteMembership.objects.filter(pk=membership.pk).exists()

    def test_adding_an_existing_member_reopens_the_dialog(self, client, admin, site):
        existing = member(site)

        response = client.post(
            reverse("fleet:member-save"), {"user": existing.user.pk, "role": "VIEWER"}
        )

        assert response.status_code == 400
        content = html(response)
        assert "data-ui-open" in content
        assert "Choose a user without a membership." in content

    def test_own_and_foreign_memberships_are_protected(self, client, admin):
        assert (
            client.post(
                reverse("fleet:member-save"), {"membership": admin.pk, "role": "VIEWER"}
            ).status_code
            == 403
        )
        assert (
            client.post(reverse("fleet:member-remove"), {"membership": admin.pk}).status_code == 403
        )
        foreign = member(SiteFactory())
        assert (
            client.post(reverse("fleet:member-remove"), {"membership": foreign.pk}).status_code
            == 404
        )
        assert (
            client.post(
                reverse("fleet:member-save"), {"membership": "bad", "role": "VIEWER"}
            ).status_code
            == 404
        )
        assert client.post(reverse("fleet:member-remove"), {"membership": "bad"}).status_code == 404

    def test_all_sites_is_read_only_and_lists_only_administered_sites(self, client, site):
        user = member(site, Role.ADMIN, username="alex").user
        viewer_site = SiteFactory(name="Viewer site")
        SiteMembershipFactory(user=user, site=viewer_site, role=Role.VIEWER)
        member(viewer_site, username="hidden")
        member(site, username="shown")
        client.force_login(user)
        use_site(client, ALL_SITES_KEY)

        response = client.get(MEMBERS)

        assert response.status_code == 200
        assert {m.user.username for m in response.context["rows"]} == {"alex", "shown"}
        assert not response.context["writable"]
        assert "Add member" not in html(response)
        assert "<th>Site</th>" in html(response)
        assert client.post(reverse("fleet:member-save"), {"role": "VIEWER"}).status_code == 403


class TestTokens:
    def test_create_shows_the_raw_token_once(self, client, admin, site):
        response = client.post(
            reverse("fleet:token-create"),
            {"name": "CI <pipeline>", "scope": "read+write", "expires": "90"},
        )

        assert response.status_code == 200
        assert response["Cache-Control"] == "no-store"
        raw = response.context["created"]["raw"]
        created = ApiToken.objects.get()
        assert created.key_hash == hash_token(raw)
        assert (created.site, created.scope, created.created_by) == (site, "read+write", admin.user)
        assert timedelta(days=89) < created.expires_at - timezone.now() <= timedelta(days=90)
        content = html(response)
        assert content.count(raw) == 2
        assert f'curl -H "Authorization: Bearer {raw}"' in content
        assert "CI &lt;pipeline&gt;" in content
        assert "Authorization: Bearer &lt;token&gt;" in content
        assert raw not in html(client.get(TOKENS))

    def test_never_expires_and_invalid_name(self, client, admin):
        client.post(
            reverse("fleet:token-create"), {"name": "forever", "scope": "read", "expires": ""}
        )
        assert ApiToken.objects.get().expires_at is None

        response = client.post(reverse("fleet:token-create"), {"name": " ", "scope": "read"})
        assert response.status_code == 400
        assert "Enter what the token is used for." in html(response)
        assert ApiToken.objects.count() == 1

    def test_list_states_and_inactive_filter(self, client, admin, site):
        now = timezone.now()
        token(site, "active", expires_at=now + timedelta(days=90))
        token(site, "expiring", expires_at=now + timedelta(days=3, hours=1))
        token(site, "expired", expires_at=now - timedelta(days=1))
        token(site, "revoked", revoked_at=now)
        token(SiteFactory(), "other site")

        response = client.get(TOKENS)
        states = {row.token.name: row.state for row in response.context["rows"]}
        assert states == {"active": "active", "expiring": "expiring"}
        content = html(response)
        assert "Expires in 4 days" in content
        assert "via CLI" in content

        rows = client.get(TOKENS, {"inactive": "1"}).context["rows"]
        assert [row.token.name for row in rows][2:] == ["revoked", "expired"]
        assert [row.token.name for row in client.get(TOKENS, {"q": "expir"}).context["rows"]] == [
            "expiring"
        ]

    def test_revoke(self, client, admin, site):
        mine = token(site)
        foreign = token(SiteFactory())

        assert client.post(reverse("fleet:token-revoke"), {"token": mine.pk}).status_code == 302
        mine.refresh_from_db()
        assert mine.revoked_at is not None
        assert not mine.is_usable()
        assert client.post(reverse("fleet:token-revoke"), {"token": foreign.pk}).status_code == 404
        assert client.post(reverse("fleet:token-revoke"), {"token": "bad"}).status_code == 404


class TestSitesAndUsers:
    def test_page_lists_sites_users_and_default_site(self, client, superuser, site):
        EndpointFactory(endpoint="loose")
        EndpointFactory(site=site, endpoint="placed")
        member(site, Role.ADMIN, username=HOSTILE)
        token(site)
        token(site, "revoked", revoked_at=timezone.now())
        use_site(client, ALL_SITES_KEY)

        response = client.get(SITES)

        assert response.status_code == 200
        default, row = response.context["sites"]
        assert default.is_default
        assert (row.endpoint_count, row.member_count, row.token_count) == (1, 1, 1)
        content = html(response)
        assert "1 endpoint is in the default site Default" in content
        assert HOSTILE not in content
        assert f'data-from="{default.pk}">' in content
        assert 'value="loose"' in content

    def test_create_site(self, client, superuser, site):
        response = client.post(reverse("fleet:site-create"), {"name": "depot"})
        assert response.status_code == 400
        assert "A site with this name exists." in html(response)

        client.post(reverse("fleet:site-create"), {"name": "Hamburg", "description": "North"})
        assert Site.objects.get(name="Hamburg").description == "North"

    def test_edit_site(self, client, superuser, site):
        other = Site.objects.create(name="Hamburg")
        edit_url = reverse("fleet:site-edit")
        assert client.post(edit_url, {"site": "bad", "name": "x"}).status_code == 404

        response = client.post(edit_url, {"site": other.pk, "name": "DEPOT"})
        assert response.status_code == 400
        content = html(response)
        assert "A site with this name exists." in content
        assert 'id="st-site-edit-dialog"' in content and "data-ui-open" in content
        other.refresh_from_db()
        assert other.name == "Hamburg"

        with mock.patch("core.audit.log_audit") as log:
            client.post(edit_url, {"site": other.pk, "name": "Bremen", "description": "West"})
        other.refresh_from_db()
        assert (other.name, other.description) == ("Bremen", "West")
        assert log.call_args.args[0] == "admin.site_renamed"
        assert log.call_args.kwargs["old_site_name"] == "Hamburg"

        with mock.patch("core.audit.log_audit") as log:
            client.post(edit_url, {"site": other.pk, "name": "Bremen", "description": ""})
        assert not log.called

    def test_create_user_with_first_membership(self, client, superuser, site):
        response = client.post(
            reverse("fleet:user-create"),
            {"username": "new-hire", "password1": "1234", "password2": "1234"},
        )
        assert response.status_code == 400
        content = html(response)
        assert "data-ui-open" in content
        assert 'id="st-user-fleet" data-st-membership checked disabled' in content
        assert not User.objects.filter(username="new-hire").exists()

        password = "correct-horse-battery"
        client.post(
            reverse("fleet:user-create"),
            {
                "username": "new-hire",
                "email": "new@example.com",
                "password1": password,
                "password2": password,
                "site": site.pk,
                "role": "OPERATOR",
            },
        )
        user = User.objects.get(username="new-hire")
        assert user.check_password(password)
        assert not user.is_superuser
        membership = user.site_memberships.get()
        assert (membership.site, membership.role, membership.fleet_access) == (
            site,
            Role.OPERATOR,
            False,
        )

    def test_create_user_without_site(self, client, superuser):
        password = "strong-password-123"
        response = client.post(
            reverse("fleet:user-create"),
            {
                "username": "no-site-operator",
                "email": "operator@example.com",
                "password1": password,
                "password2": password,
                "site": "",
            },
        )
        assert response.status_code == 302
        user = User.objects.get(username="no-site-operator")
        assert user.check_password(password)
        assert not user.site_memberships.exists()
        assert not user.is_superuser

    def test_move_endpoints(self, client, superuser, site, django_capture_on_commit_callbacks):
        other = SiteFactory(name="Other")
        loose = EndpointFactory(endpoint="loose")
        placed = EndpointFactory(site=site, endpoint="placed")
        stays = EndpointFactory(site=other, endpoint="stays")
        move = reverse("fleet:endpoints-move")

        with (
            mock.patch("fleet.administration.publish_site_transfer") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            client.post(
                move,
                {"source": Site.default().pk, "target": site.pk, "endpoints": ["loose", "stays"]},
            )
        publish.assert_called_once_with([loose.pk], Site.default().pk, site.pk)
        loose.refresh_from_db()
        stays.refresh_from_db()
        assert (loose.site, stays.site) == (site, other)

        with (
            mock.patch("fleet.administration.publish_site_transfer") as publish,
            django_capture_on_commit_callbacks(execute=True),
        ):
            client.post(
                move, {"source": site.pk, "target": other.pk, "endpoints": ["placed", "loose"]}
            )
        assert publish.call_count == 1
        moved_ids, old_id, new_id = publish.call_args.args
        assert set(moved_ids) == {placed.pk, loose.pk}
        assert (old_id, new_id) == (site.pk, other.pk)
        assert set(Endpoint.objects.filter(site=other).values_list("endpoint", flat=True)) == {
            "placed",
            "loose",
            "stays",
        }

        response = client.post(
            move, {"source": other.pk, "target": other.pk, "endpoints": ["stays"]}, follow=True
        )
        assert "Choose a site other than the source." in html(response)
        placed.refresh_from_db()
        assert placed.site == other

    def test_superuser_rights(self, client, superuser):
        password = "correct-horse-battery"
        data = {"username": "pat", "password1": password, "password2": password}
        client.post(reverse("fleet:user-create"), {**data, "is_superuser": "on"})
        user = User.objects.get(username="pat")
        assert (user.is_superuser, user.is_staff) == (True, True)

        url = reverse("fleet:user-superuser")
        with mock.patch("fleet.administration.log_audit") as audit:
            client.post(url, {"user": user.pk, "superuser": ""})
        user.refresh_from_db()
        assert (user.is_superuser, user.is_staff) == (False, True)
        assert audit.call_args.args[0] == "admin.superuser_revoked"

        assert client.post(url, {"user": superuser.pk, "superuser": ""}).status_code == 403
        superuser.refresh_from_db()
        assert superuser.is_superuser

    def test_empty_overview_and_endpoints_link_to_sites_tab(self, client, superuser, site):
        use_site(client, site.id)
        for url_name in ("fleet:index", "fleet:endpoints"):
            content = html(client.get(reverse(url_name)))
            assert f'href="{SITES}"' in content


class TestSiteAdminMoves:
    MOVE = reverse("fleet:endpoints-move")

    def test_admin_of_both_sites_moves_endpoints(self, client, admin, site):
        default = Site.default()
        member(default, Role.ADMIN, username="other-admin")
        SiteMembershipFactory(site=default, user=admin.user, role=Role.ADMIN, fleet_access=True)
        loose = EndpointFactory(endpoint="loose")
        use_site(client, default.id)

        content = html(client.get(reverse("fleet:endpoints")))
        assert "Move to site…" in content
        assert f'<option value="{site.pk}">Depot</option>' in content

        response = client.post(
            self.MOVE,
            {
                "source": default.pk,
                "target": site.pk,
                "endpoints": ["loose"],
                "next": "/fleet/endpoints/",
            },
        )
        assert response.status_code == 302
        assert response.url == "/fleet/endpoints/"
        loose.refresh_from_db()
        assert loose.site == site

    @pytest.mark.parametrize("default_role", [None, Role.OPERATOR])
    def test_admin_of_one_site_cannot_move(self, client, admin, site, default_role):
        default = Site.default()
        if default_role:
            SiteMembershipFactory(
                site=default, user=admin.user, role=default_role, fleet_access=True
            )
        loose = EndpointFactory(endpoint="loose")
        placed = EndpointFactory(endpoint="placed", site=site)

        for source, target, name in ((default, site, "loose"), (site, default, "placed")):
            response = client.post(
                self.MOVE, {"source": source.pk, "target": target.pk, "endpoints": [name]}
            )
            assert response.status_code == 403
        loose.refresh_from_db()
        placed.refresh_from_db()
        assert (loose.site, placed.site) == (default, site)


class TestProfile:
    def test_account_and_memberships(self, client, site):
        membership = member(site, Role.OPERATOR, username=HOSTILE, email="me@example.com")
        SiteMembershipFactory(
            user=membership.user, site=SiteFactory(name="Apps"), fleet_access=False
        )
        client.force_login(membership.user)
        use_site(client, site.id)

        response = client.get(PROFILE)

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
            PROFILE, {"old_password": "nope", "new_password1": "x", "new_password2": "x"}
        )
        assert wrong.status_code == 400
        same = client.post(
            PROFILE,
            {
                "old_password": "password123",
                "new_password1": "password123",
                "new_password2": "password123",
            },
        )
        assert "Choose a password you did not use here." in html(same)

        new = "a-much-better-secret"
        response = client.post(
            PROFILE, {"old_password": "password123", "new_password1": new, "new_password2": new}
        )
        assert response.status_code == 302
        user.refresh_from_db()
        assert user.check_password(new)
        assert client.get(PROFILE).status_code == 200

    def test_profile_requires_login(self, client):
        get_resp = client.get(PROFILE)
        assert get_resp.status_code == 302
        assert reverse("login") in get_resp.url

        post_resp = client.post(PROFILE, {})
        assert post_resp.status_code == 302
        assert reverse("login") in post_resp.url


class TestProfilePreferences:
    def test_form_offers_browser_default_languages_and_zones(self, client, site):
        client.force_login(member(site).user)
        response = client.get(PROFILE)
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
            PROFILE, {"form": "preferences", "language": "de", "time_zone": "Europe/Berlin"}
        )
        assert response.status_code == 302
        profile = UserProfile.objects.get(user=user)
        assert (profile.language, profile.time_zone) == ("de", "Europe/Berlin")

        page = html(client.get(PROFILE))
        assert "Sprache und Zeitzone gespeichert." in page
        assert '<option value="Europe/Berlin" selected>' in page
        assert '<option value="de" selected lang="de">' in page

    def test_empty_values_return_to_browser_defaults(self, client, site):
        user = member(site).user
        UserProfile.objects.create(user=user, language="de", time_zone="Asia/Tokyo")
        client.force_login(user)
        response = client.post(
            PROFILE,
            {"form": "preferences", "language": "", "time_zone": ""},
            headers={"accept-language": "en"},
        )
        assert response.status_code == 302
        profile = UserProfile.objects.get(user=user)
        assert (profile.language, profile.time_zone) == (None, None)
        assert "Language and time zone saved." in html(client.get(PROFILE))

    @pytest.mark.parametrize(
        "data", [{"language": "fr"}, {"time_zone": "Mars/Base"}, {"time_zone": "US/Eastern"}]
    )
    def test_invalid_values_are_rejected(self, client, site, data):
        user = member(site).user
        client.force_login(user)
        response = client.post(PROFILE, {"form": "preferences", **data})
        assert response.status_code == 400
        assert "is-invalid" in html(response)
        assert not UserProfile.objects.filter(user=user).exclude(language=None).exists()

    def test_password_form_still_works_beside_preferences(self, client, site):
        user = member(site).user
        client.force_login(user)
        response = client.post(
            PROFILE, {"old_password": "nope", "new_password1": "x", "new_password2": "x"}
        )
        assert response.status_code == 400
        assert not UserProfile.objects.filter(user=user).exists()

    def test_user_menu_links_to_preferences_with_current_language(self, client, site):
        client.force_login(member(site).user)
        page = html(client.get(PROFILE, headers={"accept-language": "de"}))
        assert f'href="{PROFILE}#preferences"' in page
        assert '<span class="ms-auto ps-3 small text-secondary" lang="de">Deutsch</span>' in page
