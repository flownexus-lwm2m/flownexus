#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import json
from unittest.mock import MagicMock, patch

import pytest
from django.urls import reverse
from rest_framework import status

from sensordata.factories import EndpointFactory, ResourceTypeFactory
from sensordata.models import EndpointOperation, Resource
from sensordata.tasks import send_operation


@pytest.mark.django_db
class TestEndpointOperations:
    @pytest.fixture
    def endpoint_and_rt(self):
        endpoint = EndpointFactory(endpoint="urn:imei:operation-device")
        rt = ResourceTypeFactory(object_id=3, resource_id=14, name="utc_offset", data_type="STRING")
        return endpoint, rt

    def test_create_operation_is_queued_without_creating_resource(
        self, client, admin_user, endpoint_and_rt
    ):
        endpoint, rt = endpoint_and_rt
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])
        payload = {
            "object_id": rt.object_id,
            "resource_id": rt.resource_id,
            "instance_id": 0,
            "operation_type": "write",
            "value": "+02:00",
        }

        response = client.post(url, payload, content_type="application/json")

        assert response.status_code == status.HTTP_201_CREATED
        body = response.json()
        operation = EndpointOperation.objects.get()
        assert body["id"] == operation.id
        assert body["endpoint"] == endpoint.endpoint
        assert body["object_id"] == 3
        assert body["resource_id"] == 14
        assert body["value"] == "+02:00"
        assert operation.endpoint == endpoint
        assert operation.resource_type == rt
        assert operation.str_value == "+02:00"
        assert operation.status == EndpointOperation.Status.QUEUED
        assert not Resource.objects.exists()

    def test_list_operations_scoped_to_endpoint(self, client, admin_user, endpoint_and_rt):
        endpoint, rt = endpoint_and_rt
        other = EndpointFactory(endpoint="urn:imei:other-operation-device")
        op = EndpointOperation.objects.create(
            endpoint=endpoint, resource_type=rt, str_value="+02:00", operation_type="write"
        )
        EndpointOperation.objects.create(
            endpoint=other, resource_type=rt, str_value="+03:00", operation_type="write"
        )
        client.force_login(admin_user)

        response = client.get(reverse("endpoint-operations", args=[endpoint.endpoint]))

        assert response.status_code == status.HTTP_200_OK
        rows = response.json()
        assert len(rows) == 1
        assert rows[0]["id"] == op.id
        assert rows[0]["value"] == "+02:00"

    def test_create_operation_rejects_unknown_resource_type(
        self, client, admin_user, endpoint_and_rt
    ):
        endpoint, _ = endpoint_and_rt
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        response = client.post(
            url,
            {"object_id": 9999, "resource_id": 1, "operation_type": "write", "value": "x"},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not EndpointOperation.objects.exists()

    def test_create_execute_operation_rejects_value(self, client, admin_user):
        endpoint = EndpointFactory(endpoint="urn:imei:exec-device")
        ResourceTypeFactory(object_id=3, resource_id=4, name="reboot", data_type="NONE")
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        bad = client.post(
            url,
            {"object_id": 3, "resource_id": 4, "operation_type": "execute", "value": "unexpected"},
            content_type="application/json",
        )
        assert bad.status_code == status.HTTP_400_BAD_REQUEST

        ok = client.post(
            url,
            {"object_id": 3, "resource_id": 4, "operation_type": "execute"},
            content_type="application/json",
        )
        assert ok.status_code == status.HTTP_201_CREATED
        assert ok.json()["value"] is None

    @pytest.mark.parametrize("payload_extra", [{}, {"value": None}])
    def test_write_operation_rejects_missing_or_null_value(
        self, client, admin_user, endpoint_and_rt, payload_extra
    ):
        endpoint, rt = endpoint_and_rt
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        resp = client.post(
            url,
            {
                "object_id": rt.object_id,
                "resource_id": rt.resource_id,
                "operation_type": "write",
                **payload_extra,
            },
            content_type="application/json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "value" in resp.json()
        assert not EndpointOperation.objects.exists()

    @pytest.mark.parametrize(
        ("raw_val", "expected"),
        [
            (True, 1),
            (False, 0),
            (1, 1),
            (0, 0),
            ("true", 1),
            ("FALSE", 0),
            ("1", 1),
            ("0", 0),
        ],
    )
    def test_boolean_operation_accepts_valid_values(self, client, admin_user, raw_val, expected):
        endpoint = EndpointFactory(endpoint="urn:imei:bool-device")
        ResourceTypeFactory(object_id=3311, resource_id=5850, name="on_off", data_type="BOOLEAN")
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        resp = client.post(
            url,
            {"object_id": 3311, "resource_id": 5850, "operation_type": "write", "value": raw_val},
            content_type="application/json",
        )

        assert resp.status_code == status.HTTP_201_CREATED
        op = EndpointOperation.objects.get()
        assert op.int_value == expected

    @pytest.mark.parametrize("bad_val", ["yes", 2, -1, 1.5])
    def test_boolean_operation_rejects_invalid_values(self, client, admin_user, bad_val):
        endpoint = EndpointFactory(endpoint="urn:imei:bool-bad-device")
        ResourceTypeFactory(object_id=3311, resource_id=5850, name="on_off", data_type="BOOLEAN")
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        resp = client.post(
            url,
            {"object_id": 3311, "resource_id": 5850, "operation_type": "write", "value": bad_val},
            content_type="application/json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "value" in resp.json()

    @pytest.mark.parametrize(
        ("obj_id", "res_id", "data_type"),
        [
            (3, 9, "INTEGER"),
            (3, 13, "TIME"),
            (3303, 5700, "FLOAT"),
        ],
    )
    @pytest.mark.parametrize("bool_val", [True, False])
    def test_numeric_operations_reject_boolean_values(
        self, client, admin_user, obj_id, res_id, data_type, bool_val
    ):
        endpoint = EndpointFactory(endpoint=f"urn:imei:num-{obj_id}-{res_id}-{bool_val}")
        ResourceTypeFactory(
            object_id=obj_id, resource_id=res_id, name=f"rt_{data_type}", data_type=data_type
        )
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        resp = client.post(
            url,
            {
                "object_id": obj_id,
                "resource_id": res_id,
                "operation_type": "write",
                "value": bool_val,
            },
            content_type="application/json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "value" in resp.json()

    def test_opaque_operation_create_and_dispatch_sends_hex_json(self, client, admin_user):
        endpoint = EndpointFactory(endpoint="urn:imei:opaque-device")
        rt = ResourceTypeFactory(
            object_id=19000, resource_id=1, name="opaque_cfg", data_type="OPAQUE"
        )
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        resp = client.post(
            url,
            {
                "object_id": rt.object_id,
                "resource_id": rt.resource_id,
                "instance_id": 0,
                "operation_type": "write",
                "value": "deadbeef",
            },
            content_type="application/json",
        )
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.json()["value"] == "deadbeef"

        op = EndpointOperation.objects.get()
        assert bytes(op.binary_value) == b"\xde\xad\xbe\xef"

        captured: dict = {}

        def fake_put(req_url, **kwargs):
            captured["serialized"] = json.dumps(kwargs["json"])
            captured["json"] = kwargs["json"]
            return MagicMock(status_code=200)

        with patch("sensordata.tasks.requests.put", side_effect=fake_put) as mock_put:
            send_operation(op.id)

        mock_put.assert_called_once()
        assert captured["json"] == {
            "id": rt.resource_id,
            "kind": "singleResource",
            "value": "deadbeef",
            "type": "OPAQUE",
        }
        op.refresh_from_db()
        assert op.status == EndpointOperation.Status.CONFIRMED

    def test_opaque_operation_rejects_invalid_hex(self, client, admin_user):
        endpoint = EndpointFactory(endpoint="urn:imei:opaque-bad-device")
        ResourceTypeFactory(object_id=19000, resource_id=2, name="opaque_bad", data_type="OPAQUE")
        client.force_login(admin_user)
        url = reverse("endpoint-operations", args=[endpoint.endpoint])

        resp = client.post(
            url,
            {
                "object_id": 19000,
                "resource_id": 2,
                "operation_type": "write",
                "value": "not-valid-hex",
            },
            content_type="application/json",
        )

        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert "value" in resp.json()
