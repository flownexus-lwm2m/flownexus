#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import UTC, datetime
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from sensordata.factories import EndpointFactory, FirmwareFactory, ResourceTypeFactory
from sensordata.fota import start_firmware_update
from sensordata.models import Endpoint, EndpointOperation, Event, Resource, ResourceType, Site


@pytest.mark.django_db
class TestIngestScenarios:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("load_initial_resource_types")

    def _post_timestamped(self, leshan_client, payload: dict):
        return leshan_client.post(
            reverse("post-timestamped-resource"),
            payload,
            content_type="application/json",
        )

    def test_send_of_two_objects_shares_server_time_and_event(self, leshan_client):
        payload = {
            "ep": "sensor-01",
            "val": [
                {
                    "null": {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "21.5",
                            },
                            "/3304/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "55.0",
                            },
                        }
                    }
                }
            ],
        }
        resp = self._post_timestamped(leshan_client, payload)
        assert resp.status_code == 201

        event = Event.objects.get(endpoint__endpoint="sensor-01")
        rows = list(Resource.objects.filter(endpoint__endpoint="sensor-01"))
        assert len(rows) == 2
        assert {r.instance_id for r in rows} == {0}
        assert {r.resource_instance_id for r in rows} == {-1}
        assert {r.event_id for r in rows} == {event.id}
        assert rows[0].timestamp_created == rows[1].timestamp_created

    def test_two_sensor_instances_keep_separate_series(self, leshan_client):
        ts = "2026-01-01T12:00:00Z"
        payload = {
            "ep": "sensor-01",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "20.1",
                            },
                            "/3303/1/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "24.8",
                            },
                        }
                    }
                }
            ],
        }
        resp = self._post_timestamped(leshan_client, payload)
        assert resp.status_code == 201

        rows = list(
            Resource.objects.filter(
                endpoint__endpoint="sensor-01",
                resource_type__object_id=3303,
                resource_type__resource_id=5700,
            ).order_by("instance_id")
        )
        assert [(r.instance_id, r.float_value) for r in rows] == [(0, 20.1), (1, 24.8)]
        assert rows[0].timestamp_created == rows[1].timestamp_created

    def test_cached_timeseries_one_event_distinct_device_timestamps(self, leshan_client):
        timestamps = [
            "2026-01-01T10:00:00Z",
            "2026-01-01T10:00:01Z",
            "2026-01-01T10:00:02Z",
        ]
        payload = {
            "ep": "sensor-01",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": str(10.0 + idx),
                            }
                        }
                    }
                }
                for idx, ts in enumerate(timestamps)
            ],
        }
        resp = self._post_timestamped(leshan_client, payload)
        assert resp.status_code == 201

        event = Event.objects.get(endpoint__endpoint="sensor-01")
        rows = list(
            Resource.objects.filter(endpoint__endpoint="sensor-01").order_by("timestamp_created")
        )
        assert len(rows) == 3
        assert [r.float_value for r in rows] == [10.0, 11.0, 12.0]
        assert [r.timestamp_created for r in rows] == [
            datetime.fromisoformat(ts).replace(tzinfo=UTC) for ts in timestamps
        ]
        assert all(r.event_id == event.id for r in rows)
        assert event.time > rows[-1].timestamp_created

    def test_send_of_single_value_sets_event_null(self, leshan_client):
        payload = {
            "ep": "sensor-01",
            "val": [
                {
                    "null": {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "19.5",
                            }
                        }
                    }
                }
            ],
        }
        resp = self._post_timestamped(leshan_client, payload)
        assert resp.status_code == 201

        assert not Event.objects.filter(endpoint__endpoint="sensor-01").exists()
        row = Resource.objects.get(endpoint__endpoint="sensor-01")
        assert row.event_id is None
        assert row.float_value == 19.5

    def test_duplicate_timestamped_send_keeps_first_value_and_no_extra_event(self, leshan_client):
        ts = "2026-01-01T11:00:00Z"
        first = {
            "ep": "sensor-01",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "21.0",
                            },
                            "/3304/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "50.0",
                            },
                        }
                    }
                }
            ],
        }
        retry_with_new_val = {
            "ep": "sensor-01",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "99.9",
                            },
                            "/3304/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "88.8",
                            },
                        }
                    }
                }
            ],
        }
        assert self._post_timestamped(leshan_client, first).status_code == 201
        assert self._post_timestamped(leshan_client, retry_with_new_val).status_code == 201

        rows = Resource.objects.filter(endpoint__endpoint="sensor-01")
        assert rows.count() == 2
        assert rows.get(resource_type__object_id=3303).float_value == 21.0
        assert rows.get(resource_type__object_id=3304).float_value == 50.0
        assert Event.objects.filter(endpoint__endpoint="sensor-01").count() == 1

    def test_duplicate_retry_avoids_event_delete_and_unbounded_resource_scan(self, leshan_client):
        ts = "2026-01-01T11:00:00Z"
        payload = {
            "ep": "sensor-retry-scan",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "21.0",
                            },
                            "/3304/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "50.0",
                            },
                        }
                    }
                }
            ],
        }
        assert self._post_timestamped(leshan_client, payload).status_code == 201

        with CaptureQueriesContext(connection) as ctx:
            assert self._post_timestamped(leshan_client, payload).status_code == 201

        sqls = [q["sql"] for q in ctx.captured_queries]
        assert not any('DELETE FROM "sensordata_event"' in sql for sql in sqls)
        resource_selects = [
            sql
            for sql in sqls
            if sql.lstrip().upper().startswith("SELECT") and '"sensordata_resource"' in sql
        ]
        assert resource_selects
        assert all('"timestamp_created"' in sql for sql in resource_selects)
        assert Event.objects.filter(endpoint__endpoint="sensor-retry-scan").count() == 1

    def test_partial_duplicate_send_keeps_event_for_new_resource(self, leshan_client):
        ts = "2026-01-01T11:30:00Z"
        first = {
            "ep": "sensor-partial-dup",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "21.0",
                            }
                        }
                    }
                }
            ],
        }
        second = {
            "ep": "sensor-partial-dup",
            "val": [
                {
                    ts: {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "99.9",
                            },
                            "/3304/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "55.0",
                            },
                        }
                    }
                }
            ],
        }
        assert self._post_timestamped(leshan_client, first).status_code == 201
        assert self._post_timestamped(leshan_client, second).status_code == 201

        event = Event.objects.get(endpoint__endpoint="sensor-partial-dup")
        rows = Resource.objects.filter(endpoint__endpoint="sensor-partial-dup")
        assert rows.count() == 2
        temp_row = rows.get(resource_type__object_id=3303)
        hum_row = rows.get(resource_type__object_id=3304)
        assert temp_row.float_value == 21.0
        assert temp_row.event_id is None
        assert hum_row.float_value == 55.0
        assert hum_row.event_id == event.id

    def test_unknown_resources_do_not_insert_empty_event(self, leshan_client):
        payload = {
            "ep": "sensor-unknown",
            "val": [
                {
                    "2026-01-01T12:00:00Z": {
                        "nodes": {
                            "/9999/0/1": {
                                "kind": "singleResource",
                                "id": 1,
                                "type": "FLOAT",
                                "value": "1.0",
                            },
                            "/9999/0/2": {
                                "kind": "singleResource",
                                "id": 2,
                                "type": "FLOAT",
                                "value": "2.0",
                            },
                        }
                    }
                }
            ],
        }
        with CaptureQueriesContext(connection) as ctx:
            assert self._post_timestamped(leshan_client, payload).status_code == 201

        assert not Event.objects.filter(endpoint__endpoint="sensor-unknown").exists()
        assert not any('INSERT INTO "sensordata_event"' in q["sql"] for q in ctx.captured_queries)

    def test_duplicate_untimestamped_send_stores_both_copies(self, leshan_client):
        payload = {
            "ep": "sensor-01",
            "val": [
                {
                    "null": {
                        "nodes": {
                            "/3303/0/5700": {
                                "kind": "singleResource",
                                "id": 5700,
                                "type": "FLOAT",
                                "value": "21.0",
                            }
                        }
                    }
                }
            ],
        }
        assert self._post_timestamped(leshan_client, payload).status_code == 201
        assert self._post_timestamped(leshan_client, payload).status_code == 201

        assert Resource.objects.filter(endpoint__endpoint="sensor-01").count() == 2

    def test_fota_start_creates_only_operation_and_device_report_creates_resource(
        self, leshan_client
    ):
        ep = EndpointFactory(endpoint="sensor-fota")
        fw = FirmwareFactory(version="v3.0.0")
        with patch("sensordata.fota._schedule_dispatch"):
            fw_update = start_firmware_update(ep, fw)

        op = fw_update.send_uri_operation
        assert op.endpoint == ep
        assert op.resource_type.object_id == 5
        assert op.resource_type.resource_id == 1
        assert op.instance_id == 0
        assert op.str_value == fw.get_package_uri()
        assert op.status == EndpointOperation.Status.QUEUED
        assert not Resource.objects.filter(endpoint=ep).exists()

        resp = self._post_timestamped(
            leshan_client,
            {
                "ep": ep.endpoint,
                "val": [
                    {
                        "null": {
                            "nodes": {
                                "/5/0/3": {
                                    "kind": "singleResource",
                                    "id": 3,
                                    "type": "INTEGER",
                                    "value": "1",
                                }
                            }
                        }
                    }
                ],
            },
        )
        assert resp.status_code == 201
        res = Resource.objects.get(endpoint=ep)
        assert res.resource_type.object_id == 5
        assert res.resource_type.resource_id == 3
        assert res.int_value == 1

    def test_composite_ingest_preserves_instance_ids(self, leshan_client):
        payload = {
            "ep": "sensor-comp",
            "val": {
                "/3303": {
                    "kind": "obj",
                    "id": 3303,
                    "instances": [
                        {
                            "kind": "instance",
                            "id": 0,
                            "resources": [
                                {
                                    "kind": "singleResource",
                                    "id": 5700,
                                    "type": "FLOAT",
                                    "value": "18.5",
                                }
                            ],
                        },
                        {
                            "kind": "instance",
                            "id": 1,
                            "resources": [
                                {
                                    "kind": "singleResource",
                                    "id": 5700,
                                    "type": "FLOAT",
                                    "value": "23.5",
                                }
                            ],
                        },
                    ],
                }
            },
        }
        resp = leshan_client.post(
            reverse("post-composite-resource"), payload, content_type="application/json"
        )
        assert resp.status_code == 201
        rows = list(
            Resource.objects.filter(
                endpoint__endpoint="sensor-comp", resource_type__object_id=3303
            ).order_by("instance_id")
        )
        assert [(r.instance_id, r.float_value) for r in rows] == [(0, 18.5), (1, 23.5)]
        assert rows[0].event_id is not None
        assert rows[0].event_id == rows[1].event_id


