#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Backend prerequisites of the fleet UI: latest values, versions, actors, queries."""

from datetime import timedelta
from unittest import mock

import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from sensordata import services
from sensordata.actors import Actor
from sensordata.factories import (
    EndpointFactory,
    EndpointOperationFactory,
    FirmwareFactory,
    ResourceFactory,
    ResourceTypeFactory,
    SiteFactory,
    SiteMembershipFactory,
    UserFactory,
)
from sensordata.fota import (
    _confirm_if_ambiguous,
    cancel_firmware_update,
    on_object5_report,
    start_firmware_update,
)
from sensordata.models import (
    ActorRole,
    Endpoint,
    EndpointOperation,
    FirmwareUpdate,
    LatestResource,
    ResourceType,
    Site,
    SiteMembership,
)
from sensordata.pagination import Listing, Ordering, SortKey
from sensordata.services import EndpointQuery, InvalidRequest, Principal
from sensordata.tasks import send_operation
from sensordata.versions import version_key

pytestmark = pytest.mark.django_db

NOW = timezone.now()


@pytest.fixture
def no_dispatch():
    with mock.patch("sensordata.tasks.process_pending_operations.delay") as delay:
        yield delay


@pytest.fixture
def fw_type():
    return ResourceTypeFactory(
        object_id=3, resource_id=3, name="firmware_version", data_type=ResourceType.STRING
    )


# --- Version order ---


class TestVersionOrder:
    @pytest.mark.parametrize(
        ("older", "newer"),
        [
            ("v1.2.3", "v1.10.0"),
            ("1.2.3-rc1", "1.2.3"),
            ("v1.2.3-rc2", "v1.2.3-rc10"),
            ("v1.2.3-alpha", "v1.2.3-beta"),
            ("v1.2.3-rc", "v1.2.3-rc.1"),
            ("v1.2.3-1", "v1.2.3-rc"),
            ("v1.2.3", "v1.2.3-dirty"),
            ("v1.2.3-dirty", "v1.2.3-2-gdeadbeef"),
            ("v1.2.3-2-gdeadbeef", "v1.2.3-10-gabc1234"),
            ("v1.2.3-10-gabc1234", "v1.2.3-10-gabc1234-dirty"),
            ("v1.2.3-rc1-4-g1234abcd", "v1.2.3"),
            ("1.2.3", "1.2.3+1"),
            ("1.2", "1.2.0.1"),
            ("not-a-version", "0.0.1"),
        ],
    )
    def test_newer_has_greater_key(self, older, newer):
        assert version_key(older) < version_key(newer)

    def test_underscore_and_case_match_the_stored_version(self):
        assert version_key("V0.9.13_dev1") == version_key("v0.9.13-dev1")


# --- LatestResource ---


def _timestamped(leshan_client, endpoint: str, ts: str, path: str, data_type: str, value: str):
    rid = int(path.rsplit("/", 1)[1])
    payload = {
        "ep": endpoint,
        "transport_security": "plaintext",
        "val": [
            {
                ts: {
                    "nodes": {
                        path: {
                            "kind": "singleResource",
                            "id": rid,
                            "type": data_type,
                            "value": value,
                        }
                    }
                }
            }
        ],
    }
    response = leshan_client.post(
        reverse("post-timestamped-resource"), payload, content_type="application/json"
    )
    assert response.status_code == 201, response.content


class TestLatestResource:
    @pytest.fixture(autouse=True)
    def resource_types(self):
        call_command("sync_lwm2m_models")

    def test_older_send_does_not_replace_newer_value(self, leshan_client):
        _timestamped(leshan_client, "ep-1", "2026-01-01T12:00:00Z", "/3303/0/5700", "FLOAT", "2")
        _timestamped(leshan_client, "ep-1", "2026-01-01T11:00:00Z", "/3303/0/5700", "FLOAT", "1")
        row = LatestResource.objects.get(endpoint__endpoint="ep-1")
        assert row.float_value == 2.0
        _timestamped(leshan_client, "ep-1", "2026-01-01T12:00:00Z", "/3303/0/5700", "FLOAT", "9")
        assert LatestResource.objects.get(endpoint__endpoint="ep-1").float_value == 2.0
        _timestamped(leshan_client, "ep-1", "2026-01-01T13:00:00Z", "/3303/0/5700", "FLOAT", "3")
        row = LatestResource.objects.get(endpoint__endpoint="ep-1")
        assert row.float_value == 3.0

    def test_firmware_version_follows_newest_report(self, leshan_client):
        _timestamped(leshan_client, "ep-1", "2026-01-01T12:00:00Z", "/3/0/3", "STRING", "v1.2.0")
        _timestamped(leshan_client, "ep-1", "2026-01-01T11:00:00Z", "/3/0/3", "STRING", "v1.1.0")
        endpoint = Endpoint.objects.get(endpoint="ep-1")
        assert endpoint.firmware_version == "v1.2.0"
        assert endpoint.firmware_version_key == version_key("v1.2.0")

    def test_registration_event_is_recorded(self, leshan_client):
        response = leshan_client.post(
            reverse("post-registration-event"),
            {
                "ep": "ep-1",
                "event": "registered",
                "time": "2026-01-01T12:00:00Z",
                "transport_security": "plaintext",
            },
            content_type="application/json",
        )
        assert response.status_code == 201
        assert LatestResource.objects.filter(
            endpoint__endpoint="ep-1", resource_type__object_id=10240
        ).exists()


