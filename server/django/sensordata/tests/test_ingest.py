#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Unit tests of sensordata.ingest without the HTTP layer."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from sensordata import ingest
from sensordata.factories import ResourceTypeFactory
from sensordata.ingest import IngestError, ReadingGroup, Source, reading
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Event,
    LatestResource,
    Resource,
    ResourceType,
)

pytestmark = pytest.mark.django_db

T1 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
T2 = datetime(2026, 1, 1, 12, 1, tzinfo=UTC)


def single(resource_id, value, data_type="FLOAT"):
    return {"kind": "singleResource", "id": resource_id, "type": data_type, "value": value}


def multi(resource_id, values, data_type="INTEGER"):
    return {"kind": "multiResource", "id": resource_id, "type": data_type, "values": values}


@pytest.fixture(autouse=True)
def types():
    ResourceTypeFactory()
    ResourceTypeFactory(object_id=3303, resource_id=5701, data_type=ResourceType.STRING)
    ResourceTypeFactory(object_id=3, resource_id=3, data_type=ResourceType.STRING)
    ResourceTypeFactory(object_id=3, resource_id=7, data_type=ResourceType.INTEGER)
    ResourceTypeFactory(object_id=5, resource_id=3, data_type=ResourceType.INTEGER)
    ResourceTypeFactory(object_id=3304, resource_id=5700)
    ResourceTypeFactory(object_id=3, resource_id=22, data_type=ResourceType.OBJLNK)
    ResourceTypeFactory(object_id=1, resource_id=17, data_type=ResourceType.UNSIGNED_INTEGER)
    ResourceTypeFactory(object_id=19000, resource_id=0, data_type=ResourceType.OPAQUE)


class TestReading:
    def test_single_resource(self):
        r = reading(single(5700, "21.5"), 3303, T1, instance_id=2)
        assert (r.path, r.instance_id, r.values) == ("3303/5700", 2, {-1: "21.5"})

    def test_multi_resource_keys_become_instance_ids(self):
        assert reading(multi(7, {"0": "1", "3": "2"}), 3, T1).values == {0: "1", 3: "2"}

    def test_resource_instance_takes_ids_from_the_path(self):
        node = {"kind": "resourceInstance", "id": 1, "type": "INTEGER", "value": "5"}
        r = reading(node, 3, T1, resource_id=7, resource_instance_id=1)
        assert (r.resource_id, r.values) == (7, {1: "5"})

    @pytest.mark.parametrize(
        ("node", "kwargs"),
        [
            (single(5700, "1"), {"instance_id": 65535}),
            (multi(7, {"x": "1"}), {}),
            (multi(7, {"65535": "1"}), {}),
            ({"kind": "resourceInstance", "id": 1, "type": "INTEGER", "value": "5"}, {}),
        ],
    )
    def test_rejects_invalid_ids(self, node, kwargs):
        with pytest.raises(IngestError):
            reading(node, 3, T1, **kwargs)

    @pytest.mark.parametrize("path", ["/3/0", "/3/0/a", "/3/65535/1", "/1/2/3/4/5"])
    def test_parse_path_rejects(self, path):
        with pytest.raises(IngestError):
            ingest.parse_path(path)


