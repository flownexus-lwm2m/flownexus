#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import django.db.models.deletion
from django.db import migrations, models


def backfill_firmware_update_status(apps, schema_editor):
    FirmwareUpdate = apps.get_model("sensordata", "FirmwareUpdate")
    state_to_status = {
        0: "PENDING",
        1: "DOWNLOADING",
        2: "DOWNLOADED",
        3: "UPDATING",
    }

    seen_active_endpoints = set()
    for fw_update in FirmwareUpdate.objects.order_by("-timestamp_created", "-pk"):
        if fw_update.result == 1:
            fw_update.status = "SUCCEEDED"
            fw_update.completed_at = fw_update.timestamp_updated
        elif fw_update.result >= 2:
            fw_update.status = "FAILED"
            fw_update.completed_at = fw_update.timestamp_updated
        else:
            if fw_update.endpoint_id in seen_active_endpoints:
                fw_update.status = "FAILED"
                fw_update.failure_reason = "Superseded by a newer active update during migration"
                fw_update.completed_at = fw_update.timestamp_updated
            else:
                seen_active_endpoints.add(fw_update.endpoint_id)
                fw_update.status = state_to_status.get(fw_update.state, "PENDING")
        fw_update.save(update_fields=["status", "failure_reason", "completed_at"])


class Migration(migrations.Migration):

    dependencies = [
        ("sensordata", "0003_endpointoperation_instance_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="firmwareupdate",
            name="completed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="firmwareupdate",
            name="failure_reason",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AddField(
            model_name="firmwareupdate",
            name="status",
            field=models.CharField(
                choices=[
                    ("PENDING", "Pending"),
                    ("URI_SENT", "URI Sent"),
                    ("DOWNLOADING", "Downloading"),
                    ("DOWNLOADED", "Downloaded"),
                    ("UPDATING", "Updating"),
                    ("SUCCEEDED", "Succeeded"),
                    ("FAILED", "Failed"),
                    ("CANCELLED", "Cancelled"),
                ],
                default="PENDING",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="endpointoperation",
            name="status",
            field=models.CharField(
                choices=[
                    ("SENDING", "Sending"),
                    ("QUEUED", "Queued"),
                    ("CONFIRMED", "Confirmed"),
                    ("FAILED", "Failed"),
                    ("AMBIGUOUS", "Ambiguous"),
                    ("CANCELLED", "Cancelled"),
                ],
                default="QUEUED",
                max_length=100,
            ),
        ),
        migrations.AlterField(
            model_name="firmwareupdate",
            name="execute_operation",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="execute_operation",
                to="sensordata.endpointoperation",
            ),
        ),
        migrations.AlterField(
            model_name="firmwareupdate",
            name="send_uri_operation",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="send_uri_operation",
                to="sensordata.endpointoperation",
            ),
        ),
        migrations.RunPython(
            backfill_firmware_update_status,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AddConstraint(
            model_name="firmwareupdate",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "PENDING",
                            "URI_SENT",
                            "DOWNLOADING",
                            "DOWNLOADED",
                            "UPDATING",
                        ],
                    )
                ),
                fields=("endpoint",),
                name="unique_active_firmware_update_per_endpoint",
            ),
        ),
    ]
