#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.urls import reverse

from sensordata.models import Endpoint, ResourceType, Site, SiteMembership

User = get_user_model()


@pytest.mark.django_db
class TestMockSetupCommands:
    def test_load_initial_resource_types_is_idempotent(self):
        call_command("load_initial_resource_types")
        first_count = ResourceType.objects.count()

        call_command("load_initial_resource_types")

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
class TestMockRegistrationHandling:
    def test_registration_event_marks_endpoint_as_registered(self, leshan_client, settings):
        settings.CELERY_TASK_ALWAYS_EAGER = True
        settings.CELERY_TASK_EAGER_PROPAGATES = True
        call_command("load_initial_resource_types")

        payload = {"ep": "urn:imei:123", "event": "registered", "time": "2026-01-01T00:00:00Z"}

        with patch("sensordata.tasks.read_device_object.delay"):
            response = leshan_client.post(
                reverse("post-registration-event"),
                payload,
                content_type="application/json",
            )

        assert response.status_code == 201
        endpoint = Endpoint.objects.get(endpoint="urn:imei:123")
        assert endpoint.registered is True
