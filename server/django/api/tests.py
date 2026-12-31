#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import hashlib
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client
from django.utils import timezone

from api.models import ApiToken
from core.permissions import LESHAN_TOKEN_HEADER
from sensordata import services
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    EventFactory,
    FirmwareFactory,
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Event,
    Firmware,
    FirmwareUpdate,
    Observation,
    ResourceType,
)
from sensordata.services import Capability, Principal, Reachability

pytestmark = pytest.mark.django_db

BASE = "/api/v1"


def issue(site, scope=ApiToken.Scope.READ_WRITE, **kwargs) -> str:
    token = ApiToken(site=site, name="test", scope=scope, **kwargs)
    raw = token.generate_key()
    token.save()
    return raw


def client_for(raw: str) -> Client:
    return Client(headers={"Authorization": f"Bearer {raw}"})


@pytest.fixture
def site():
    return SiteFactory()


@pytest.fixture
def endpoint(site):
    return EndpointFactory(site=site, registered=True, last_registration_event_at=timezone.now())


@pytest.fixture
def api(site):
    return client_for(issue(site))


@pytest.fixture
def types():
    return {
        "temperature": ResourceTypeFactory(
            object_id=3303, resource_id=5700, name="temperature", data_type=ResourceType.FLOAT
        ),
        "utc_offset": ResourceTypeFactory(
            object_id=3, resource_id=14, name="utc_offset", data_type=ResourceType.STRING
        ),
        "reboot": ResourceTypeFactory(object_id=3, resource_id=4, name="reboot", data_type="NONE"),
        "flag": ResourceTypeFactory(
            object_id=1, resource_id=6, name="notification_storing", data_type="BOOLEAN"
        ),
        "opaque": ResourceTypeFactory(
            object_id=3, resource_id=99, name="blob", data_type=ResourceType.OPAQUE
        ),
    }


@pytest.fixture
def no_dispatch():
    with mock.patch("sensordata.tasks.process_pending_operations.delay") as delay:
        yield delay


# --- Authentication ---


class TestAuthentication:
    def test_missing_token_is_401(self, endpoint):
        response = Client().get(f"{BASE}/endpoints/")
        assert response.status_code == 401
        assert response["WWW-Authenticate"].startswith("Bearer")

    def test_session_login_is_not_accepted(self, endpoint):
        client = Client()
        client.force_login(UserFactory(is_superuser=True))
        assert client.get(f"{BASE}/endpoints/").status_code == 401

    def test_unknown_token_is_401_and_audited(self, endpoint):
        with mock.patch("core.audit.log_audit") as log_audit:
            response = client_for("fnx_doesnotexist").get(f"{BASE}/endpoints/")
        assert response.status_code == 401
        assert log_audit.call_args.args[0] == "auth.api_token_rejected"
        assert log_audit.call_args.kwargs["reason"] == "unknown_token"

    @pytest.mark.parametrize("header", ["Bearer", "Bearer a b", "Bearer abc"])
    def test_malformed_header_is_401(self, endpoint, header):
        response = Client(headers={"Authorization": header}).get(f"{BASE}/endpoints/")
        assert response.status_code == 401

    def test_revoked_expired_and_inactive_site_tokens_are_401(self, site, endpoint):
        revoked = issue(site, revoked_at=timezone.now())
        expired = issue(site, expires_at=timezone.now() - timedelta(seconds=1))
        inactive_site = SiteFactory(is_active=False)
        inactive = issue(inactive_site)
        for raw in (revoked, expired, inactive):
            assert client_for(raw).get(f"{BASE}/endpoints/").status_code == 401

    def test_only_the_hash_is_stored_and_last_use_recorded(self, site, endpoint):
        raw = issue(site)
        token = ApiToken.objects.get()
        assert raw not in (token.key_hash, token.prefix)
        assert raw.startswith(token.prefix)
        assert client_for(raw).get(f"{BASE}/endpoints/").status_code == 200
        token.refresh_from_db()
        assert token.last_used_at is not None

    def test_public_schema_has_no_warnings(self):
        args = ("--urlconf", "api.urls", "--validate", "--fail-on-warn")
        call_command("spectacular", *args, stdout=StringIO())

    def test_schema_is_public_and_lists_only_v1(self):
        response = Client().get(f"{BASE}/schema/", HTTP_ACCEPT="application/json")
        assert response.status_code == 200
        schema = response.json()
        assert schema["security"] == [{"apiToken": []}]
        paths = schema["paths"]
        assert "/api/v1/me/" in paths
        assert "/api/v1/firmware/" in paths
        assert "/api/v1/firmware/{version}/" in paths
        assert "/api/v1/endpoints/{name}/write/" in paths
        assert set(paths["/api/v1/endpoints/{name}/observations/"]) == {"get", "post"}
        assert set(paths["/api/v1/endpoints/{name}/observations/{observation_id}/"]) == {"delete"}
        assert "/api/v1/endpoints/{name}/updates/" in paths
        assert "/api/v1/endpoints/{name}/updates/{update_id}/" in paths
        assert "/api/v1/endpoints/{name}/updates/{update_id}/cancel/" in paths
        upload_schema = paths["/api/v1/firmware/"]["post"]["requestBody"]["content"][
            "multipart/form-data"
        ]["schema"]
        if "$ref" in upload_schema:
            ref_name = upload_schema["$ref"].rsplit("/", 1)[-1]
            upload_schema = schema["components"]["schemas"][ref_name]
        assert upload_schema["properties"]["file"]["format"] == "binary"
        assert not any(
            p.startswith("/flownexus/") or p.endswith("/schema/") or p in ("/api/", "/api/v1/")
            for p in paths
        )
        values = paths["/api/v1/endpoints/{name}/values/"]["get"]
        param_names = {p["name"] for p in values.get("parameters", [])}
        assert "cursor" not in param_names
        assert "path" in param_names

    def test_me_returns_token_metadata(self, site):
        assert Client().get(f"{BASE}/me/").status_code == 401
        expires = timezone.now().replace(microsecond=0) + timedelta(days=7)
        raw = issue(site, scope=ApiToken.Scope.READ, expires_at=expires)
        token = ApiToken.objects.get()
        for path in (f"{BASE}/me", f"{BASE}/me/"):
            response = client_for(raw).get(path)
            assert response.status_code == 200
            assert response.json() == {
                "site": site.name,
                "scope": "read",
                "name": "test",
                "prefix": token.prefix,
                "expires_at": expires.isoformat().replace("+00:00", "Z"),
            }

    def test_index_and_unknown_api_paths_return_json(self):
        client = Client()
        for path in ("/api", "/api/"):
            response = client.get(path)
            assert response.status_code == 200
            assert response.json()["v1"].endswith("/api/v1/")
            assert response.json()["schema"].endswith("/api/v1/schema/")

        for path in ("/api/v1", "/api/v1/"):
            response = client.get(path)
            assert response.status_code == 200
            body = response.json()
            assert body["version"] == "1"
            assert body["schema"].endswith("/api/v1/schema/")
            assert body["me"].endswith("/api/v1/me/")
            assert body["endpoints"].endswith("/api/v1/endpoints/")
            assert body["firmware"].endswith("/api/v1/firmware/")

        for method, path in (
            ("get", "/api/v1/does-not-exist"),
            ("post", "/api/v1/does-not-exist"),
            ("get", "/api/v2/endpoints/"),
        ):
            response = getattr(client, method)(path)
            assert response.status_code == 404
            assert response["Content-Type"].startswith("application/json")
            assert response.json() == {"detail": "Not found."}


# --- Site boundary and scopes ---


