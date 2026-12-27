#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
import http.server
import io
import os
import sys
import threading
from unittest.mock import patch

# Add project root to sys.path to find devtools package
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../../../")))


from django.conf import settings
from django.core.management import call_command
from django.test import LiveServerTestCase, override_settings

from devtools.mock.device_simulator import MockBackend, MockLeshanHandler
from sensordata.models import Endpoint, Observation, Resource
from sensordata.tasks import reconcile_observations


@override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
class MockSimulationIntegrationTest(LiveServerTestCase):
    def setUp(self):
        call_command("sync_lwm2m_models", stdout=io.StringIO())

    def test_mock_simulation_ingestion(self):
        """
        Verify that the MockBackend can register devices and push telemetry
        to a live Django server.
        """
        config = {
            "type": "mock",
            "url": f"{self.live_server_url}/flownexus/ingest",
            "leshan_token": settings.LESHAN_TOKEN,
            "device_count": 2,
            "interval": 0.1,
            "duration": 0.5,  # Run for 0.5 seconds
            "enable_leshan_api": False,
        }

        backend = MockBackend(config)

        # This will block until duration is reached or keyboard interrupt
        # Since we set duration=0.5, it should return fairly quickly.
        backend.start()

        # Verify Endpoints were created
        self.assertEqual(Endpoint.objects.count(), 2)

        # Verify Resources (Telemetry) were created
        # Each device sends 2 resources per interval.
        # With 0.5s duration and 0.1s interval, we expect ~5-6 ticks.
        # Plus 1 registration resource per device.
        # We just check if at least some resources exist.
        self.assertGreater(Resource.objects.count(), 4)

        # Verify specific resource types (3303 and 3304)
        temp_resources = Resource.objects.filter(resource_type__object_id=3303)
        self.assertGreater(temp_resources.count(), 0)

        hum_resources = Resource.objects.filter(resource_type__object_id=3304)
        self.assertGreater(hum_resources.count(), 0)

        print(
            f"Verified {Endpoint.objects.count()} endpoints and "
            f"{Resource.objects.count()} resources."
        )

    def test_observed_value_is_notified_instead_of_sent(self):
        backend = MockBackend(
            {
                "url": f"{self.live_server_url}/flownexus/ingest",
                "leshan_token": settings.LESHAN_TOKEN,
            }
        )
        server = http.server.HTTPServer(("127.0.0.1", 0), MockLeshanHandler)
        server.mock_backend = backend
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        with patch("sensordata.tasks.LESHAN_URI", f"http://127.0.0.1:{server.server_port}/api"):
            self.assertTrue(backend._register_device(1))
            endpoint = Endpoint.objects.get()
            row = Observation.objects.create(endpoint=endpoint, path="/3303/0/5700", pmin=1)
            unknown = Observation.objects.create(endpoint=endpoint, path="/3303/7")
            reconcile_observations(endpoint.endpoint)
            row.refresh_from_db()
            unknown.refresh_from_db()
            self.assertEqual(row.status, Observation.Status.ACTIVE)
            self.assertEqual(unknown.status, Observation.Status.FAILED)
            self.assertEqual(backend.observed, {endpoint.endpoint: {"/3303/0/5700"}})

            initial = row.last_notification_at
            backend._send_telemetry(1, 0)
            row.refresh_from_db()
            self.assertGreater(row.last_notification_at, initial)
            temperatures = Resource.objects.filter(resource_type__object_id=3303)
            self.assertEqual(temperatures.count(), 2)
            self.assertEqual(Resource.objects.filter(resource_type__object_id=3304).count(), 1)

            row.delete()
            reconcile_observations(endpoint.endpoint)
            self.assertEqual(backend.observed, {endpoint.endpoint: set()})
