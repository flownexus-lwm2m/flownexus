#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""UI language and time zone: profile preferences, Accept-Language, and date filters (P-017)."""

import json
import re
from datetime import UTC, datetime

import pytest
from django.urls import reverse

from core.timezones import get_zone, is_time_zone, time_zone_names
from sensordata.factories import SiteMembershipFactory
from sensordata.models import UserProfile
from ui import listing

pytestmark = pytest.mark.django_db
PROFILE = reverse("fleet:profile")
LOGIN = reverse("login")


def fleet_user(client, **profile):
    user = SiteMembershipFactory(fleet_access=True).user
    if profile:
        UserProfile.objects.create(user=user, **profile)
    client.force_login(user)
    return user


def ui_config(response):
    match = re.search(r'id="ui-config" type="application/json">(.*?)</script>', html(response))
    return json.loads(match.group(1))


def html(response):
    return response.content.decode()


class TestLanguage:
    def test_anonymous_login_page_follows_accept_language(self, client):
        response = client.get(LOGIN, headers={"accept-language": "de-DE,de;q=0.9,en;q=0.5"})
        assert response.status_code == 200
        assert response.headers["Content-Language"] == "de"
        assert '<html lang="de"' in html(response)
        assert "Bei deinem Konto anmelden" in html(response)

    def test_unsupported_accept_language_falls_back_to_english(self, client):
        response = client.get(LOGIN, headers={"accept-language": "fr-FR,fr"})
        assert response.headers["Content-Language"] == "en"
        assert "Log in to your account" in html(response)

    def test_user_without_profile_language_follows_accept_language(self, client):
        fleet_user(client, time_zone="Europe/Berlin")
        response = client.get(PROFILE, headers={"accept-language": "de"})
        assert response.headers["Content-Language"] == "de"
        assert "Sprache und Zeitzone" in html(response)

    def test_profile_language_wins_over_accept_language(self, client):
        fleet_user(client, language="en")
        response = client.get(PROFILE, headers={"accept-language": "de"})
        assert response.headers["Content-Language"] == "en"
        assert "Language and time zone" in html(response)

        UserProfile.objects.update(language="de")
        response = client.get(PROFILE, headers={"accept-language": "en"})
        assert response.headers["Content-Language"] == "de"
        assert '<html lang="de"' in html(response)
        assert "Abmelden" in html(response)
        assert "Accept-Language" in response.headers["Vary"]

    def test_profile_language_does_not_leak_to_the_next_anonymous_request(self, client):
        fleet_user(client, language="de")
        assert client.get(PROFILE).headers["Content-Language"] == "de"
        client.logout()
        assert client.get(LOGIN).headers["Content-Language"] == "en"


class TestTimeZoneContext:
    def test_profile_time_zone_is_exposed_to_ui_js(self, client):
        fleet_user(client, time_zone="America/New_York")
        response = client.get(PROFILE)
        assert ui_config(response) == {"timeZone": "America/New_York"}
        assert response.context["ui_time_zone"] == "America/New_York"

    def test_without_profile_the_browser_zone_applies(self, client):
        fleet_user(client)
        response = client.get(PROFILE)
        assert ui_config(response) == {"timeZone": ""}
        assert "data-st-tz" in html(response)

    def test_time_zone_helpers(self):
        assert is_time_zone("Europe/Berlin")
        assert not is_time_zone("Mars/Base")
        assert not is_time_zone("")
        assert get_zone("Mars/Base") is None
        names = time_zone_names()
        assert names[0] == "UTC"
        assert "Europe/Berlin" in names
        assert "US/Eastern" not in names


def period(start, end, tz=None):
    params = {"period": "custom", "from": start, "to": end}
    if tz:
        params["tz"] = tz
    return listing.Period.from_params(params)


class TestPeriodTimeZone:
    def test_local_times_use_the_tz_parameter(self):
        p = period("2026-12-15T00:00", "2026-12-15T23:59:59", tz="Europe/Berlin")
        assert p.start == datetime(2026, 12, 14, 23, 0, tzinfo=UTC)
        assert p.end == datetime(2026, 12, 15, 22, 59, 59, tzinfo=UTC)

    def test_profile_zone_is_the_default_and_tz_wins(self):
        start = listing.Period.from_params(
            {"period": "custom", "from": "2026-07-01T00:00"}, default_zone="Asia/Tokyo"
        ).start
        assert start == datetime(2026, 6, 30, 15, 0, tzinfo=UTC)
        start = listing.Period.from_params(
            {"period": "custom", "from": "2026-07-01T00:00", "tz": "UTC"},
            default_zone="Asia/Tokyo",
        ).start
        assert start == datetime(2026, 7, 1, tzinfo=UTC)

    def test_invalid_tz_falls_back_and_instants_keep_their_offset(self):
        p = period("2026-12-15T00:00", "2026-12-15T12:00:00+05:00", tz="Mars/Base")
        assert p.start == datetime(2026, 12, 15, tzinfo=UTC)
        assert p.end == datetime(2026, 12, 15, 7, 0, tzinfo=UTC)

    def test_spring_forward_day_has_23_hours(self):
        p = period("2026-03-29T00:00", "2026-03-30T00:00", tz="Europe/Berlin")
        assert p.start == datetime(2026, 3, 28, 23, 0, tzinfo=UTC)
        assert p.end == datetime(2026, 3, 29, 22, 0, tzinfo=UTC)
        assert (p.end - p.start).total_seconds() == 23 * 3600

    def test_fall_back_day_has_25_hours(self):
        p = period("2026-10-25T00:00", "2026-10-26T00:00", tz="Europe/Berlin")
        assert (p.end - p.start).total_seconds() == 25 * 3600

    def test_gap_and_overlap_resolve_to_the_offset_before_the_change(self):
        gap = period("2026-03-29T02:30", "", tz="Europe/Berlin")
        assert gap.start == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
        overlap = period("2026-10-25T02:30", "", tz="Europe/Berlin")
        assert overlap.start == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)

    def test_reset_clears_tz(self, client):
        fleet_user(client)
        response = client.get(
            reverse("fleet:operations"),
            {"period": "custom", "from": "2026-12-15T00:00", "tz": "Europe/Berlin"},
        )
        assert "tz=" not in response.context["ops"].reset_url