class TestPermissions:
    def test_token_sees_only_its_site(self, api, site, endpoint):
        other = EndpointFactory(site=SiteFactory())
        in_default_site = EndpointFactory()
        names = [row["name"] for row in api.get(f"{BASE}/endpoints/").json()["results"]]
        assert names == [endpoint.endpoint]
        for hidden_name in (other.endpoint, in_default_site.endpoint, "never-existed"):
            response = api.get(f"{BASE}/endpoints/{hidden_name}/")
            assert response.status_code == 404
            assert response.json() == {
                "detail": f"Endpoint {hidden_name} not found in site {site.name!r}."
            }
            response = api.post(
                f"{BASE}/endpoints/{hidden_name}/write",
                {"path": "/3/0/14", "value": "x"},
                content_type="application/json",
            )
            assert response.status_code == 404

    def test_unknown_query_params_return_400(self, api, endpoint):
        assert Client().get(f"{BASE}/endpoints/", {"search": "x"}).status_code == 401
        for path, params, bad in (
            (f"{BASE}/me/", {"site": "x"}, "site"),
            (f"{BASE}/endpoints/", {"search": "x"}, "search"),
            (f"{BASE}/endpoints/{endpoint.endpoint}/", {"limit": "1"}, "limit"),
            (f"{BASE}/endpoints/{endpoint.endpoint}/values/", {"limit": "1"}, "limit"),
            (f"{BASE}/endpoints/{endpoint.endpoint}/history/", {"start": "2026-01-01"}, "start"),
            (f"{BASE}/endpoints/{endpoint.endpoint}/events/", {"path": "/3"}, "path"),
            (f"{BASE}/endpoints/{endpoint.endpoint}/operations/", {"state": "queued"}, "state"),
            (f"{BASE}/endpoints/{endpoint.endpoint}/updates/", {"state": "active"}, "state"),
            (f"{BASE}/firmware/", {"version": "1.0"}, "version"),
        ):
            response = api.get(path, params)
            assert response.status_code == 400, path
            assert response.json() == {bad: ["Unknown query parameter."]}

    @pytest.mark.parametrize("action", ["write", "read"])
    def test_read_scope_cannot_send_operations(self, site, endpoint, types, no_dispatch, action):
        client = client_for(issue(site, scope=ApiToken.Scope.READ))
        body = {"path": "/3/0/14"} | ({"value": "+01:00"} if action == "write" else {})
        response = client.post(
            f"{BASE}/endpoints/{endpoint.endpoint}/{action}",
            body,
            content_type="application/json",
        )
        assert response.status_code == 403
        assert not EndpointOperation.objects.exists()

    def test_user_principal_maps_membership_roles(self, site, endpoint, types):
        viewer = Principal.for_user(SiteMembershipFactory(site=site, role="VIEWER").user)
        assert services.get_endpoint(viewer, endpoint.endpoint) == endpoint
        with pytest.raises(services.PermissionDenied):
            services.queue_write(viewer, endpoint.endpoint, "/3/0/14", "x")
        assert not viewer.endpoints(Capability.ADMIN).exists()

        operator = Principal.for_user(SiteMembershipFactory(site=site, role="OPERATOR").user)
        assert operator.endpoints(Capability.OPERATE).get() == endpoint
        assert not operator.endpoints(Capability.ADMIN).exists()

        outsider = Principal.for_user(SiteMembershipFactory(role="ADMIN").user)
        with pytest.raises(services.NotFound):
            services.get_endpoint(outsider, endpoint.endpoint)

        admin = SiteMembershipFactory(site=site, role="ADMIN").user
        assert Principal.for_user(admin).endpoints(Capability.ADMIN).get() == endpoint

    def test_superuser_principal_sees_default_site_endpoints(self, endpoint):
        in_default_site = EndpointFactory()
        principal = Principal.for_user(UserFactory(is_superuser=True))
        assert set(services.list_endpoints(principal)) == {endpoint, in_default_site}


# --- Endpoints and reachability ---


class TestEndpoints:
    def test_detail_fields(self, api, endpoint):
        endpoint.lifetime = 300
        endpoint.binding_mode = "U"
        endpoint.save()
        data = api.get(f"{BASE}/endpoints/{endpoint.endpoint}").json()
        assert data["name"] == endpoint.endpoint
        assert data["site"] == endpoint.site.name
        assert data["registered"] is True
        assert data["reachability"] == "online"
        assert data["lifetime"] == 300
        assert data["binding_mode"] == "U"

    def test_list_sorts_by_firmware_version(self, site, api):
        fw = ResourceTypeFactory(
            object_id=3, resource_id=3, name="firmware_version", data_type=ResourceType.STRING
        )
        for name, version in (("ep-old", "v1.9.0"), ("ep-new", "v1.10.0")):
            ResourceFactory(
                endpoint=EndpointFactory(endpoint=name, site=site),
                str_value=version,
                resource_type=fw,
            )
        EndpointFactory(endpoint="ep-none", site=site)
        results = api.get(f"{BASE}/endpoints/", {"sort": "-fw"}).json()["results"]
        assert [(e["name"], e["firmware_version"]) for e in results] == [
            ("ep-new", "v1.10.0"),
            ("ep-old", "v1.9.0"),
            ("ep-none", ""),
        ]

    def test_transport_security_in_list_detail_and_schema(self, api, endpoint):
        endpoint.transport_security = Endpoint.TransportSecurity.DTLS_X509
        endpoint.save()
        assert api.get(f"{BASE}/endpoints/{endpoint.endpoint}").json()["transport_security"] == (
            "dtls_x509"
        )
        results = api.get(f"{BASE}/endpoints/").json()["results"]
        assert [e["transport_security"] for e in results] == ["dtls_x509"]
        schema = Client().get(f"{BASE}/schema/", HTTP_ACCEPT="application/json").json()
        components = schema["components"]["schemas"]
        field = components["Endpoint"]["properties"]["transport_security"]
        if "allOf" in field or "oneOf" in field:
            refs = [r["$ref"].rsplit("/", 1)[-1] for r in field.get("allOf", field.get("oneOf"))]
            enum = {v for ref in refs for v in components[ref]["enum"]}
        else:
            enum = set(field["enum"])
        assert enum >= {"dtls_x509", "plaintext", ""}

    def test_list_rejects_bad_cursor(self, api, endpoint):
        assert api.get(f"{BASE}/endpoints/", {"cursor": "garbage"}).status_code == 400

    def test_list_pages_back_with_previous(self, site, api):
        EndpointFactory.create_batch(3, site=site)
        first = api.get(f"{BASE}/endpoints/?limit=2").json()
        second = api.get(first["next"]).json()
        assert api.get(second["previous"]).json()["results"] == first["results"]

    def test_list_is_paginated(self, site, api):
        EndpointFactory.create_batch(3, site=site)
        page = api.get(f"{BASE}/endpoints/?limit=2").json()
        assert len(page["results"]) == 2
        assert page["next"]
        assert len(api.get(page["next"]).json()["results"]) == 1

    def test_endpoint_exposes_registration_and_unregistration_metadata(
        self, site, api, client, settings
    ):
        from django.core.management import call_command

        call_command("sync_lwm2m_models")
        ep = EndpointFactory(site=site, endpoint="urn:imei:reg-meta", registered=False)
        now = timezone.now().replace(microsecond=0)

        def fmt(dt):
            return dt.isoformat().replace("+00:00", "Z")

        t_reg = fmt(now - timedelta(seconds=30))
        t_exp = fmt(now - timedelta(seconds=20))
        t_rereg = fmt(now - timedelta(seconds=10))
        t_dereg = fmt(now)
        headers = {"HTTP_X_FLOWNEXUS_TOKEN": settings.LESHAN_TOKEN}

        with (
            mock.patch("sensordata.ingest.read_device_object.delay"),
            mock.patch("sensordata.ingest.process_pending_operations.delay"),
        ):
            r = client.post(
                "/flownexus/ingest/registration",
                {
                    "ep": ep.endpoint,
                    "event": "registered",
                    "time": t_reg,
                    "lifetime": 300,
                    "binding_mode": "U",
                    "transport_security": "plaintext",
                },
                content_type="application/json",
                **headers,
            )
            assert r.status_code == 201
            body = api.get(f"{BASE}/endpoints/{ep.endpoint}/").json()
            assert body["registered"] is True
            assert body["reachability"] == "online"
            assert body["last_registration_at"] == t_reg
            assert body["last_unregistered_at"] is None
            assert body["last_unregistered_expired"] is None

            r = client.post(
                "/flownexus/ingest/registration",
                {
                    "ep": ep.endpoint,
                    "event": "unregistered",
                    "time": t_exp,
                    "expired": True,
                    "transport_security": "plaintext",
                },
                content_type="application/json",
                **headers,
            )
            assert r.status_code == 201
            body = api.get(f"{BASE}/endpoints/{ep.endpoint}/").json()
            assert body["registered"] is False
            assert body["reachability"] == "offline"
            assert body["last_registration_at"] == t_reg
            assert body["last_unregistered_at"] == t_exp
            assert body["last_unregistered_expired"] is True

            r = client.post(
                "/flownexus/ingest/registration",
                {
                    "ep": ep.endpoint,
                    "event": "registered",
                    "time": t_rereg,
                    "lifetime": 300,
                    "binding_mode": "U",
                    "transport_security": "plaintext",
                },
                content_type="application/json",
                **headers,
            )
            assert r.status_code == 201
            body = api.get(f"{BASE}/endpoints/{ep.endpoint}/").json()
            assert body["registered"] is True
            assert body["last_registration_at"] == t_rereg
            assert body["last_unregistered_at"] == t_exp
            assert body["last_unregistered_expired"] is True

            r = client.post(
                "/flownexus/ingest/registration",
                {
                    "ep": ep.endpoint,
                    "event": "unregistered",
                    "time": t_dereg,
                    "expired": False,
                    "transport_security": "plaintext",
                },
                content_type="application/json",
                **headers,
            )
            assert r.status_code == 201
            body = api.get(f"{BASE}/endpoints/{ep.endpoint}/").json()
            assert body["registered"] is False
            assert body["last_registration_at"] == t_rereg
            assert body["last_unregistered_at"] == t_dereg
            assert body["last_unregistered_expired"] is False