# --- Confirmation time ---


class TestTimestampConfirmed:
    def test_confirmed_send_records_time(self):
        rt = ResourceTypeFactory(object_id=3, resource_id=14, data_type=ResourceType.STRING)
        op = EndpointOperationFactory(resource_type=rt, str_value="+01:00")
        with mock.patch("sensordata.tasks.requests.put") as put:
            put.return_value.status_code = 200
            send_operation(op.id)
        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.CONFIRMED
        assert op.timestamp_confirmed is not None

    def test_reconciled_ambiguous_operation_records_time(self):
        op = EndpointOperationFactory(status=EndpointOperation.Status.AMBIGUOUS)
        _confirm_if_ambiguous(op)
        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.CONFIRMED
        assert op.timestamp_confirmed is not None


# --- Actors ---


class TestActors:
    @pytest.fixture(autouse=True)
    def resource_types(self):
        call_command("sync_lwm2m_models")

    def test_user_operation_records_user_and_role(self, no_dispatch):
        site = SiteFactory()
        user = UserFactory(username="olga")
        SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.OPERATOR)
        endpoint = EndpointFactory(site=site)
        op = services.queue_execute(Principal.for_user(user), endpoint.endpoint, "/3/0/4")
        assert op.created_by == user
        assert op.created_by_role == ActorRole.OPERATOR
        assert op.actor == "user:olga"
        assert op.api_token_id is None

    def test_superuser_role_is_recorded(self, no_dispatch, admin_user):
        endpoint = EndpointFactory()
        op = services.queue_execute(Principal.for_user(admin_user), endpoint.endpoint, "/3/0/4")
        assert op.created_by_role == ActorRole.SUPERUSER

    def test_api_token_operation_records_token(self, no_dispatch):
        from api.models import ApiToken

        site = SiteFactory()
        token = ApiToken(site=site, name="ci", scope=ApiToken.Scope.READ_WRITE)
        token.generate_key()
        token.save()
        endpoint = EndpointFactory(site=site)
        op = services.queue_execute(token.principal(), endpoint.endpoint, "/3/0/4")
        assert op.api_token == token
        assert op.actor == token.actor
        assert op.created_by is None
        assert op.created_by_role == ""

    def test_fota_steps_carry_the_starting_user(self, no_dispatch):
        site = SiteFactory()
        user = UserFactory(username="fred")
        SiteMembershipFactory(user=user, site=site, role=SiteMembership.Role.ADMIN)
        endpoint = EndpointFactory(site=site)
        update = start_firmware_update(
            endpoint, FirmwareFactory(), Actor.for_user(user, endpoint.site_id)
        )
        assert update.created_by == user
        update.status = FirmwareUpdate.Status.DOWNLOADING
        update.save()
        on_object5_report(endpoint, {3: FirmwareUpdate.State.STATE_DOWNLOADED})
        update.refresh_from_db()
        execute = update.execute_operation
        assert (execute.created_by, execute.created_by_role, execute.actor) == (
            user,
            ActorRole.ADMIN,
            "user:fred",
        )
        cancel_firmware_update(update, reason="test", cancelled_by=user)
        update.refresh_from_db()
        assert update.cancelled_by == user

    def test_admin_operation_records_the_user(self, client, admin_user, no_dispatch):
        endpoint = EndpointFactory()
        rt = ResourceType.objects.get(object_id=3, resource_id=4)
        client.force_login(admin_user)
        response = client.post(
            reverse("admin:sensordata_endpointoperation_add"),
            {
                "endpoint": endpoint.pk,
                "resource_type": rt.pk,
                "instance_id": 0,
                "operation_type": "execute",
                "actor": "user:forged",
            },
        )
        assert response.status_code == 302, response.content
        op = EndpointOperation.objects.get()
        assert (op.created_by, op.created_by_role) == (admin_user, ActorRole.SUPERUSER)
        assert op.actor != "user:forged"


