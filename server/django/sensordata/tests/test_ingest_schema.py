#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.urls import reverse

from sensordata.factories import EndpointFactory, FirmwareFactory
from sensordata.fota import start_firmware_update
from sensordata.models import EndpointOperation, Resource


@pytest.mark.django_db
class TestIngestScenarios:
    @pytest.fixture(autouse=True)
    def load_resource_types(self):
        call_command("sync_lwm2m_models")

    def _post_timestamped(self, leshan_client, payload: dict):
        return leshan_client.post(
            reverse("post-timestamped-resource"),
            {**payload, "transport_security": "plaintext"},
            content_type="application/json",
        )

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


def test_openapi_schema_generates_with_zero_warnings():
    out = StringIO()
    err = StringIO()
    call_command("spectacular", "--validate", "--fail-on-warn", stdout=out, stderr=err)
    assert err.getvalue() == ""
    assert "endpoints_resources_retrieve" not in out.getvalue()