class TestIngest:
    def test_resource_types_are_fetched_in_one_query(self):
        nodes = [single(5700, "1"), single(5701, "a", "STRING")] * 5
        group = ReadingGroup(3303, [reading(n, 3303, T1) for n in nodes])
        with CaptureQueriesContext(connection) as ctx:
            ingest.ingest("ep", [group])
        type_queries = [q for q in ctx.captured_queries if '"sensordata_resourcetype"' in q["sql"]]
        assert len(type_queries) == 1
        assert Resource.objects.count() == 2

    def test_resource_types_are_cached_but_unknown_ones_are_not(self):
        def types(*keys):
            with CaptureQueriesContext(connection) as ctx:
                found = ingest._resource_types(keys)
            return set(found), len(ctx.captured_queries)

        known, new = (3303, 5700), (3303, 9999)
        assert types(known, new) == ({known}, 1)
        assert types(known) == ({known}, 0)
        ResourceTypeFactory(object_id=3303, resource_id=9999)
        assert types(known, new) == ({known, new}, 1)
        with patch("sensordata.ingest.monotonic", return_value=float("inf")):
            assert types(known) == ({known}, 1)

    def test_duplicate_event_is_not_stored_and_keeps_first_values(self):
        def group(temp, hum):
            return ReadingGroup(
                3303,
                [
                    reading(single(5700, temp), 3303, T1),
                    reading(single(5700, hum), 3304, T1),
                ],
            )

        ingest.ingest("ep", [group("21.0", "50.0")])
        with CaptureQueriesContext(connection) as ctx:
            ingest.ingest("ep", [group("99.9", "88.8")])

        assert Event.objects.count() == 1
        values = Resource.objects.order_by("resource_type__object_id")
        assert list(values.values_list("float_value", flat=True)) == [21.0, 50.0]
        sqls = [q["sql"] for q in ctx.captured_queries]
        assert not any('"sensordata_event"' in sql for sql in sqls)
        assert not any("SAVEPOINT" in sql for sql in sqls)

    def test_partial_duplicate_keeps_event_for_the_new_resource(self):
        ingest.ingest("ep", [ReadingGroup(None, [reading(single(5700, "21.0"), 3303, T1)])])
        ingest.ingest(
            "ep",
            [
                ReadingGroup(
                    3303,
                    [
                        reading(single(5700, "99.9"), 3303, T1),
                        reading(single(5700, "55.0"), 3304, T1),
                    ],
                )
            ],
        )
        event = Event.objects.get()
        temp = Resource.objects.get(resource_type__object_id=3303)
        hum = Resource.objects.get(resource_type__object_id=3304)
        assert (temp.float_value, temp.event_id) == (21.0, None)
        assert (hum.float_value, hum.event_id) == (55.0, event.pk)

    def test_instances_keep_separate_series(self):
        group = ReadingGroup(
            3303,
            [
                reading(single(5700, "20.1"), 3303, T1, instance_id=0),
                reading(single(5700, "24.8"), 3303, T1, instance_id=1),
            ],
        )
        ingest.ingest("ep", [group])
        rows = Resource.objects.order_by("instance_id")
        assert list(rows.values_list("instance_id", "float_value")) == [(0, 20.1), (1, 24.8)]

    @pytest.mark.parametrize(
        ("obj_id", "node", "field", "expected"),
        [
            (19000, single(0, "deadbeef", "OPAQUE"), "binary_value", b"\xde\xad\xbe\xef"),
            (1, single(17, "5", "UNSIGNED_INTEGER"), "int_value", 5),
            (3, multi(22, {"0": "3303:0"}, "OBJLNK"), "str_value", "3303:0"),
        ],
    )
    def test_value_types_are_stored(self, obj_id, node, field, expected):
        ingest.ingest("ep", [ReadingGroup(None, [reading(node, obj_id, T1)])])
        value = getattr(Resource.objects.get(), field)
        assert (bytes(value) if field == "binary_value" else value) == expected

    def test_invalid_hex_raises(self):
        group = ReadingGroup(None, [reading(single(0, "xyz", "OPAQUE"), 19000, T1)])
        with pytest.raises(IngestError, match="Invalid hex"):
            ingest.ingest("ep", [group])

    @pytest.mark.parametrize(
        ("obj_id", "node"),
        [
            (3303, single(5700, "warm")),
            (3, multi(7, {"0": "1.5"})),
            (1, single(17, str(2**63), "UNSIGNED_INTEGER")),
        ],
    )
    def test_unconvertible_value_raises(self, obj_id, node):
        with pytest.raises(IngestError):
            ingest.ingest("ep", [ReadingGroup(None, [reading(node, obj_id, T1)])])

    def test_group_without_event_type_stores_no_event(self):
        ingest.ingest("ep", [ReadingGroup(None, [reading(single(5700, "1"), 3303, T1)])])
        assert not Event.objects.exists()
        assert Resource.objects.get().event is None
        assert Endpoint.objects.get().last_seen_at is not None

    def test_unknown_resource_type_is_skipped(self):
        group = ReadingGroup(3303, [reading(single(9999, "1"), 3303, T1)])
        with CaptureQueriesContext(connection) as ctx:
            ingest.ingest("ep", [group])
        assert not any('INSERT INTO "sensordata_event"' in q["sql"] for q in ctx.captured_queries)
        assert not Event.objects.exists()
        assert not Resource.objects.exists()
        assert Endpoint.objects.get().last_seen_at is not None

    def test_type_mismatch_raises_before_storing(self):
        valid = reading(single(5700, "1"), 3303, T1)
        mismatched = reading(single(5701, "1", "INTEGER"), 3303, T1)
        group = ReadingGroup(3303, [valid, mismatched])
        with pytest.raises(IngestError, match="Mismatch"):
            ingest.ingest("ep", [group])
        assert not Resource.objects.exists()

    def test_multi_resource_prunes_instances_missing_from_a_newer_report(self):
        ingest.ingest("ep", [ReadingGroup(3, [reading(multi(7, {"0": "1", "1": "2"}), 3, T1)])])
        ingest.ingest("ep", [ReadingGroup(3, [reading(multi(7, {"0": "3"}), 3, T2)])])
        assert list(LatestResource.objects.values_list("resource_instance_id", "int_value")) == [
            (0, 3)
        ]
        assert Resource.objects.count() == 3

    def test_empty_multi_resource_prunes_all_and_marks_endpoint_seen(self):
        ingest.ingest("ep", [ReadingGroup(3, [reading(multi(7, {"0": "1"}), 3, T1)])])
        Endpoint.objects.update(last_seen_at=None)
        ingest.ingest("ep", [ReadingGroup(3, [reading(multi(7, {}), 3, T2)])])
        assert not LatestResource.objects.exists()
        assert Endpoint.objects.get().last_seen_at is not None

    def test_older_multi_resource_report_does_not_prune(self):
        ingest.ingest("ep", [ReadingGroup(3, [reading(multi(7, {"0": "1", "1": "5"}), 3, T2)])])
        ingest.ingest("ep", [ReadingGroup(3, [reading(multi(7, {"0": "7"}), 3, T1)])])
        assert sorted(LatestResource.objects.values_list("resource_instance_id", "int_value")) == [
            (0, 1),
            (1, 5),
        ]