# --- Cursor pagination ---


def _walk(listing: Listing, limit: int) -> tuple[list, list]:
    """Return all items forward, then all items walking back from the last page."""
    forward, pages, page = [], [], listing.page(limit=limit)
    while True:
        forward += page.items
        pages.append(page)
        if not page.next_cursor:
            break
        page = listing.page(cursor=page.next_cursor, limit=limit)
    backward = list(page.items)
    while page.previous_cursor:
        page = listing.page(cursor=page.previous_cursor, limit=limit)
        backward = page.items + backward
    return forward, backward


class TestPagination:
    def test_pages_cover_rows_with_equal_and_missing_keys(self, admin_user):
        sites = [Site.default(), SiteFactory(name="b"), SiteFactory(name="a")]
        for i in range(7):
            version = ["", "v1.10.0", "v1.9.0"][i % 3]
            EndpointFactory(
                endpoint=f"ep-{i}",
                site=sites[i % 3 if i < 5 else 1],
                last_seen_at=None if i % 3 == 0 else NOW - timedelta(minutes=i % 2),
                firmware_version=version,
                firmware_version_key=version_key(version) if version else "",
            )
        principal = Principal.for_user(admin_user)
        for sort in services.ENDPOINT_SORTS + tuple(f"-{s}" for s in services.ENDPOINT_SORTS):
            listing = services.query_endpoints(principal, EndpointQuery(sort=sort))
            expected = list(listing.queryset.order_by(*listing.ordering.order_by()))
            forward, backward = _walk(listing, limit=2)
            assert forward == expected, sort
            assert backward == expected, sort

    def test_newest_last_seen_first_and_never_seen_last(self, admin_user):
        EndpointFactory(endpoint="a", last_seen_at=None)
        EndpointFactory(endpoint="b", last_seen_at=NOW)
        EndpointFactory(endpoint="c", last_seen_at=NOW - timedelta(hours=1))
        listing = services.query_endpoints(
            Principal.for_user(admin_user), EndpointQuery(sort="-last_seen")
        )
        assert [e.endpoint for e in listing.page().items] == ["b", "c", "a"]

    @pytest.mark.parametrize("cursor", ["%%%", "e30", "bm90IGpzb24"])
    def test_malformed_cursor_is_rejected(self, admin_user, cursor):
        listing = services.query_endpoints(Principal.for_user(admin_user), EndpointQuery())
        with pytest.raises(InvalidRequest):
            listing.page(cursor=cursor)

    @pytest.mark.parametrize("values", [["\u0000"], "a", {"a": 1}])
    def test_cursor_with_bad_values_is_rejected(self, values):
        import base64
        import json

        EndpointOperationFactory()
        raw = json.dumps({"s": "operations", "v": values, "r": False}).encode()
        cursor = base64.urlsafe_b64encode(raw).decode()
        listing = Listing(EndpointOperation.objects.all(), services.OPERATIONS_ORDER)
        with pytest.raises(InvalidRequest):
            listing.page(cursor=cursor)
        assert listing.page().items

    def test_cursor_of_another_sort_is_rejected(self, admin_user):
        for i in range(3):
            EndpointFactory(endpoint=f"ep-{i}")
        principal = Principal.for_user(admin_user)
        cursor = services.query_endpoints(principal, EndpointQuery(sort="name")).page(limit=1)
        other = services.query_endpoints(principal, EndpointQuery(sort="-last_seen"))
        with pytest.raises(InvalidRequest):
            other.page(cursor=cursor.next_cursor)

    def test_cursor_with_unconvertible_value_is_rejected(self):
        import base64
        import json

        ordering = Ordering("t", (SortKey("last_seen_at"), SortKey("pk")))
        raw = json.dumps({"s": "t", "v": ["not a date", 1], "r": False}).encode()
        cursor = base64.urlsafe_b64encode(raw).decode()
        with pytest.raises(InvalidRequest):
            Listing(Endpoint.objects.all(), ordering).page(cursor=cursor)


# --- Endpoint queries ---


def _states(now):
    """Endpoints in every fleet state, keyed by the expected state."""
    reg = now - timedelta(minutes=10)
    return {
        "never": dict(registered=False),
        "never-registered-flag": dict(registered=True),
        "offline-unregistered": dict(
            registered=False, last_registration_event_at=reg, last_seen_at=reg
        ),
        "offline-expired": dict(lifetime=60, last_registration_event_at=reg),
        "online-in-lifetime": dict(lifetime=3600, last_registration_event_at=reg),
        "online-no-lifetime": dict(last_registration_event_at=reg),
        "online-zero-lifetime": dict(lifetime=0, last_registration_event_at=reg),
        "online-queue-awake": dict(
            binding_mode="UQ",
            last_registration_event_at=reg,
            last_seen_at=now - timedelta(seconds=30),
        ),
        "sleeping-queue": dict(binding_mode="UQ", lifetime=3600, last_registration_event_at=reg),
        "online-seen-only": dict(last_seen_at=reg),
    }


