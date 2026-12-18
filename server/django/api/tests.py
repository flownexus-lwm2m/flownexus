#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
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
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.models import Endpoint, EndpointOperation, Event, ResourceType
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
        assert "/api/v1/endpoints/{name}/write/" in paths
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
        ):
            response = api.get(path, params)
            assert response.status_code == 400, path
            assert response.json() == {bad: ["Unknown query parameter."]}

    def test_read_scope_cannot_write(self, site, endpoint, types, no_dispatch):
        client = client_for(issue(site, scope=ApiToken.Scope.READ))
        response = client.post(
            f"{BASE}/endpoints/{endpoint.endpoint}/write",
            {"path": "/3/0/14", "value": "+01:00"},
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
        later = self.now + services.QUEUE_MODE_AWAKE + timedelta(seconds=1)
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
        )
        foreign = EndpointOperationFactory(resource_type=types["utc_offset"], str_value="c")
        base = f"{BASE}/endpoints/{endpoint.endpoint}/operations"
        assert [r["id"] for r in api.get(base).json()["results"]] == [done.id, queued.id]
        filtered = api.get(base, {"status": "confirmed"}).json()["results"]
        assert [r["id"] for r in filtered] == [done.id]
        assert api.get(base, {"status": "bogus"}).status_code == 400
        assert api.get(f"{base}/{queued.id}").json()["status"] == "queued"
        assert api.get(f"{base}/{foreign.id}").status_code == 404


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
                "lifetime": 300,
                "binding_mode": "UQ",
            }
            assert self.post(body).status_code == 201
            endpoint = Endpoint.objects.get(endpoint="urn:imei:1")
            assert (endpoint.lifetime, endpoint.binding_mode) == (300, "UQ")
            assert endpoint.last_seen_at == now

            later = now + timedelta(seconds=5)
            body = {"ep": "urn:imei:1", "event": "updated", "time": later.isoformat()}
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
