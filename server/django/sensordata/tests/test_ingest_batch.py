#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Batch ingest: per-item isolation, equivalence with single requests, and query count."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import OperationalError, connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from sensordata import ingest
from sensordata.factories import EndpointFactory, ResourceTypeFactory, SiteFactory
from sensordata.models import Endpoint, Event, LatestResource, Resource, ResourceType
from sensordata.serializers import ingest as wire

DTLS = Endpoint.TransportSecurity.DTLS_X509.value
PLAIN = Endpoint.TransportSecurity.PLAINTEXT.value
T1 = "2026-01-01T12:00:00Z"
T2 = "2026-01-01T12:01:00Z"


def node(value="21.5", resource_id=5700, data_type="FLOAT"):
    return {"kind": "singleResource", "id": resource_id, "type": data_type, "value": value}


def item(ep, *values, ts=T1, transport=DTLS, **extra):
    nodes = {f"/3303/{i}/5700": node(value) for i, value in enumerate(values or ["21.5"])}
    return {"ep": ep, "transport_security": transport, "val": [{ts: {"nodes": nodes}}], **extra}


@pytest.fixture(autouse=True)
def types(db):
    ResourceTypeFactory()
    ResourceTypeFactory(object_id=3, resource_id=3, data_type=ResourceType.STRING)
    ResourceTypeFactory(object_id=3, resource_id=7, data_type=ResourceType.INTEGER)


@pytest.fixture
def post(leshan_client):
    def _post(items):
        return leshan_client.post(
            reverse("post-timestamped-batch"), {"items": items}, content_type="application/json"
        )

    return _post


class TestBatch:
    def test_stores_all_items(self, post):
        response = post([item("a", "1"), item("b", "2", "3"), item("a", "4", ts=T2)])

        assert response.status_code == 200
        assert response.json() == {"accepted": 3, "rejected": []}
        rows = Resource.objects.order_by("float_value")
        assert list(rows.values_list("endpoint__endpoint", "float_value")) == [
            ("a", 1.0),
            ("b", 2.0),
            ("b", 3.0),
            ("a", 4.0),
        ]
        event = Event.objects.get()
        assert (event.endpoint.endpoint, event.event_type) == ("b", "3303")
        assert set(rows.values_list("event", flat=True)) == {None, event.pk}
        latest = LatestResource.objects.get(endpoint__endpoint="a")
        assert latest.float_value == 4.0
        assert not Endpoint.objects.filter(last_seen_at=None).exists()

    def test_redelivery_stores_nothing_twice(self, post):
        items = [item("a", "1"), item("b", "2", "3")]
        post(items)
        assert post(items).json()["accepted"] == 2
        assert (Resource.objects.count(), Event.objects.count()) == (3, 1)

    def test_duplicate_within_a_batch_keeps_the_first_value(self, post):
        assert post([item("a", "1", "2"), item("a", "8", "9")]).json()["accepted"] == 2
        assert set(Resource.objects.values_list("float_value", flat=True)) == {1.0, 2.0}
        assert Event.objects.count() == 1

    def test_query_count_does_not_depend_on_the_batch_size(self, post):
        for i in range(20):
            EndpointFactory(endpoint=f"ep-{i}", transport_security=DTLS)
        post([item("ep-0")])

        def queries(count, ts):
            with CaptureQueriesContext(connection) as ctx:
                post([item(f"ep-{i}", "1", "2", ts=ts) for i in range(count)])
            return len(ctx.captured_queries)

        assert queries(2, T1) == queries(20, T2)

    def test_fresh_last_seen_is_not_written(self, post):
        seen = timezone.now() - timedelta(seconds=20)
        old = timezone.now() - timedelta(seconds=40)
        EndpointFactory(endpoint="fresh", transport_security=DTLS, last_seen_at=seen)
        EndpointFactory(endpoint="stale", transport_security=DTLS, last_seen_at=old)
        post([item("fresh"), item("stale")])
        assert Endpoint.objects.get(endpoint="fresh").last_seen_at == seen
        assert Endpoint.objects.get(endpoint="stale").last_seen_at > seen

    def test_publishes_one_data_event_per_site(self, post, django_capture_on_commit_callbacks):
        site, other = SiteFactory(), SiteFactory()
        a = EndpointFactory(endpoint="a", site=site)
        b = EndpointFactory(endpoint="b", site=site)
        c = EndpointFactory(endpoint="c", site=other)
        with (
            patch("core.events.send") as send,
            django_capture_on_commit_callbacks(execute=True),
        ):
            post([item("a"), item("b"), item("c"), item("a", ts=T2)])
        assert [call.args for call in send.call_args_list] == [
            (f"site.{site.pk}.data", sorted([a.pk, b.pk])),
            (f"site.{site.pk}.summary", []),
            (f"site.{other.pk}.data", [c.pk]),
            (f"site.{other.pk}.summary", []),
        ]

    def test_runs_the_hooks_of_each_item(self, post):
        calls = []

        def hook(endpoint, readings, source):
            calls.append((endpoint.endpoint, len(readings), source))

        with patch.object(ingest, "POST_INGEST_HOOKS", (hook,)):
            post([item("a", "1", "2"), item("b", source="observe")])
        assert calls == [("a", 2, ingest.Source.DEVICE), ("b", 1, ingest.Source.OBSERVE)]


