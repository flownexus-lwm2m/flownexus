#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import io
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse

from sensordata import services
from sensordata.models import (
    Endpoint,
    EndpointOperation,
    Firmware,
    FirmwareUpdate,
    Resource,
    ResourceType,
    Site,
    SiteMembership,
)
from sensordata.services import Principal

User = get_user_model()


@pytest.mark.django_db
class TestMockSetupCommands:
    def test_sync_lwm2m_models_is_idempotent(self):
        call_command("sync_lwm2m_models")
        first_count = ResourceType.objects.count()

        call_command("sync_lwm2m_models")

        assert ResourceType.objects.count() == first_count
        assert ResourceType.objects.get(object_id=10240, resource_id=0).name == "ep_registered"

    def test_load_scenario_updates_existing_records(self):
        call_command("load_scenario", config="test-minimal")

        warehouse = Site.objects.get(name="Test Site")
        warehouse.description = "outdated"
        warehouse.save(update_fields=["description"])

        user = User.objects.get(username="test-user")
        membership = SiteMembership.objects.get(user=user, site=warehouse)
        membership.role = SiteMembership.Role.ADMIN
        membership.fleet_access = False
        membership.save(update_fields=["role", "fleet_access"])

        call_command("load_scenario", config="test-minimal")

        warehouse.refresh_from_db()
        membership.refresh_from_db()

        assert warehouse.description == "Test site for automated testing"
        assert membership.role == SiteMembership.Role.VIEWER
        assert membership.fleet_access is True

    def test_load_scenario_fails_for_missing_file(self):
        with pytest.raises(CommandError):
            call_command("load_scenario", config="missing-scenario")


@pytest.mark.django_db
class TestReviewScenario:
    def test_review_scenario_is_complete_and_idempotent(self, settings, tmp_path):
        settings.MEDIA_ROOT = tmp_path
        call_command("sync_lwm2m_models", stdout=io.StringIO())
        call_command("load_scenario", config="review", stdout=io.StringIO())

        admin = User.objects.get(username="admin")
        states = dict(
            services.fleet_endpoints(Principal.for_user(admin)).values_list(
                "endpoint", "fleet_state"
            )
        )
        html_endpoint = Endpoint.objects.get(endpoint__contains="<img").endpoint
        assert {states[name] for name in ("urn:imei:900001", "urn:imei:900006", html_endpoint)} == {
            "online"
        }
        assert states["urn:imei:900002"] == "sleeping"
        assert states["urn:imei:900003"] == "offline"
        assert states["urn:imei:900004"] == "never"
        assert states["urn:imei:900007"] == "online"
        assert Endpoint.objects.get(endpoint="urn:imei:900007").site.is_default
        assert Site.objects.filter(name="Empty Depot").exists()
        assert not Endpoint.objects.filter(site__name="Empty Depot").exists()

        assert Firmware.objects.filter(is_deleted=True).exists()
        assert FirmwareUpdate.objects.filter(status="FAILED").count() == 2
        assert FirmwareUpdate.objects.filter(status="PENDING").count() == 1
        assert FirmwareUpdate.objects.filter(status="SUCCEEDED").count() == 1
        assert EndpointOperation.objects.filter(status="FAILED").count() == 3
        failed = EndpointOperation.objects.filter(status="FAILED").order_by("id").first()
        assert failed.actor == "user:operator-main"
        assert failed.created_by_role == "OPERATOR"
        assert Resource.objects.filter(
            endpoint__endpoint=html_endpoint, str_value__contains="<script>"
        ).exists()
        assert SiteMembership.objects.get(user__username="customer-main").fleet_access is False
        assert (
            SiteMembership.objects.get(user__username="viewer-both", site__name="Empty Depot").role
            == "VIEWER"
        )

        counts = (
            Endpoint.objects.count(),
            Firmware.objects.count(),
            FirmwareUpdate.objects.count(),
            EndpointOperation.objects.count(),
            Resource.objects.count(),
        )
        call_command("load_scenario", config="review", stdout=io.StringIO())
        assert (
            Endpoint.objects.count(),
            Firmware.objects.count(),
            FirmwareUpdate.objects.count(),
            EndpointOperation.objects.count(),
            Resource.objects.count(),
        ) == counts
        states_again = dict(
            services.fleet_endpoints(Principal.for_user(admin)).values_list(
                "endpoint", "fleet_state"
            )
        )
        assert states_again == states
        assert len(list(tmp_path.glob("*.bin"))) == Firmware.objects.count()


@pytest.mark.django_db
class TestMockRegistrationHandling:
    def test_registration_event_marks_endpoint_as_registered(self, leshan_client, settings):
        settings.CELERY_TASK_ALWAYS_EAGER = True
        settings.CELERY_TASK_EAGER_PROPAGATES = True
        call_command("sync_lwm2m_models")

        payload = {
            "ep": "urn:imei:123",
            "event": "registered",
            "time": "2026-01-01T00:00:00Z",
            "transport_security": "plaintext",
        }

        with patch("sensordata.tasks.read_device_object.delay"):
            response = leshan_client.post(
                reverse("post-registration-event"),
                payload,
                content_type="application/json",
            )

        assert response.status_code == 201
        endpoint = Endpoint.objects.get(endpoint="urn:imei:123")
        assert endpoint.registered is True