class TestEndpointQuery:
    def test_sql_state_matches_reachability(self, admin_user):
        now = timezone.now()
        for name, fields in _states(now).items():
            EndpointFactory(endpoint=name, **{"registered": True, **fields})
        listing = services.query_endpoints(Principal.for_user(admin_user), EndpointQuery(), now=now)
        for endpoint in listing.queryset:
            expected = endpoint.endpoint.split("-")[0]
            assert endpoint.fleet_state == expected, endpoint
            if expected != services.NEVER_REGISTERED:
                assert services.reachability(endpoint, now=now) == expected, endpoint

    def test_filters(self, admin_user, fw_type):
        site, other_site = SiteFactory(), SiteFactory()
        EndpointFactory(endpoint="pump-a", site=site, registered=False)
        b = EndpointFactory(endpoint="pump-b", site=site, last_seen_at=NOW)
        c = EndpointFactory(endpoint="valve-c", site=other_site, last_seen_at=NOW)
        ResourceFactory(endpoint=b, resource_type=fw_type, str_value="v1.0.0")
        ResourceFactory(endpoint=c, resource_type=fw_type, str_value="v2.0.0")
        principal = Principal.for_user(admin_user)

        def names(**params):
            query = EndpointQuery.from_params(params)
            return [e.endpoint for e in services.query_endpoints(principal, query).page().items]

        assert names(q="PUMP") == ["pump-a", "pump-b"]
        assert names(fw="v1.0.0") == ["pump-b"]
        assert names(fw=services.NOT_REPORTED) == ["pump-a"]
        assert names(state="never") == ["pump-a"]
        assert names(state="online") == ["pump-b", "valve-c"]

    def test_anomalies_follow_the_newest_update(self, admin_user):
        firmware = FirmwareFactory()
        failed = EndpointFactory(endpoint="failed")
        recovered = EndpointFactory(endpoint="recovered")
        for endpoint, statuses in (
            (failed, ["SUCCEEDED", "FAILED"]),
            (recovered, ["FAILED", "SUCCEEDED"]),
        ):
            for status in statuses:
                FirmwareUpdate.objects.create(endpoint=endpoint, firmware=firmware, status=status)
        principal = Principal.for_user(admin_user)
        query = EndpointQuery(state=services.ANOMALIES)
        assert [e.endpoint for e in services.query_endpoints(principal, query).page().items] == [
            "failed"
        ]

    def test_status_and_firmware_sort(self, admin_user, fw_type):
        now = timezone.now()
        states = _states(now)
        for name in ("never", "sleeping-queue", "offline-expired", "online-no-lifetime"):
            EndpointFactory(endpoint=name, **{"registered": True, **states[name]})
        principal = Principal.for_user(admin_user)
        listing = services.query_endpoints(principal, EndpointQuery(sort="status"), now=now)
        assert [e.endpoint for e in listing.page().items] == [
            "online-no-lifetime",
            "sleeping-queue",
            "offline-expired",
            "never",
        ]

        Endpoint.objects.all().delete()
        for name, version in (("a", "v1.10.0"), ("b", None), ("c", "v1.9.0"), ("d", "v1.10.0-rc1")):
            endpoint = EndpointFactory(endpoint=name)
            if version:
                ResourceFactory(endpoint=endpoint, resource_type=fw_type, str_value=version)
        listing = services.query_endpoints(principal, EndpointQuery(sort="fw"))
        assert [e.endpoint for e in listing.page().items] == ["b", "c", "d", "a"]

    @pytest.mark.parametrize("params", [{"state": "broken"}, {"sort": "-hw"}, {"sort": "--name"}])
    def test_invalid_params(self, params):
        with pytest.raises(InvalidRequest):
            EndpointQuery.from_params(params)

    def test_scope_follows_the_principal(self):
        site, other = SiteFactory(), SiteFactory()
        user = UserFactory()
        SiteMembershipFactory(user=user, site=site)
        EndpointFactory(endpoint="mine", site=site)
        EndpointFactory(endpoint="theirs", site=other)
        listing = services.query_endpoints(
            Principal.for_user(user), EndpointQuery(), now=timezone.now()
        )
        assert [e.endpoint for e in listing.page().items] == ["mine"]