class TestTimestamped:
    def node_val(self, *entries):
        return [{ts: {"nodes": nodes}} for ts, nodes in entries]

    def test_single_node_has_no_event(self):
        ingest.ingest_timestamped(
            "ep", self.node_val(("2026-01-01T12:00:00Z", {"/3303/0/5700": single(5700, "1")}))
        )
        assert not Event.objects.exists()
        assert Resource.objects.get().timestamp_created == T1

    def test_several_entries_share_one_event(self):
        ingest.ingest_timestamped(
            "ep",
            self.node_val(
                ("2026-01-01T12:00:00", {"/3303/0/5700": single(5700, "1")}),
                ("2026-01-01T12:01:00Z", {"/3303/0/5700": single(5700, "2")}),
            ),
        )
        event = Event.objects.get()
        assert event.event_type == "3303"
        assert set(Resource.objects.values_list("event", flat=True)) == {event.pk}

    def test_nodes_without_timestamp_share_server_time_and_event(self):
        ingest.ingest_timestamped(
            "ep",
            self.node_val(
                ("null", {"/3303/0/5700": single(5700, "1"), "/3304/0/5700": single(5700, "2")})
            ),
        )
        event = Event.objects.get()
        rows = Resource.objects.all()
        assert {r.event_id for r in rows} == {event.pk}
        assert len({r.timestamp_created for r in rows}) == 1

    def test_duplicate_send_without_timestamp_stores_both_copies(self):
        val = self.node_val(("null", {"/3303/0/5700": single(5700, "1")}))
        ingest.ingest_timestamped("ep", val)
        ingest.ingest_timestamped("ep", val)
        assert Resource.objects.count() == 2

    @pytest.mark.parametrize(
        ("path", "node", "error"),
        [
            ("/3/0/7/1", multi(7, {}), "does not match node kind"),
            ("/3/0/9/0", single(9, "1", "INTEGER"), "does not match node kind"),
            (
                "/3/0/7",
                {"kind": "resourceInstance", "id": 1, "type": "INTEGER", "value": "1"},
                "does not match node kind",
            ),
            (
                "/3/0/7/1",
                {"kind": "resourceInstance", "id": 2, "type": "INTEGER", "value": "1"},
                "does not match node id",
            ),
        ],
    )
    def test_path_must_match_node(self, path, node, error):
        with pytest.raises(IngestError, match=error):
            ingest.ingest_timestamped("ep", self.node_val(("null", {path: node})))


def test_composite_stores_one_event_per_object_and_keeps_instance_ids():
    def obj(obj_id, instances):
        return {
            "kind": "obj",
            "id": obj_id,
            "instances": [
                {"kind": "instance", "id": i, "resources": [single(5700, v)]} for i, v in instances
            ],
        }

    ingest.ingest_composite(
        "ep", {"/3303": obj(3303, [(0, "18.5"), (1, "23.5")]), "/3304": obj(3304, [(0, "40")])}
    )
    assert Event.objects.count() == 2
    rows = Resource.objects.filter(resource_type__object_id=3303).order_by("instance_id")
    assert list(rows.values_list("instance_id", "float_value")) == [(0, 18.5), (1, 23.5)]
    assert rows[0].event_id == rows[1].event_id