class TestReachability:
    now = timezone.now()

    def endpoint(self, **kwargs):
        defaults = {"registered": True, "last_registration_event_at": self.now}
        return Endpoint(endpoint="x", **{**defaults, **kwargs})

    def test_unregistered_is_offline(self):
        assert services.reachability(self.endpoint(registered=False)) == Reachability.OFFLINE

    def test_without_lifetime_and_binding_falls_back_to_online(self):
        ep = self.endpoint(last_registration_event_at=self.now - timedelta(days=30))
        assert services.reachability(ep, now=self.now) == Reachability.ONLINE

    def test_expired_lifetime_is_offline(self):
        ep = self.endpoint(
            lifetime=60, last_registration_event_at=self.now - timedelta(seconds=200)
        )
        assert services.reachability(ep, now=self.now) == Reachability.OFFLINE

    def test_queue_mode_is_online_while_awake_then_sleeping(self):
        ep = self.endpoint(binding_mode="UQ", lifetime=3600)
        assert services.reachability(ep, now=self.now + timedelta(seconds=10)) == "online"
        later = self.now + services.queue_mode_awake() + timedelta(seconds=1)
        assert services.reachability(ep, now=later) == Reachability.SLEEPING
        ep.last_seen_at = later
        assert services.reachability(ep, now=later) == Reachability.ONLINE


# --- Values, history, events ---


class TestData:
    def test_latest_values_one_per_resource(self, api, endpoint, types):
        old = timezone.now() - timedelta(minutes=5)
        ResourceFactory(
            endpoint=endpoint,
            resource_type=types["temperature"],
            float_value=1.0,
            timestamp_created=old,
        )
        ResourceFactory(endpoint=endpoint, resource_type=types["temperature"], float_value=2.0)
        ResourceFactory(
            endpoint=endpoint, resource_type=types["temperature"], instance_id=1, float_value=3.0
        )
        ResourceFactory(endpoint=endpoint, resource_type=types["opaque"], binary_value=b"\x01\xff")
        ResourceFactory(endpoint=endpoint, resource_type=types["flag"], int_value=1)
        rows = api.get(f"{BASE}/endpoints/{endpoint.endpoint}/values").json()
        assert [(r["path"], r["value"]) for r in rows] == [
            ("/1/0/6", True),
            ("/3/0/99", "01ff"),
            ("/3303/0/5700", 2.0),
            ("/3303/1/5700", 3.0),
        ]
        assert rows[2]["type"] == "float"
        assert rows[2]["name"] == "temperature"

    def test_values_filters_single_and_multiple_paths(self, api, endpoint, types):
        ResourceFactory(endpoint=endpoint, resource_type=types["temperature"], float_value=2.0)
        ResourceFactory(
            endpoint=endpoint, resource_type=types["temperature"], instance_id=1, float_value=3.0
        )
        ResourceFactory(endpoint=endpoint, resource_type=types["opaque"], binary_value=b"\x01")
        ResourceFactory(endpoint=endpoint, resource_type=types["flag"], int_value=1)
        url = f"{BASE}/endpoints/{endpoint.endpoint}/values/"

        assert [r["path"] for r in api.get(url, {"path": "/3303"}).json()] == [
            "/3303/0/5700",
            "/3303/1/5700",
        ]
        assert [r["path"] for r in api.get(url, {"path": "/3303/0/5700,/1/0/6"}).json()] == [
            "/1/0/6",
            "/3303/0/5700",
        ]
        repeated = api.get(f"{url}?path=/3303/1/5700&path=/3/0/99").json()
        assert [r["path"] for r in repeated] == ["/3/0/99", "/3303/1/5700"]
        assert api.get(url, {"path": "/3303/0/5700,invalid"}).status_code == 400

    def test_history_filters_path_and_window(self, api, endpoint, types):
        now = timezone.now().replace(microsecond=0)
        for minutes, value in ((30, 1.0), (20, 2.0), (10, 3.0)):
            ResourceFactory(
                endpoint=endpoint,
                resource_type=types["temperature"],
                float_value=value,
                timestamp_created=now - timedelta(minutes=minutes),
            )
        ResourceFactory(endpoint=endpoint, resource_type=types["utc_offset"], str_value="+01:00")
        url = f"{BASE}/endpoints/{endpoint.endpoint}/history"
        start = (now - timedelta(minutes=25)).isoformat()
        end = (now - timedelta(minutes=10)).isoformat()
        rows = api.get(url, {"path": "/3303/0/5700", "from": start, "to": end}).json()["results"]
        assert [r["value"] for r in rows] == [2.0]
        everything = api.get(url).json()["results"]
        assert len(everything) == 4
        assert everything[0]["path"] == "/3/0/14"

    def test_history_filters_multiple_paths(self, api, endpoint, types):
        ResourceFactory(endpoint=endpoint, resource_type=types["temperature"], float_value=1.0)
        ResourceFactory(endpoint=endpoint, resource_type=types["utc_offset"], str_value="+01:00")
        ResourceFactory(endpoint=endpoint, resource_type=types["flag"], int_value=1)
        url = f"{BASE}/endpoints/{endpoint.endpoint}/history/"

        comma = api.get(url, {"path": "/3303/0/5700,/1/0/6"}).json()["results"]
        assert {r["path"] for r in comma} == {"/3303/0/5700", "/1/0/6"}
        repeated = api.get(f"{url}?path=/3303&path=/3/0/14").json()["results"]
        assert {r["path"] for r in repeated} == {"/3303/0/5700", "/3/0/14"}
        assert api.get(url, {"path": "/3303,not-a-path"}).status_code == 400

    @pytest.mark.parametrize(
        "params",
        [
            {"from": "yesterday"},
            {"path": "/a/b"},
            {"path": "/1/2/3/4/5"},
            {"from": "2026-01-02T00:00:00Z", "to": "2026-01-01T00:00:00Z"},
        ],
    )
    def test_history_rejects_bad_parameters(self, api, endpoint, params):
        response = api.get(f"{BASE}/endpoints/{endpoint.endpoint}/history", params)
        assert response.status_code == 400

    def test_history_pages_rows_with_equal_timestamps(self, api, endpoint, types):
        now = timezone.now()
        for instance in range(5):
            ResourceFactory(
                endpoint=endpoint,
                resource_type=types["temperature"],
                instance_id=instance,
                float_value=float(instance),
                timestamp_created=now,
            )
        url = f"{BASE}/endpoints/{endpoint.endpoint}/history"
        seen, page = [], api.get(url, {"limit": 2}).json()
        while True:
            seen += [r["path"] for r in page["results"]]
            if not page["next"]:
                break
            page = api.get(page["next"]).json()
        assert seen == [f"/3303/{i}/5700" for i in range(5)]

    def test_events_page_in_time_then_id_order(self, api, endpoint):
        now = timezone.now()
        events = [EventFactory(endpoint=endpoint) for _ in range(4)]
        Event.objects.filter(pk__in=[e.pk for e in events]).update(time=now)
        url = f"{BASE}/endpoints/{endpoint.endpoint}/events"
        seen, page = [], api.get(url, {"limit": 3}).json()
        while True:
            seen += [r["id"] for r in page["results"]]
            if not page["next"]:
                break
            page = api.get(page["next"]).json()
        assert seen == sorted((e.pk for e in events), reverse=True)

    def test_events_include_their_values(self, api, endpoint, types):
        event = EventFactory(endpoint=endpoint, event_type="3303")
        ResourceFactory(
            endpoint=endpoint, resource_type=types["temperature"], event=event, float_value=21.5
        )
        EventFactory(endpoint=EndpointFactory())
        rows = api.get(f"{BASE}/endpoints/{endpoint.endpoint}/events/").json()["results"]
        assert len(rows) == 1
        assert rows[0]["type"] == "3303"
        assert rows[0]["resources"][0]["path"] == "/3303/0/5700"
        assert rows[0]["resources"][0]["value"] == 21.5


