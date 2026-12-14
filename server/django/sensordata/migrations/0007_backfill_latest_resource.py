#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.db import migrations

from sensordata.versions import version_key

KEY = "endpoint_id, resource_type_id, instance_id, resource_instance_id"
COLUMNS = f"{KEY}, int_value, float_value, str_value, binary_value, timestamp_created"
FILL_LATEST = f"""
    INSERT INTO sensordata_latestresource ({COLUMNS})
    SELECT DISTINCT ON ({KEY}) {COLUMNS}
    FROM sensordata_resource
    ORDER BY {KEY}, timestamp_created DESC
"""


def fill_firmware_versions(apps, schema_editor):
    Endpoint = apps.get_model("sensordata", "Endpoint")
    LatestResource = apps.get_model("sensordata", "LatestResource")
    reported = LatestResource.objects.filter(
        resource_type__object_id=3,
        resource_type__resource_id=3,
        instance_id=0,
        resource_instance_id=-1,
    ).values_list("endpoint_id", "str_value")
    endpoints = []
    for endpoint_id, value in reported:
        version = (value or "").strip()
        if version:
            endpoints.append(
                Endpoint(pk=endpoint_id, firmware_version=version, firmware_version_key=version_key(version))
            )
    Endpoint.objects.bulk_update(
        endpoints, ["firmware_version", "firmware_version_key"], batch_size=1000
    )


class Migration(migrations.Migration):
    dependencies = [
        ("sensordata", "0006_endpoint_fleet_fields"),
    ]

    operations = [
        migrations.RunSQL(FILL_LATEST, "DELETE FROM sensordata_latestresource"),
        migrations.RunPython(fill_firmware_versions, migrations.RunPython.noop),
    ]