class TestIsolation:
    def test_invalid_items_do_not_affect_the_others(self, post):
        EndpointFactory(endpoint="secured", transport_security=DTLS)
        with patch("core.audit.log_audit") as log_audit:
            response = post(
                [
                    item("good"),
                    {"ep": "no-val", "transport_security": DTLS},
                    item("secured", transport=PLAIN),
                    item("bad-value", "warm"),
                    "not an object",
                    item("good", ts=T2),
                ]
            )
        body = response.json()
        assert (response.status_code, body["accepted"]) == (200, 2)
        assert [(r["index"], r["status"], r.get("code")) for r in body["rejected"]] == [
            (1, 400, None),
            (2, 403, "transport_downgrade"),
            (3, 400, None),
            (4, 400, None),
        ]
        assert "warm" not in response.content.decode()
        assert set(Resource.objects.values_list("endpoint__endpoint", flat=True)) == {"good"}
        assert set(Endpoint.objects.values_list("endpoint", flat=True)) == {"good", "secured"}
        log_audit.assert_called_once()
        assert log_audit.call_args.args[0] == "security.transport_downgrade_blocked"
        assert log_audit.call_args.kwargs["device_id"] == "secured"

    def test_unexpected_error_is_limited_to_its_item(self, post):
        def hook(endpoint, readings, source):
            if endpoint.endpoint == "broken":
                raise RuntimeError("bug")

        with patch.object(ingest, "POST_INGEST_HOOKS", (hook,)):
            body = post([item("a"), item("broken"), item("b"), item("c", "warm")]).json()
        assert body["accepted"] == 2
        assert body["rejected"] == [
            {"index": 1, "status": 500, "detail": "Internal error."},
            {"index": 3, "status": 400, "detail": ["Invalid FLOAT value for 3303/5700."]},
        ]
        assert set(Resource.objects.values_list("endpoint__endpoint", flat=True)) == {"a", "b"}

    def test_database_failure_fails_the_whole_batch(self, post, leshan_client):
        leshan_client.raise_request_exception = False
        with patch("sensordata.views.ingest_timestamped_batch", side_effect=OperationalError):
            assert post([item("a")]).status_code == 500

    @pytest.mark.parametrize("items", [None, [], {}, [item("a")] * 501])
    def test_rejects_an_empty_or_oversized_batch(self, post, items):
        assert post(items).status_code == 400
        assert not Resource.objects.exists()

    def test_requires_the_leshan_token(self, client):
        response = client.post(
            reverse("post-timestamped-batch"),
            {"items": [item("a")]},
            content_type="application/json",
        )
        assert response.status_code == 403

    def test_plaintext_endpoint_upgrades_to_dtls(self, post):
        EndpointFactory(endpoint="a", transport_security=PLAIN)
        body = post([item("a"), item("a", ts=T2, transport=PLAIN)]).json()
        assert [r["status"] for r in body["rejected"]] == [403]
        assert Endpoint.objects.get(endpoint="a").transport_security == DTLS


def _node_item(**fields):
    return item("a") | {"val": [{T1: {"nodes": {"/3303/0/5700": node() | fields}}}]}


class TestValidator:
    @pytest.mark.parametrize(
        "data",
        [
            item("a"),
            item("a", source="observe"),
            item("a", ts="null"),
            _node_item(value=""),
            item("a") | {"val": []},
            item("a")
            | {
                "val": [
                    {
                        T1: {
                            "nodes": {
                                "/3/0/7": {
                                    "kind": "multiResource",
                                    "id": 7,
                                    "type": "INTEGER",
                                    "values": {"0": "1"},
                                }
                            }
                        }
                    }
                ]
            },
        ],
    )
    def test_plain_payload_equals_the_serializer_result(self, data):
        assert wire._is_plain_timestamped(data)
        expected = wire.TimestampedResourceSerializer().run_validation(data)
        assert {"source": "device", **wire.validate_timestamped(data)} == expected

    @pytest.mark.parametrize(
        "data",
        [
            None,
            [],
            {},
            item(""),
            item("x" * 256),
            item("a\0"),
            item("a", transport="psk"),
            item("a", transport=["dtls_x509"]),
            item("a", source="firmware_read"),
            item("a", source=None),
            item("a") | {"val": None},
            item("a") | {"val": ["x"]},
            item("a") | {"val": [{T1: {}}]},
            item("a") | {"val": [{T1: {"nodes": []}}]},
            item("a") | {"val": [{T1: {"nodes": {"/3303/0/5700": None}}}]},
            _node_item(kind="obj"),
            _node_item(kind=[]),
            _node_item(id="x"),
            _node_item(type="COMPLEX"),
            _node_item(value=None),
            _node_item(value=True),
            _node_item(value="a\0b"),
            _node_item(values={"0": ""}),
            _node_item(values=["1"]),
        ],
    )
    def test_invalid_payload_is_rejected_by_the_serializer(self, data):
        with pytest.raises(ValidationError):
            wire.validate_timestamped(data)

    @pytest.mark.parametrize(
        ("value", "expected"), [(" 21.5 ", "21.5"), (21.5, "21.5"), ("Zürich", "Zürich")]
    )
    def test_other_valid_values_use_the_serializer(self, value, expected):
        data = _node_item(value=value)
        assert not wire._is_plain_timestamped(data)
        result = wire.validate_timestamped(data)
        assert result["val"][0][T1]["nodes"]["/3303/0/5700"]["value"] == expected
