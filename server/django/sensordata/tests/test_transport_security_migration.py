#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

BEFORE = [("sensordata", "0015_firmwareupdate_verifying_status")]
AFTER = [("sensordata", "0016_endpoint_transport_security")]


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    return executor.loader.project_state(targets).apps


@pytest.mark.django_db(transaction=True)
def test_existing_and_raw_rows_get_an_unknown_transport():
    old_apps = _migrate(BEFORE)
    try:
        Site = old_apps.get_model("sensordata", "Site")
        Endpoint = old_apps.get_model("sensordata", "Endpoint")
        Endpoint.objects.all().delete()
        site = Site.objects.filter(is_default=True).first() or Site.objects.create(
            name="Default", is_default=True
        )
        Endpoint.objects.create(endpoint="old", site=site)

        new_apps = _migrate(AFTER)

        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO sensordata_endpoint (endpoint, site_id, registered) "
                "VALUES ('raw', %s, false)",
                [site.pk],
            )
        Endpoint = new_apps.get_model("sensordata", "Endpoint")
        values = dict(Endpoint.objects.values_list("endpoint", "transport_security"))
        assert values == {"old": "", "raw": ""}
    finally:
        _migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