class TestFotaHook:
    @pytest.fixture
    def fota(self):
        with (
            patch("sensordata.ingest.on_object5_report") as object5,
            patch("sensordata.ingest.on_device_firmware_version") as version,
        ):
            yield object5, version

    def device_read(self, source):
        objects = {
            "/3": {
                "kind": "obj",
                "id": 3,
                "instances": [
                    {"kind": "instance", "id": 0, "resources": [single(3, "1.2.0", "STRING")]}
                ],
            },
            "/5": {
                "kind": "obj",
                "id": 5,
                "instances": [
                    {"kind": "instance", "id": 0, "resources": [single(3, "2", "INTEGER")]}
                ],
            },
        }
        return ingest.ingest_composite("ep", objects, source=source)

    def test_device_report_triggers_fota(self, fota):
        endpoint = self.device_read(Source.DEVICE)
        fota[0].assert_called_once_with(endpoint, {3: "2"})
        fota[1].assert_called_once_with(
            endpoint, "1.2.0", from_registration_read=False, rebooted=False
        )

    @pytest.mark.parametrize(
        ("source", "rebooted"), [(Source.REGISTRATION_READ, False), (Source.REBOOT_READ, True)]
    )
    def test_registration_read_is_flagged(self, fota, source, rebooted):
        endpoint = self.device_read(source)
        fota[1].assert_called_once_with(
            endpoint, "1.2.0", from_registration_read=True, rebooted=rebooted
        )

    def test_firmware_read_skips_fota(self, fota):
        self.device_read(Source.FIRMWARE_READ)
        fota[0].assert_not_called()
        fota[1].assert_not_called()


class TestRegistration:
    @pytest.fixture(autouse=True)
    def registration_types(self):
        for resource_id in (0, 1, 2):
            ResourceTypeFactory(
                object_id=10240, resource_id=resource_id, data_type=ResourceType.TIME
            )

    @pytest.fixture
    def tasks(self):
        with (
            patch("sensordata.ingest.read_device_object.delay") as read,
            patch("sensordata.ingest.process_pending_operations.delay") as process,
        ):
            yield read, process

    @pytest.fixture
    def record(self, django_capture_on_commit_callbacks):
        def run(*args, **kwargs):
            with django_capture_on_commit_callbacks(execute=True):
                return ingest.record_registration_event(*args, **kwargs)

        return run

    def test_retry_is_deduplicated_without_side_effects(self, tasks, record):
        record("ep", "registered", T1)
        record("ep", "registered", T1)
        tasks[0].assert_called_once_with("ep")
        tasks[1].assert_not_called()
        endpoint = Endpoint.objects.get()
        assert (endpoint.registered, endpoint.last_registration_event_at) == (True, T1)
        assert Resource.objects.get().timestamp_created == T1

    def test_stale_event_is_recorded_without_changing_the_endpoint(self, tasks, record):
        record("ep", "registered", T2)
        record("ep", "unregistered", T1)
        tasks[0].assert_called_once_with("ep")
        endpoint = Endpoint.objects.get()
        assert (endpoint.registered, endpoint.last_registration_event_at) == (True, T2)
        assert Resource.objects.count() == 2

    def test_registration_stores_lifetime_and_binding(self, tasks, record):
        record("ep", "registered", T1, lifetime=60, binding_mode="UQ")
        endpoint = Endpoint.objects.get()
        assert (endpoint.lifetime, endpoint.binding_mode) == (60, "UQ")
        assert endpoint.last_registered_at == T1
        assert endpoint.last_unregistered_at is None
        assert endpoint.last_unregistered_expired is None

    def test_unregistration_preserves_last_registered_at_and_records_expired(self, tasks, record):
        t3 = T2 + timedelta(seconds=30)
        t4 = t3 + timedelta(seconds=30)

        record("ep", "registered", T1, lifetime=60, binding_mode="U")
        record("ep", "unregistered", T2, expired=True)
        endpoint = Endpoint.objects.get()
        assert endpoint.registered is False
        assert endpoint.last_registration_event_at == T2
        assert endpoint.last_registered_at == T1
        assert endpoint.last_unregistered_at == T2
        assert endpoint.last_unregistered_expired is True

        # Re-registering advances last_registered_at while keeping last_unregistered_* history.
        record("ep", "registered", t3, lifetime=60, binding_mode="U")
        endpoint.refresh_from_db()
        assert endpoint.registered is True
        assert endpoint.last_registered_at == t3
        assert endpoint.last_unregistered_at == T2
        assert endpoint.last_unregistered_expired is True

        # Explicit deregistration sets last_unregistered_expired=False and keeps last_registered_at.
        record("ep", "unregistered", t4, expired=False)
        endpoint.refresh_from_db()
        assert endpoint.registered is False
        assert endpoint.last_registered_at == t3
        assert endpoint.last_unregistered_at == t4
        assert endpoint.last_unregistered_expired is False

    @pytest.mark.parametrize(
        ("status", "woken"),
        [(EndpointOperation.Status.CONFIRMED, False), (EndpointOperation.Status.QUEUED, True)],
    )
    def test_update_wakes_pending_operations(self, tasks, record, status, woken):
        record("ep", "registered", T1)
        EndpointOperation.objects.create(
            endpoint=Endpoint.objects.get(),
            resource_type=ResourceTypeFactory(
                object_id=3, resource_id=4, data_type=ResourceType.NONE
            ),
            operation_type="execute",
            status=status,
        )
        record("ep", "updated", T2)
        assert tasks[1].called is woken
