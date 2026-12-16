#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("sensordata", "0008_resource_index_and_compression")]
AFTER = [("sensordata", "0010_endpoint_site_required")]


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


@pytest.mark.django_db(transaction=True)
def test_endpoints_without_site_join_the_default_site():
    old_apps = _migrate(BEFORE)
    try:
        Site = old_apps.get_model("sensordata", "Site")
        Endpoint = old_apps.get_model("sensordata", "Endpoint")
        Endpoint.objects.all().delete()
        Site.objects.all().delete()
        existing = Site.objects.create(name="Default", is_active=False)
        placed = Site.objects.create(name="Depot")
        Endpoint.objects.create(endpoint="loose")
        Endpoint.objects.create(endpoint="placed", site=placed)

        new_apps = _migrate(AFTER)

        Site = new_apps.get_model("sensordata", "Site")
        Endpoint = new_apps.get_model("sensordata", "Endpoint")
        default = Site.objects.get(is_default=True)
        assert (default.pk, default.is_active) == (existing.pk, True)
        sites = dict(Endpoint.objects.values_list("endpoint", "site__name"))
        assert sites == {"loose": "Default", "placed": "Depot"}
    finally:
        _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
