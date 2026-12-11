#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import re

import pytest
from django.urls import reverse

from sensordata.factories import SiteFactory, SiteMembershipFactory, UserFactory
from sensordata.models import SiteMembership


@pytest.mark.django_db
class TestFleetAccess:
    def test_anonymous_redirects_to_login(self, client):
        response = client.get(reverse("fleet:index"))

        assert response.status_code == 302
        assert response.url.startswith(reverse("login"))

    def test_site_admin_is_forbidden(self, client):
        user = UserFactory()
        SiteMembershipFactory(
            user=user,
            site=SiteFactory(),
            role=SiteMembership.Role.ADMIN,
            can_view_overview=True,
            can_manage_devices=True,
        )
        client.force_login(user)

        assert client.get(reverse("fleet:index")).status_code == 403

    def test_staff_without_superuser_is_forbidden(self, client):
        client.force_login(UserFactory(is_staff=True))

        assert client.get(reverse("fleet:index")).status_code == 403

    def test_superuser_sees_placeholder(self, client):
        client.force_login(UserFactory(is_superuser=True, is_staff=True))

        response = client.get(reverse("fleet:index"))

        assert response.status_code == 200
        assert "fleet/base.html" in [t.name for t in response.templates]
        content = response.content.decode()
        assert "/static/vendor/tabler/tabler.min.css" in content
        assert "/static/vendor/htmx/htmx.min.js" in content
        assert "https://" not in content
        assert "<style" not in content
        assert re.search(r"<script(?![^>]*\bsrc=)", content) is None
        assert re.search(r"\son[a-z]+=", content) is None