@pytest.mark.django_db
class TestRegistrationDeduplicationAndStaleCheck:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("load_initial_resource_types")

    def test_retry_deduplicates_and_does_not_retrigger_side_effects(
        self, leshan_client, django_capture_on_commit_callbacks
    ):
        url = reverse("post-registration-event")
        ts = "2026-01-01T00:00:00Z"
        payload = {"ep": "urn:imei:reg-dedup", "event": "registered", "time": ts}

        read_target = "sensordata.serializers.registration_serializer.read_device_object.delay"
        proc_target = (
            "sensordata.serializers.registration_serializer.process_pending_operations.delay"
        )
        with (
            patch(read_target) as read,
            patch(proc_target) as proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            r1 = leshan_client.post(url, payload, content_type="application/json")
            r2 = leshan_client.post(url, payload, content_type="application/json")

        assert r1.status_code == 201
        assert r2.status_code == 201
        read.assert_called_once_with("urn:imei:reg-dedup")
        proc.assert_not_called()

        ep = Endpoint.objects.get(endpoint="urn:imei:reg-dedup")
        assert ep.registered is True
        assert ep.last_registration_event_at == datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)

        rows = Resource.objects.filter(endpoint=ep, resource_type__object_id=10240)
        assert rows.count() == 1
        assert rows.get().timestamp_created == ep.last_registration_event_at

    def test_stale_event_is_recorded_without_mutating_endpoint_or_triggering_tasks(
        self, leshan_client, django_capture_on_commit_callbacks
    ):
        url = reverse("post-registration-event")
        newer = {"ep": "urn:imei:reg-stale", "event": "registered", "time": "2026-01-01T10:00:00Z"}
        older = {
            "ep": "urn:imei:reg-stale",
            "event": "unregistered",
            "time": "2026-01-01T09:59:59Z",
        }

        read_target = "sensordata.serializers.registration_serializer.read_device_object.delay"
        proc_target = (
            "sensordata.serializers.registration_serializer.process_pending_operations.delay"
        )
        with (
            patch(read_target) as read,
            patch(proc_target) as proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            r_new = leshan_client.post(url, newer, content_type="application/json")
            r_old = leshan_client.post(url, older, content_type="application/json")
            assert r_new.status_code == 201
            assert r_old.status_code == 201

        read.assert_called_once_with("urn:imei:reg-stale")
        proc.assert_not_called()

        ep = Endpoint.objects.get(endpoint="urn:imei:reg-stale")
        assert ep.registered is True
        assert ep.last_registration_event_at == datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)
        assert Resource.objects.filter(endpoint=ep, resource_type__object_id=10240).count() == 2

    def test_registration_enqueues_process_pending_operations_only_when_work_exists(
        self, leshan_client, django_capture_on_commit_callbacks
    ):
        from sensordata.models import EndpointOperation

        ep = Endpoint.objects.create(site=Site.default(), endpoint="urn:imei:reg-pending")
        rt = ResourceType.objects.get(object_id=3, resource_id=4)
        url = reverse("post-registration-event")
        proc_target = (
            "sensordata.serializers.registration_serializer.process_pending_operations.delay"
        )

        # Terminal operation only -> should NOT wake Celery
        EndpointOperation.objects.create(
            endpoint=ep,
            resource_type=rt,
            operation_type="execute",
            status=EndpointOperation.Status.CONFIRMED,
        )
        with (
            patch(proc_target) as proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            r = leshan_client.post(
                url,
                {"ep": ep.endpoint, "event": "updated", "time": "2026-01-01T11:00:00Z"},
                content_type="application/json",
            )
        assert r.status_code == 201
        proc.assert_not_called()

        # Queued operation -> SHOULD enqueue process_pending_operations
        EndpointOperation.objects.create(
            endpoint=ep,
            resource_type=rt,
            operation_type="execute",
            status=EndpointOperation.Status.QUEUED,
        )
        with (
            patch(proc_target) as proc,
            django_capture_on_commit_callbacks(execute=True),
        ):
            r = leshan_client.post(
                url,
                {"ep": ep.endpoint, "event": "updated", "time": "2026-01-01T11:01:00Z"},
                content_type="application/json",
            )
        assert r.status_code == 201
        proc.assert_called_once_with(ep.endpoint)

    def test_serializer_ingests_opaque_hex_into_binary_value(self, leshan_client):
        """POST of an OPAQUE resource with a hex-encoded value stores bytes in binary_value."""
        ResourceTypeFactory(
            object_id=19000, resource_id=0, name="raw_payload", data_type=ResourceType.OPAQUE
        )
        payload = {
            "ep": "test-device",
            "obj_id": 19000,
            "val": {"kind": "singleResource", "id": 0, "type": "OPAQUE", "value": "deadbeef"},
        }
        response = leshan_client.post(
            reverse("post-single-resource"),
            payload,
            content_type="application/json",
        )
        assert response.status_code == 201
        resource = Resource.objects.get(
            endpoint__endpoint="test-device",
            resource_type__object_id=19000,
            resource_type__resource_id=0,
        )
        assert resource.binary_value == b"\xde\xad\xbe\xef"


def test_openapi_schema_generates_with_zero_warnings():
    out = StringIO()
    err = StringIO()
    call_command("spectacular", "--validate", "--fail-on-warn", stdout=out, stderr=err)
    assert err.getvalue() == ""
    assert "endpoints_resources_retrieve" not in out.getvalue()
