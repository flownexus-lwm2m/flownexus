#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import UTC, datetime

import pytest
from django.core.management import call_command
from django.urls import reverse

from sensordata.models import Endpoint, Event, LatestResource, Resource


def _instance(resources, instance_id=0):
    return {"kind": "instance", "id": instance_id, "resources": resources}


def _multi(resource_id, values, data_type="INTEGER"):
    return {"kind": "multiResource", "id": resource_id, "type": data_type, "values": values}


@pytest.mark.django_db
class TestMultiResourceIngest:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("sync_lwm2m_models")

    def read_device(self, leshan_client, resources, ep="dev-1"):
        payload = {
            "ep": ep,
            "val": {"/3": {"kind": "obj", "id": 3, "instances": [_instance(resources)]}},
        }
        return leshan_client.post(
            reverse("post-composite-resource"), payload, content_type="application/json"
        )

    def send(self, leshan_client, ts, nodes, ep="dev-1"):
        payload = {"ep": ep, "val": [{ts: {"nodes": nodes}}]}
        return leshan_client.post(
            reverse("post-timestamped-resource"), payload, content_type="application/json"
        )

    def latest(self, resource_id, ep="dev-1"):
        rows = LatestResource.objects.filter(
            endpoint__endpoint=ep,
            resource_type__object_id=3,
            resource_type__resource_id=resource_id,
        )
        return sorted(rows.values_list("resource_instance_id", "int_value"))

    def test_object_3_read_stores_each_resource_instance(self, leshan_client):
        resp = self.read_device(
            leshan_client,
            [
                {"kind": "singleResource", "id": 9, "type": "INTEGER", "value": "95"},
                _multi(6, {"0": "1", "1": "5"}),
                _multi(7, {"0": "3800", "1": "5000"}),
                _multi(11, {"0": "0"}),
            ],
        )
        assert resp.status_code == 201

        rows = Resource.objects.filter(endpoint__endpoint="dev-1", resource_type__resource_id=7)
        assert sorted(rows.values_list("resource_instance_id", "int_value")) == [
            (0, 3800),
            (1, 5000),
        ]
        event = Event.objects.get(endpoint__endpoint="dev-1")
        all_rows = Resource.objects.filter(endpoint__endpoint="dev-1")
        assert {row.event_id for row in all_rows} == {event.id}
        assert len({row.timestamp_created for row in all_rows}) == 1
        assert self.latest(6) == [(0, 1), (1, 5)]
        assert self.latest(9) == [(-1, 95)]

    def test_full_report_prunes_missing_instances_but_keeps_history(self, leshan_client):
        assert self.read_device(leshan_client, [_multi(6, {"0": "1", "1": "5"})]).status_code == 201
        assert self.read_device(leshan_client, [_multi(6, {"0": "1"})]).status_code == 201

        assert self.latest(6) == [(0, 1)]
        history = Resource.objects.filter(endpoint__endpoint="dev-1", resource_instance_id=1)
        assert history.count() == 1

    def test_empty_report_prunes_all_instances_and_marks_endpoint_seen(self, leshan_client):
        resp = self.send(leshan_client, "2026-01-01T11:00:00Z", {"/3/0/6": _multi(6, {"0": "1"})})
        assert resp.status_code == 201
        Endpoint.objects.filter(endpoint="dev-1").update(last_seen_at=None)

        resp = self.send(leshan_client, "2026-01-01T12:00:00Z", {"/3/0/6": _multi(6, {})})
        assert resp.status_code == 201
        assert self.latest(6) == []
        assert Endpoint.objects.get(endpoint="dev-1").last_seen_at is not None

    def test_older_cached_report_does_not_prune_newer_instances(self, leshan_client):
        newer = "2026-01-01T12:00:00Z"
        older = "2026-01-01T11:00:00Z"
        resp = self.send(leshan_client, newer, {"/3/0/6": _multi(6, {"0": "1", "1": "5"})})
        assert resp.status_code == 201
        resp = self.send(leshan_client, older, {"/3/0/6": _multi(6, {"0": "7"})})
        assert resp.status_code == 201

        assert self.latest(6) == [(0, 1), (1, 5)]

    def test_resource_instance_node_uses_path_ids(self, leshan_client):
        node = {"kind": "resourceInstance", "id": 1, "type": "INTEGER", "value": "4200"}
        resp = self.send(leshan_client, "2026-01-01T12:00:00Z", {"/3/0/7/1": node})
        assert resp.status_code == 201

        row = Resource.objects.get(endpoint__endpoint="dev-1")
        assert (row.resource_type.resource_id, row.resource_instance_id, row.int_value) == (
            7,
            1,
            4200,
        )
        assert row.timestamp_created == datetime(2026, 1, 1, 12, tzinfo=UTC)
        assert self.latest(7) == [(1, 4200)]

    @pytest.mark.parametrize(
        ("path", "node"),
        [
            ("/3/0/7", {"kind": "resourceInstance", "id": 1, "type": "INTEGER", "value": "1"}),
            ("/3/0/9/0", {"kind": "singleResource", "id": 9, "type": "INTEGER", "value": "1"}),
            ("/3/0/7", _multi(7, {"x": "1"})),
            ("/3/0/7", _multi(7, {"65535": "1"})),
            ("/3/0/7/1", {"kind": "resourceInstance", "id": 2, "type": "INTEGER", "value": "1"}),
        ],
    )
    def test_invalid_nodes_are_rejected(self, leshan_client, path, node):
        resp = self.send(leshan_client, "2026-01-01T12:00:00Z", {path: node})
        assert resp.status_code == 400
        assert not Resource.objects.exists()

    def test_unsigned_integer_and_objlnk_types_are_stored(self, leshan_client):
        resp = self.read_device(
            leshan_client,
            [
                _multi(22, {"0": "3303:0"}, data_type="OBJLNK"),
            ],
        )
        assert resp.status_code == 201
        row = Resource.objects.get(endpoint__endpoint="dev-1")
        assert (row.resource_instance_id, row.str_value) == (0, "3303:0")

        payload = {
            "ep": "dev-1",
            "val": {
                "/1": {
                    "kind": "obj",
                    "id": 1,
                    "instances": [
                        _instance(
                            [
                                {
                                    "kind": "singleResource",
                                    "id": 17,
                                    "type": "UNSIGNED_INTEGER",
                                    "value": "5",
                                }
                            ]
                        )
                    ],
                }
            },
        }
        resp = leshan_client.post(
            reverse("post-composite-resource"), payload, content_type="application/json"
        )
        assert resp.status_code == 201
        row = Resource.objects.get(resource_type__object_id=1, resource_type__resource_id=17)
        assert (row.resource_type.data_type, row.int_value) == ("UNSIGNED_INTEGER", 5)
