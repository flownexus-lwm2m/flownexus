#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import base64
import runpy
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.urls import reverse

import core.settings as core_settings_module
from core.permissions import LESHAN_TOKEN_HEADER
from sensordata.factories import EndpointFactory, ResourceFactory, UserFactory
from sensordata.models import ResourceType

SETTINGS_PATH = Path(core_settings_module.__file__)
INGEST_URL_NAMES = (
    "post-registration-event",
    "post-single-resource",
    "post-composite-resource",
    "post-timestamped-resource",
)
VALID_PROD_ENV = {
    "DJANGO_DEBUG": "False",
    "DJANGO_SECRET_KEY": "prod-secret-key-value",
    "FLOWNEXUS_LESHAN_TOKEN": "valid-token",
    "POSTGRES_PASSWORD": "prod-postgres-password",
    "DJANGO_ALLOWED_HOSTS": "dashboard.example.org,localhost",
}


@pytest.mark.django_db
class TestIngestTokenAuth:
    @pytest.mark.parametrize("url_name", INGEST_URL_NAMES)
    @pytest.mark.parametrize("token", [None, "wrong-token", "tökén-invalid"])
    def test_rejects_missing_and_invalid_tokens(self, client, url_name, token):
        headers = {LESHAN_TOKEN_HEADER: token} if token is not None else {}
        resp = client.post(reverse(url_name), {}, content_type="application/json", headers=headers)
        assert resp.status_code == 403

    @pytest.mark.parametrize("url_name", INGEST_URL_NAMES)
    def test_fails_closed_when_leshan_token_empty(self, client, settings, url_name):
        settings.LESHAN_TOKEN = ""
        resp = client.post(
            reverse(url_name),
            {},
            content_type="application/json",
            headers={LESHAN_TOKEN_HEADER: ""},
        )
        assert resp.status_code == 403

    @pytest.mark.parametrize("url_name", INGEST_URL_NAMES)
    def test_valid_token_passes_auth_to_serializer(self, leshan_client, url_name):
        resp = leshan_client.post(reverse(url_name), {}, content_type="application/json")
        assert resp.status_code == 400

    def test_valid_token_creates_registration(self, leshan_client):
        call_command("sync_lwm2m_models")
        payload = {
            "ep": "urn:imei:sec-reg",
            "event": "registered",
            "time": "2026-01-01T00:00:00Z",
            "transport_security": "plaintext",
        }
        with patch("sensordata.tasks.read_device_object.delay"):
            resp = leshan_client.post(
                reverse("post-registration-event"), payload, content_type="application/json"
            )
        assert resp.status_code == 201


@pytest.mark.django_db
class TestLegacyEndpointsApiAuth:
    @pytest.fixture
    def api_fixture(self):
        call_command("sync_lwm2m_models")
        endpoint = EndpointFactory(endpoint="urn:imei:legacy-sec")
        rt = ResourceType.objects.get(object_id=3, resource_id=14)
        ResourceFactory(endpoint=endpoint, resource_type=rt, str_value="+01:00")
        urls = [
            reverse("endpoint-list"),
            reverse("endpoint-detail", args=[endpoint.endpoint]),
            reverse("endpoint-resource-list", args=[endpoint.endpoint]),
            reverse("endpoint-firmware", args=[endpoint.endpoint]),
            reverse("endpoint-operations", args=[endpoint.endpoint]),
        ]
        return endpoint, urls

    def test_anonymous_and_leshan_token_are_denied(self, client, leshan_client, api_fixture):
        _, urls = api_fixture
        for url in urls:
            assert client.get(url).status_code == 403, url
            assert leshan_client.get(url).status_code == 403, url

    def test_non_superusers_are_denied(self, client, site_admin, api_fixture):
        endpoint, urls = api_fixture
        site_admin_user, _, _ = site_admin
        users = (
            UserFactory(username="regular-api", is_superuser=False, is_staff=False),
            UserFactory(username="staff-api", is_superuser=False, is_staff=True),
            site_admin_user,
        )
        for user in users:
            client.force_login(user)
            for url in urls:
                assert client.get(url).status_code == 403, (user.username, url)

        client.force_login(site_admin_user)
        assert (
            client.post(
                reverse("endpoint-operations", args=[endpoint.endpoint]),
                {
                    "object_id": 3,
                    "resource_id": 14,
                    "operation_type": "write",
                    "value": "+01:00",
                },
                content_type="application/json",
            ).status_code
            == 403
        )
        assert (
            client.post(
                reverse("endpoint-firmware", args=[endpoint.endpoint]),
                {"version": "v9.9.9", "binary": SimpleUploadedFile("fw.bin", b"data")},
            ).status_code
            == 403
        )

    def test_superuser_session_and_basic_auth_allowed(self, client, admin_user, api_fixture):
        _, urls = api_fixture
        admin_user.set_password("superpass123")
        admin_user.save()

        client.force_login(admin_user)
        for url in urls:
            assert client.get(url).status_code == 200, url

        client.logout()
        encoded = base64.b64encode(f"{admin_user.username}:superpass123".encode()).decode("ascii")
        for url in urls:
            assert client.get(url, HTTP_AUTHORIZATION=f"Basic {encoded}").status_code == 200, url


class TestProductionSettingsValidation:
    def _load_settings(self, monkeypatch, overrides: dict[str, str]):
        env = {**VALID_PROD_ENV, **overrides}
        for key in VALID_PROD_ENV:
            monkeypatch.setenv(key, env[key])
        return runpy.run_path(str(SETTINGS_PATH))

    @pytest.mark.parametrize(
        ("overrides", "match"),
        [
            ({"DJANGO_SECRET_KEY": "django-insecure-default"}, "DJANGO_SECRET_KEY"),
            ({"FLOWNEXUS_LESHAN_TOKEN": ""}, "FLOWNEXUS_LESHAN_TOKEN"),
            ({"FLOWNEXUS_LESHAN_TOKEN": "   "}, "FLOWNEXUS_LESHAN_TOKEN"),
            ({"POSTGRES_PASSWORD": ""}, "POSTGRES_PASSWORD"),
            ({"POSTGRES_PASSWORD": "   "}, "POSTGRES_PASSWORD"),
            ({"POSTGRES_PASSWORD": "flownexus"}, "POSTGRES_PASSWORD"),
            ({"DJANGO_ALLOWED_HOSTS": "*"}, "DJANGO_ALLOWED_HOSTS"),
            ({"DJANGO_ALLOWED_HOSTS": "dashboard.example.org,*"}, "DJANGO_ALLOWED_HOSTS"),
            ({"DJANGO_ALLOWED_HOSTS": ""}, "DJANGO_ALLOWED_HOSTS"),
        ],
    )
    def test_production_rejects_invalid_config(self, monkeypatch, overrides, match):
        with pytest.raises(ImproperlyConfigured, match=match):
            self._load_settings(monkeypatch, overrides)

    def test_production_enables_secure_cookies_and_proxy_ssl_header(self, monkeypatch):
        ns = self._load_settings(monkeypatch, {})
        assert ns["SECURE_PROXY_SSL_HEADER"] == ("HTTP_X_FORWARDED_PROTO", "https")
        assert ns["SESSION_COOKIE_SECURE"] is True
        assert ns["CSRF_COOKIE_SECURE"] is True
        assert ns["LESHAN_TOKEN"] == "valid-token"