# --- Operations ---


class TestOperations:
    def post(self, api, endpoint, action, body, slash=""):
        return api.post(
            f"{BASE}/endpoints/{endpoint.endpoint}/{action}{slash}",
            body,
            content_type="application/json",
        )

    @pytest.mark.parametrize(
        ("value", "status"),
        [(2**63, 400), (-(2**63) - 1, 400), (str(2**64), 400), (2**63 - 1, 202)],
    )
    def test_write_integer_range(self, api, endpoint, types, no_dispatch, value, status):
        ResourceTypeFactory(object_id=3, resource_id=9, data_type=ResourceType.INTEGER)
        response = self.post(api, endpoint, "write", {"path": "/3/0/9", "value": value})
        assert response.status_code == status
        assert EndpointOperation.objects.exists() == (status == 202)
        if status == 400:
            assert "value" in response.json()

    def test_write_respects_model_operations(self, api, endpoint, types, no_dispatch):
        ResourceTypeFactory(
            object_id=3, resource_id=9, data_type=ResourceType.INTEGER, operations="R"
        )
        response = self.post(api, endpoint, "write", {"path": "/3/0/9", "value": 1})
        assert response.status_code == 400
        assert "not writable" in response.json()["path"]
        response = self.post(api, endpoint, "execute", {"path": "/3/0/9"})
        assert response.status_code == 400
        assert not EndpointOperation.objects.exists()

    @pytest.mark.parametrize("data_type", [ResourceType.OBJLNK, ResourceType.CORELINK])
    def test_write_rejects_link_types(self, api, endpoint, types, no_dispatch, data_type):
        ResourceTypeFactory(object_id=32769, resource_id=0, data_type=data_type, operations="RW")
        response = self.post(api, endpoint, "write", {"path": "/32769/0/0", "value": "3:0"})
        assert response.status_code == 400
        assert not EndpointOperation.objects.exists()

    @pytest.mark.parametrize(("value", "status"), [(-1, 400), (0, 202)])
    def test_write_unsigned_integer_range(self, api, endpoint, types, no_dispatch, value, status):
        ResourceTypeFactory(object_id=1, resource_id=17, data_type=ResourceType.UNSIGNED_INTEGER)
        response = self.post(api, endpoint, "write", {"path": "/1/0/17", "value": value})
        assert response.status_code == status

    @pytest.mark.parametrize("value", ["nan", "inf", "-Infinity"])
    def test_write_rejects_non_finite_float(self, api, endpoint, types, no_dispatch, value):
        response = self.post(api, endpoint, "write", {"path": "/3303/0/5700", "value": value})
        assert response.status_code == 400
        assert "value" in response.json()
        assert not EndpointOperation.objects.exists()

    def test_request_log_names_token_actor(self, site, endpoint, types):
        raw = issue(site, scope=ApiToken.Scope.READ)
        actor = f"token:{raw[:12]}"
        with mock.patch("core.middleware.log") as log:
            client_for(raw).post(
                f"{BASE}/endpoints/{endpoint.endpoint}/write",
                {"path": "/3/0/14", "value": "x"},
                content_type="application/json",
            )
        req_log = log.bind.return_value
        assert req_log.audit.call_args.kwargs["actor"] == actor
        assert req_log.log.call_args.kwargs["actor"] == actor

    @pytest.mark.parametrize("slash", ["", "/"])
    def test_write_is_queued_audited_and_dispatched(
        self, api, endpoint, types, no_dispatch, django_capture_on_commit_callbacks, slash
    ):
        with (
            mock.patch("core.audit.log_audit") as log_audit,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self.post(
                api, endpoint, "write", {"path": "/3/0/14", "value": "+02:00"}, slash
            )
        assert response.status_code == 202
        data = response.json()
        assert data["path"] == "/3/0/14"
        assert data["type"] == "write"
        assert data["value"] == "+02:00"
        assert data["status"] == "queued"
        operation = EndpointOperation.objects.get(pk=data["id"])
        assert operation.str_value == "+02:00"
        no_dispatch.assert_called_once_with(endpoint.endpoint)
        assert log_audit.call_args.args[0] == "command.queued"
        assert log_audit.call_args.kwargs["actor"].startswith("token:fnx_")

    def test_unregistered_endpoint_is_not_dispatched(
        self, api, endpoint, types, no_dispatch, django_capture_on_commit_callbacks
    ):
        Endpoint.objects.filter(pk=endpoint.pk).update(registered=False)
        with django_capture_on_commit_callbacks(execute=True):
            response = self.post(api, endpoint, "write", {"path": "/3/0/14", "value": "x"})
        assert response.status_code == 202
        no_dispatch.assert_not_called()

    def test_execute(self, api, endpoint, types, no_dispatch):
        response = self.post(api, endpoint, "execute", {"path": "/3/0/4"})
        assert response.status_code == 202
        assert response.json()["type"] == "execute"
        assert response.json()["value"] is None

    @pytest.mark.parametrize(
        ("path", "stored", "object_name"),
        [
            ("/3303/0/5700", (3303, 0, 5700), None),
            ("3303/2/", (3303, 2, None), "Temperature"),
            ("/5/0", (5, 0, None), "Firmware Update"),
        ],
    )
    def test_read(
        self,
        api,
        endpoint,
        types,
        no_dispatch,
        django_capture_on_commit_callbacks,
        path,
        stored,
        object_name,
    ):
        ResourceTypeFactory(object_id=5, resource_id=3, object_name="Firmware Update")
        with (
            mock.patch("core.audit.log_audit") as log_audit,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self.post(api, endpoint, "read", {"path": path})
        assert response.status_code == 202
        data = response.json()
        assert data["path"] == f"/{path.strip('/')}"
        assert (data["type"], data["value"], data["status"]) == ("read", None, "queued")
        operation = EndpointOperation.objects.get(pk=data["id"])
        rt = operation.resource_type
        target = (rt.object_id, operation.instance_id, rt.resource_id) if rt else None
        assert (target or (operation.object_id, operation.instance_id, None)) == stored
        no_dispatch.assert_called_once_with(endpoint.endpoint)
        assert log_audit.call_args.args[0] == "command.queued"
        assert log_audit.call_args.kwargs["resource_path"] == path.strip("/")

        base = f"{BASE}/endpoints/{endpoint.endpoint}/operations"
        assert api.get(f"{base}/{operation.pk}").json() == data
        assert api.get(base).json()["results"] == [data]
        principal = Principal.for_user(UserFactory(is_superuser=True))
        found = services.query_operations(principal, services.OperationQuery(type="read"))
        assert [op.object_name for op in found.queryset] == [object_name]

    @pytest.mark.parametrize(
        "path",
        ["", "/3", "/3/0/x", "/3/0/7/1", "/4711/0", "/3/0/12345", "/3/0/4", "/10240/0", "/65536/0"],
    )
    def test_invalid_read_is_400(self, api, endpoint, types, no_dispatch, path):
        ResourceTypeFactory(object_id=10240, resource_id=0, operations="")
        response = self.post(api, endpoint, "read", {"path": path})
        assert response.status_code == 400
        assert "path" in response.json()
        assert not EndpointOperation.objects.exists()

    @pytest.mark.parametrize(
        ("action", "body", "field"),
        [
            ("write", {"path": "/3/0", "value": "x"}, "path"),
            ("write", {"path": "/3/0/x", "value": "x"}, "path"),
            ("write", {"path": "/3/0/12345", "value": "x"}, "path"),
            ("write", {"path": "/3/0/4", "value": "x"}, "path"),
            ("write", {"path": "/3303/0/5700", "value": "warm"}, "value"),
            ("write", {"path": "/1/0/6", "value": 2}, "value"),
            ("write", {"path": "/3/0/99", "value": "zz"}, "value"),
            ("write", {"path": "/3/0/14"}, "value"),
            ("execute", {"path": "/3/0/14"}, "path"),
        ],
    )
    def test_invalid_requests_are_400(self, api, endpoint, types, no_dispatch, action, body, field):
        response = self.post(api, endpoint, action, body)
        assert response.status_code == 400
        assert field in response.json()
        assert not EndpointOperation.objects.exists()

    def test_queued_operation_names_its_token(self, api, endpoint, types, no_dispatch):
        response = self.post(api, endpoint, "write", {"path": "/3/0/14", "value": "x"})
        body = response.json()
        assert body["actor"].startswith("token:fnx_")
        assert body["actor_role"] is None
        assert body["confirmed_at"] is None

    def test_operation_list_detail_and_status_filter(self, api, endpoint, types):
        queued = EndpointOperationFactory(
            endpoint=endpoint, resource_type=types["utc_offset"], str_value="a"
        )
        done = EndpointOperationFactory(
            endpoint=endpoint,
            resource_type=types["utc_offset"],
            str_value="b",
            status=EndpointOperation.Status.CONFIRMED,
            transmit_counter=1,
            coap_code="2.04",
            duration_ms=14.25,
        )
        failed = EndpointOperationFactory(
            endpoint=endpoint,
            resource_type=types["utc_offset"],
            str_value="f",
            status=EndpointOperation.Status.FAILED,
            transmit_counter=1,
            failure_reason="Device rejected command with CoAP 4.05",
            coap_code="4.05",
            duration_ms=8.5,
        )
        foreign = EndpointOperationFactory(resource_type=types["utc_offset"], str_value="c")
        base = f"{BASE}/endpoints/{endpoint.endpoint}/operations"
        assert [r["id"] for r in api.get(base).json()["results"]] == [failed.id, done.id, queued.id]
        filtered = api.get(base, {"status": "confirmed"}).json()["results"]
        assert [r["id"] for r in filtered] == [done.id]
        assert filtered[0]["attempts"] == 1
        assert filtered[0]["coap_code"] == "2.04"
        assert filtered[0]["failure_reason"] == ""
        assert filtered[0]["duration_ms"] == 14.25
        failed_body = api.get(f"{base}/{failed.id}").json()
        assert failed_body["attempts"] == 1
        assert failed_body["coap_code"] == "4.05"
        assert failed_body["failure_reason"] == "Device rejected command with CoAP 4.05"
        assert failed_body["duration_ms"] == 8.5
        assert api.get(base, {"status": "bogus"}).status_code == 400
        queued_body = api.get(f"{base}/{queued.id}").json()
        assert queued_body["status"] == "queued"
        assert queued_body["attempts"] == 0
        assert queued_body["failure_reason"] == ""
        assert queued_body["coap_code"] == ""
        assert queued_body["duration_ms"] is None
        assert api.get(f"{base}/{foreign.id}").status_code == 404


# --- Observations ---


@pytest.fixture
def no_reconcile():
    with mock.patch("sensordata.tasks.reconcile_observations.delay") as delay:
        yield delay


@pytest.mark.usefixtures("types")
class TestObservations:
    def url(self, endpoint, suffix=""):
        return f"{BASE}/endpoints/{endpoint.endpoint}/observations{suffix}"

    def post(self, api, endpoint, body):
        return api.post(self.url(endpoint, "/"), body, content_type="application/json")

    def test_create_list_and_cancel(
        self, api, endpoint, no_reconcile, django_capture_on_commit_callbacks
    ):
        body = {"path": "/3303/0/5700", "pmin": 10, "pmax": 60, "gt": 30, "lt": 5.5, "st": 0.5}
        with (
            mock.patch("core.audit.log_audit") as log_audit,
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = self.post(api, endpoint, body)
        assert response.status_code == 202
        created = response.json()
        assert body.items() <= created.items()
        assert created["status"] == "pending"
        assert created["last_notification_at"] is None
        no_reconcile.assert_called_once_with(endpoint.endpoint)
        assert log_audit.call_args.args[0] == "observation.created"
        assert log_audit.call_args.kwargs["actor"].startswith("token:fnx_")
        assert api.get(self.url(endpoint)).json()["results"] == [created]

        no_reconcile.reset_mock()
        with (
            mock.patch("core.audit.log_audit") as log_audit,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert api.delete(self.url(endpoint, f"/{created['id']}/")).status_code == 204
        no_reconcile.assert_called_once_with(endpoint.endpoint)
        assert log_audit.call_args.args[0] == "observation.cancelled"
        assert api.get(self.url(endpoint)).json()["results"] == []

    def test_unregistered_endpoint_is_not_dispatched(
        self, api, endpoint, no_reconcile, django_capture_on_commit_callbacks
    ):
        Endpoint.objects.filter(pk=endpoint.pk).update(registered=False)
        with django_capture_on_commit_callbacks(execute=True):
            assert self.post(api, endpoint, {"path": "/3303/0"}).status_code == 202
        no_reconcile.assert_not_called()

    @pytest.mark.parametrize(
        ("body", "field"),
        [
            ({}, "path"),
            ({"path": "/3303"}, "path"),
            ({"path": "/3303/0/5700/0"}, "path"),
            ({"path": "/9999/0"}, "path"),
            ({"path": "/3303/0/9999"}, "path"),
            ({"path": "/3/0/4"}, "path"),
            ({"path": "/5/0/3"}, "path"),
            ({"path": "/5/0", "pmin": 1}, "path"),
            ({"path": "/3303/0/5700", "pmin": 0}, "pmin"),
            ({"path": "/3303/0/5700", "pmin": 2**40}, "pmin"),
            ({"path": "/3303/0/5700", "pmin": 60, "pmax": 10}, "pmax"),
            ({"path": "/3303/0/5700", "gt": "warm"}, "gt"),
            ({"path": "/3303/0/5700", "gt": "nan"}, "gt"),
            ({"path": "/3303/0/5700", "gt": 5, "lt": 10}, "gt"),
            ({"path": "/3303/0/5700", "gt": 11, "lt": 10, "st": 0.5}, "gt"),
            ({"path": "/3303/0/5700", "st": 0}, "st"),
            ({"path": "/3303/0", "gt": 5}, "gt"),
            ({"path": "/3/0/14", "st": 1}, "st"),
            ({"path": "/1/0/6", "lt": 1}, "lt"),
        ],
    )
    def test_invalid_requests_are_400(self, api, endpoint, body, field):
        ResourceTypeFactory(object_id=5, resource_id=3, data_type=ResourceType.INTEGER)
        response = self.post(api, endpoint, body)
        assert response.status_code == 400
        assert list(response.json()) == [field]
        assert not Observation.objects.exists()

    def test_duplicate_path_is_400(self, api, endpoint):
        assert self.post(api, endpoint, {"path": "/3303/0/5700"}).status_code == 202
        response = self.post(api, endpoint, {"path": "3303/0/5700/"})
        assert response.status_code == 400
        assert "already observed" in response.json()["path"]

    def test_read_scope_and_other_site_are_denied(self, site, endpoint, api):
        observation = Observation.objects.create(endpoint=endpoint, path="/3303/0")
        reader = client_for(issue(site, scope=ApiToken.Scope.READ))
        assert reader.get(self.url(endpoint)).status_code == 200
        assert self.post(reader, endpoint, {"path": "/3/0"}).status_code == 403
        assert reader.delete(self.url(endpoint, f"/{observation.id}")).status_code == 403

        foreign = Observation.objects.create(endpoint=EndpointFactory(), path="/3303/0")
        assert api.get(self.url(foreign.endpoint)).status_code == 404
        assert api.delete(self.url(endpoint, f"/{foreign.id}")).status_code == 404
        assert Observation.objects.count() == 2


# --- FOTA (firmware images and single-device updates) ---


@pytest.fixture
def fota_types():
    return {
        "fw_version": ResourceTypeFactory(
            object_id=3, resource_id=3, name="firmware_version", data_type=ResourceType.STRING
        ),
        "pkg_uri": ResourceTypeFactory(
            object_id=5, resource_id=1, name="package_uri", data_type=ResourceType.STRING
        ),
        "update_exec": ResourceTypeFactory(
            object_id=5, resource_id=2, name="update", data_type="NONE"
        ),
    }


class TestFotaApi:
    def test_list_and_retrieve_firmware_orders_newest_first_and_hides_deleted(
        self, site, tmp_path, settings
    ):
        settings.MEDIA_ROOT = tmp_path
        settings.FIRMWARE_BASE_URL = "https://fw.example.test"
        v1 = FirmwareFactory(version="v1.0.0", binary=SimpleUploadedFile("v1.bin", b"one"))
        v2 = FirmwareFactory(version="v1.2.0", binary=SimpleUploadedFile("v2.bin", b"two"))
        FirmwareFactory(
            version="v2.0.0", binary=SimpleUploadedFile("v20.bin", b"gone"), is_deleted=True
        )

        reader = client_for(issue(site, scope=ApiToken.Scope.READ))
        response = reader.get(f"{BASE}/firmware/")
        assert response.status_code == 200
        items = response.json()
        assert [item["version"] for item in items] == ["v1.2.0", "v1.0.0"]
        assert items[0]["size_bytes"] == 3
        assert items[0]["sha256"] == hashlib.sha256(b"two").hexdigest()
        assert items[0]["package_uri"].startswith("https://fw.example.test/binaries/")
        assert items[0]["filename"].startswith("v2")

        detail = reader.get(f"{BASE}/firmware/{v1.version}/")
        assert detail.status_code == 200
        assert detail.json()["sha256"] == hashlib.sha256(b"one").hexdigest()
        assert reader.get(f"{BASE}/firmware/v2.0.0/").status_code == 404
        assert reader.get(f"{BASE}/firmware/no-such-version/").status_code == 404
        assert v2.version == "v1.2.0"

    def test_upload_and_delete_firmware_require_firmware_scope(self, site, tmp_path, settings):
        settings.MEDIA_ROOT = tmp_path
        existing = FirmwareFactory(version="v1.0.0", binary=SimpleUploadedFile("v1.bin", b"x"))

        for scope in (ApiToken.Scope.READ, ApiToken.Scope.READ_WRITE):
            client = client_for(issue(site, scope=scope))
            up = client.post(
                f"{BASE}/firmware/",
                {"version": "v1.1.0", "file": SimpleUploadedFile("fw.bin", b"\x01\x02")},
            )
            assert up.status_code == 403
            # Wrong content-type must still return 403 before body parsing
            up_json = client.post(
                f"{BASE}/firmware/",
                {"version": "v1.1.0"},
                content_type="application/json",
            )
            assert up_json.status_code == 403
            delete = client.delete(f"{BASE}/firmware/{existing.version}/")
            assert delete.status_code == 403

        assert not Firmware.objects.filter(version="v1.1.0").exists()
        existing.refresh_from_db()
        assert not existing.is_deleted

    def test_upload_validation_and_end_to_end_start(
        self, site, endpoint, fota_types, tmp_path, settings, django_capture_on_commit_callbacks
    ):
        settings.MEDIA_ROOT = tmp_path
        settings.FIRMWARE_BASE_URL = "https://fw.example.test"
        client = client_for(issue(site, scope=ApiToken.Scope.READ_WRITE_FIRMWARE))

        # Validation errors map to 400
        for bad_version in (" ", "v1 0", "release/1.0", "a\\b", ".", ".."):
            assert (
                client.post(
                    f"{BASE}/firmware/",
                    {"version": bad_version, "file": SimpleUploadedFile("a.bin", b"abc")},
                ).status_code
                == 400
            )
        assert (
            client.post(
                f"{BASE}/firmware/",
                {"version": "v1.0.0", "file": SimpleUploadedFile("empty.bin", b"")},
            ).status_code
            == 400
        )
        oversized = SimpleUploadedFile("big.bin", b"x" * (services.FIRMWARE_MAX_SIZE + 1))
        assert (
            client.post(f"{BASE}/firmware/", {"version": "v1.0.0", "file": oversized}).status_code
            == 400
        )
        assert client.post(f"{BASE}/firmware/", {"version": "v1.0.0"}).status_code == 400

        # Successful upload
        payload = b"\xde\xad\xbe\xef" * 16
        response = client.post(
            f"{BASE}/firmware/",
            {"version": "v1.0.1", "file": SimpleUploadedFile("app_update.bin", payload)},
        )
        assert response.status_code == 201
        body = response.json()
        assert body["version"] == "v1.0.1"
        assert body["size_bytes"] == len(payload)
        assert body["sha256"] == hashlib.sha256(payload).hexdigest()
        assert body["package_uri"].startswith("https://fw.example.test/binaries/")

        # Duplicate version is rejected with 400
        dup = client.post(
            f"{BASE}/firmware/",
            {"version": "v1.0.1", "file": SimpleUploadedFile("dup.bin", payload)},
        )
        assert dup.status_code == 400
        assert "version" in dup.json()

        # Uploaded image can immediately start an update and schedules dispatch on commit
        with (
            mock.patch("sensordata.tasks.process_pending_operations.delay") as mock_delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            started = client.post(
                f"{BASE}/endpoints/{endpoint.endpoint}/updates/",
                {"version": "v1.0.1"},
                content_type="application/json",
            )
        assert started.status_code == 202
        mock_delay.assert_called_once_with(endpoint.endpoint)
        update = started.json()
        assert update["version"] == "v1.0.1"
        assert update["status"] == "pending"
        assert update["state"] == 0
        assert update["result"] == 0
        assert update["actor"].startswith("token:fnx_")
        assert update["send_uri_operation_id"] is not None

        # Deleting a firmware image with an active update returns 400
        in_use = client.delete(f"{BASE}/firmware/v1.0.1/")
        assert in_use.status_code == 400

        # Cancel the update, then delete the image cleanly
        cancelled = client.post(
            f"{BASE}/endpoints/{endpoint.endpoint}/updates/{update['id']}/cancel/"
        )
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"

        deleted = client.delete(f"{BASE}/firmware/v1.0.1/")
        assert deleted.status_code == 204
        assert client.get(f"{BASE}/firmware/v1.0.1/").status_code == 404
        reupload = client.post(
            f"{BASE}/firmware/",
            {"version": "v1.0.1", "file": SimpleUploadedFile("re.bin", payload)},
        )
        assert reupload.status_code == 400
        assert "deleted" in str(reupload.json()["version"]).lower()
        assert client.delete(f"{BASE}/firmware/no-such-version/").status_code == 404

    def test_start_cancel_poll_permissions_and_errors(
        self, site, endpoint, fota_types, tmp_path, settings, no_dispatch
    ):
        settings.MEDIA_ROOT = tmp_path
        ResourceFactory(
            endpoint=endpoint, resource_type=fota_types["fw_version"], str_value="v1.0.0"
        )
        fw = FirmwareFactory(version="v1.1.0", binary=SimpleUploadedFile("fw.bin", b"img"))
        deleted_fw = FirmwareFactory(
            version="v0.9.0", binary=SimpleUploadedFile("old.bin", b"old"), is_deleted=True
        )
        other_ep = EndpointFactory(site=SiteFactory())

        reader = client_for(issue(site, scope=ApiToken.Scope.READ))
        writer = client_for(issue(site, scope=ApiToken.Scope.READ_WRITE))
        updates_url = f"{BASE}/endpoints/{endpoint.endpoint}/updates/"

        # Read token gets 403 on start (even with empty body), 200 on list
        assert (
            reader.post(
                updates_url, {"version": fw.version}, content_type="application/json"
            ).status_code
            == 403
        )
        assert reader.post(updates_url, {}, content_type="application/json").status_code == 403
        assert reader.get(updates_url).status_code == 200

        # Query params are rejected on POST
        assert (
            writer.post(
                f"{updates_url}?status=active",
                {"version": fw.version},
                content_type="application/json",
            ).status_code
            == 400
        )

        # Cross-site endpoint returns 404
        assert (
            writer.post(
                f"{BASE}/endpoints/{other_ep.endpoint}/updates/",
                {"version": fw.version},
                content_type="application/json",
            ).status_code
            == 404
        )
        assert writer.get(f"{BASE}/endpoints/{other_ep.endpoint}/updates/").status_code == 404

        # Unknown and deleted firmware return 400
        for bad_version in ("v9.9.9", deleted_fw.version):
            resp = writer.post(
                updates_url, {"version": bad_version}, content_type="application/json"
            )
            assert resp.status_code == 400
            assert "firmware" in resp.json()

        # Start update
        started = writer.post(updates_url, {"version": fw.version}, content_type="application/json")
        assert started.status_code == 202
        upd = started.json()
        assert upd["from_version"] == "v1.0.0"
        assert upd["status"] == "pending"

        # Busy endpoint returns 400
        busy = writer.post(updates_url, {"version": fw.version}, content_type="application/json")
        assert busy.status_code == 400
        assert "endpoint" in busy.json()

        # Read token can poll list & detail, gets 403 on cancel
        listed = reader.get(updates_url).json()["results"]
        assert [row["id"] for row in listed] == [upd["id"]]
        assert reader.get(updates_url, {"status": "active"}).json()["results"][0]["id"] == upd["id"]
        assert (
            reader.get(updates_url, {"status": "pending"}).json()["results"][0]["id"] == upd["id"]
        )
        assert reader.get(updates_url, {"status": "failed"}).json()["results"] == []
        assert reader.get(updates_url, {"status": "bogus"}).status_code == 400
        assert reader.get(f"{updates_url}{upd['id']}/").json()["version"] == fw.version
        assert reader.get(f"{updates_url}999999/").status_code == 404
        assert reader.post(f"{updates_url}{upd['id']}/cancel/").status_code == 403

        # Writer cancels active update; cancelling again returns 400; foreign/missing returns 404
        cancelled = writer.post(f"{updates_url}{upd['id']}/cancel/")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert (
            EndpointOperation.objects.get(pk=upd["send_uri_operation_id"]).status
            == EndpointOperation.Status.CANCELLED
        )
        assert writer.post(f"{updates_url}{upd['id']}/cancel/").status_code == 400
        assert writer.post(f"{updates_url}999999/cancel/").status_code == 404
        # Overflowing bigint IDs must return 404, not 500
        huge_id = "9" * 30
        assert reader.get(f"{updates_url}{huge_id}/").status_code == 404
        assert writer.post(f"{updates_url}{huge_id}/cancel/").status_code == 404
        assert (
            reader.get(f"{BASE}/endpoints/{endpoint.endpoint}/operations/{huge_id}/").status_code
            == 404
        )
        # Same-site sibling endpoint must not see or cancel another endpoint's update
        sibling = EndpointFactory(site=site)
        assert (
            reader.get(f"{BASE}/endpoints/{sibling.endpoint}/updates/{upd['id']}/").status_code
            == 404
        )
        assert (
            writer.post(
                f"{BASE}/endpoints/{sibling.endpoint}/updates/{upd['id']}/cancel/"
            ).status_code
            == 404
        )
        assert (
            writer.post(
                f"{BASE}/endpoints/{other_ep.endpoint}/updates/{upd['id']}/cancel/"
            ).status_code
            == 404
        )
        assert FirmwareUpdate.objects.get(pk=upd["id"]).status == FirmwareUpdate.Status.CANCELLED

    def test_updates_pagination_cross_site_delete_block_missing_file_and_audit(
        self,
        site,
        endpoint,
        fota_types,
        tmp_path,
        settings,
        no_dispatch,
        django_capture_on_commit_callbacks,
    ):
        settings.MEDIA_ROOT = tmp_path
        other_site = SiteFactory()
        other_ep = EndpointFactory(site=other_site)
        fw_admin = client_for(issue(site, scope=ApiToken.Scope.READ_WRITE_FIRMWARE))
        other_writer = client_for(issue(other_site, scope=ApiToken.Scope.READ_WRITE))

        with (
            mock.patch("core.audit.log_audit") as audit_log,
            mock.patch("sensordata.fota.log_audit") as fota_audit,
        ):
            up = fw_admin.post(
                f"{BASE}/firmware/",
                {"version": "v2.0.0", "file": SimpleUploadedFile("v2.bin", b"bin2")},
            )
            assert up.status_code == 201
            assert audit_log.call_args.args[0] == "firmware.uploaded"
            assert audit_log.call_args.kwargs["actor"].startswith("token:fnx_")

            # Start two sequential updates on endpoint to test pagination (newest first)
            with django_capture_on_commit_callbacks(execute=True):
                u1 = fw_admin.post(
                    f"{BASE}/endpoints/{endpoint.endpoint}/updates/",
                    {"version": "v2.0.0"},
                    content_type="application/json",
                ).json()
            assert any(
                call.args[0] == "fota.started" and call.kwargs["actor"].startswith("token:fnx_")
                for call in fota_audit.call_args_list
            )
            with django_capture_on_commit_callbacks(execute=True):
                fw_admin.post(f"{BASE}/endpoints/{endpoint.endpoint}/updates/{u1['id']}/cancel/")
            assert any(
                call.args[0] == "fota.cancelled" and call.kwargs["actor"].startswith("token:fnx_")
                for call in fota_audit.call_args_list
            )
            u2 = fw_admin.post(
                f"{BASE}/endpoints/{endpoint.endpoint}/updates/",
                {"version": "v2.0.0"},
                content_type="application/json",
            ).json()

            # Cursor pagination with limit=1
            page1 = fw_admin.get(
                f"{BASE}/endpoints/{endpoint.endpoint}/updates/", {"limit": "1"}
            ).json()
            assert [row["id"] for row in page1["results"]] == [u2["id"]]
            assert page1["next"] is not None
            page2 = fw_admin.get(page1["next"]).json()
            assert [row["id"] for row in page2["results"]] == [u1["id"]]
            assert page2["next"] is None

            # Cancel u2, start active update on ANOTHER site -> DELETE must still return 400
            fw_admin.post(f"{BASE}/endpoints/{endpoint.endpoint}/updates/{u2['id']}/cancel/")
            other_u = other_writer.post(
                f"{BASE}/endpoints/{other_ep.endpoint}/updates/",
                {"version": "v2.0.0"},
                content_type="application/json",
            )
            assert other_u.status_code == 202
            assert fw_admin.delete(f"{BASE}/firmware/v2.0.0/").status_code == 400

            # Missing binary file on disk degrades gracefully (size_bytes=None, sha256=None)
            fw = Firmware.objects.get(version="v2.0.0")
            fw.binary.storage.delete(fw.binary.name)
            detail = fw_admin.get(f"{BASE}/firmware/v2.0.0/").json()
            assert detail["size_bytes"] is None
            assert detail["sha256"] is None


# --- Ingest of reachability fields ---


class TestRegistrationIngest:
    def post(self, body):
        client = Client(headers={LESHAN_TOKEN_HEADER: "test-leshan-token"})
        return client.post("/flownexus/ingest/registration", body, content_type="application/json")

    def test_lifetime_and_binding_mode_are_stored(self, types):
        ResourceTypeFactory(
            object_id=10240, resource_id=0, name="registered", data_type=ResourceType.TIME
        )
        ResourceTypeFactory(
            object_id=10240, resource_id=2, name="updated", data_type=ResourceType.TIME
        )
        now = timezone.now()
        with (
            mock.patch("sensordata.tasks.read_device_object.delay"),
            mock.patch("sensordata.tasks.process_pending_operations.delay"),
        ):
            body = {
                "ep": "urn:imei:1",
                "event": "registered",
                "time": now.isoformat(),
                "transport_security": "plaintext",
                "lifetime": 300,
                "binding_mode": "UQ",
            }
            assert self.post(body).status_code == 201
            endpoint = Endpoint.objects.get(endpoint="urn:imei:1")
            assert (endpoint.lifetime, endpoint.binding_mode) == (300, "UQ")
            assert endpoint.last_seen_at == now

            later = now + timedelta(seconds=5)
            body = {
                "ep": "urn:imei:1",
                "event": "updated",
                "time": later.isoformat(),
                "transport_security": "plaintext",
            }
            assert self.post(body).status_code == 201
        endpoint.refresh_from_db()
        assert (endpoint.lifetime, endpoint.binding_mode) == (300, "UQ")
        assert endpoint.last_seen_at == later

    def test_invalid_binding_mode_is_rejected(self):
        body = {
            "ep": "urn:imei:1",
            "event": "registered",
            "time": timezone.now().isoformat(),
            "binding_mode": "X",
        }
        assert self.post(body).status_code == 400


# --- CLI ---


class TestCommands:
    def test_create_and_revoke(self, site, endpoint):
        out = StringIO()
        call_command(
            "create_api_token", site=site.name, name="ci", scope="read", expires_days=30, stdout=out
        )
        raw = out.getvalue().strip()
        token = ApiToken.objects.get()
        assert token.scope == "read"
        assert token.expires_at > timezone.now() + timedelta(days=29)
        assert client_for(raw).get(f"{BASE}/endpoints/").status_code == 200

        call_command("revoke_api_token", token.prefix, stdout=StringIO())
        assert client_for(raw).get(f"{BASE}/endpoints/").status_code == 401

        fw_out = StringIO()
        call_command(
            "create_api_token",
            site=site.name,
            name="ci-fw",
            scope="read+write+firmware",
            stdout=fw_out,
        )
        fw_raw = fw_out.getvalue().strip()
        assert client_for(fw_raw).get(f"{BASE}/me/").json()["scope"] == "read+write+firmware"


class TestAuditFormatting:
    def test_token_actor_and_metadata_not_redacted_while_raw_token_is(self, site, caplog):
        import json
        import logging

        from core import audit
        from core.logging import JsonFormatter

        token = ApiToken(site=site, name="ci-reader", scope=ApiToken.Scope.READ)
        raw = token.generate_key()
        token.save()
        formatter = JsonFormatter()

        with caplog.at_level(logging.INFO, logger="flownexus.audit"):
            audit.api_token_created(token, actor="system:cli")
            audit.api_token_rejected("unknown_token", token=None)
            audit.api_token_rejected("revoked_or_expired", token=token)

        payloads = [json.loads(formatter.format(record)) for record in caplog.records]
        created, unknown, rejected = payloads

        assert created["token_prefix"] == token.prefix
        assert created["token_name"] == "ci-reader"
        assert created["token_scope"] == "read"
        assert unknown["actor"] == "token:unknown"
        assert rejected["actor"] == f"token:{token.prefix}"
        assert rejected["token_prefix"] == token.prefix

        # A full raw secret token must still be redacted
        from core.logging import redact_value

        assert redact_value(f"token:{raw}", key="actor") == "token:[REDACTED]"
