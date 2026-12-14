#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0001_initial"),
        ("sensordata", "0005_sitemembership_roles"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="LatestResource",
            fields=[
                (
                    "pk",
                    models.CompositePrimaryKey(
                        "endpoint",
                        "resource_type",
                        "instance_id",
                        "resource_instance_id",
                        blank=True,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "endpoint",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        to="sensordata.endpoint",
                    ),
                ),
                (
                    "resource_type",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="sensordata.resourcetype",
                    ),
                ),
                ("instance_id", models.IntegerField(default=0)),
                ("resource_instance_id", models.IntegerField(default=-1)),
                ("int_value", models.BigIntegerField(blank=True, null=True)),
                ("float_value", models.FloatField(blank=True, null=True)),
                ("str_value", models.TextField(blank=True, null=True)),
                ("binary_value", models.BinaryField(blank=True, null=True)),
                ("timestamp_created", models.DateTimeField()),
            ],
        ),
        migrations.AddField(
            model_name="endpoint",
            name="firmware_version",
            field=models.TextField(
                blank=True,
                db_default="",
                default="",
                editable=False,
                help_text="Newest reported 3/0/3",
            ),
        ),
        migrations.AddField(
            model_name="endpoint",
            name="firmware_version_key",
            field=models.TextField(
                blank=True,
                db_default="",
                default="",
                editable=False,
                help_text="Sort key of firmware_version",
            ),
        ),
        migrations.AddField(
            model_name="endpointoperation",
            name="actor",
            field=models.CharField(
                db_default="", default="", editable=False, max_length=255
            ),
        ),
        migrations.AddField(
            model_name="endpointoperation",
            name="api_token",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="api.apitoken",
            ),
        ),
        migrations.AddField(
            model_name="endpointoperation",
            name="created_by",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="endpointoperation",
            name="created_by_role",
            field=models.CharField(
                choices=[
                    ("VIEWER", "Viewer"),
                    ("OPERATOR", "Operator"),
                    ("ADMIN", "Admin"),
                    ("SUPERUSER", "Superuser"),
                ],
                db_default="",
                default="",
                editable=False,
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="endpointoperation",
            name="timestamp_confirmed",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="firmwareupdate",
            name="cancelled_by",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="firmwareupdate",
            name="created_by",
            field=models.ForeignKey(
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddIndex(
            model_name="resource",
            index=models.Index(
                fields=["endpoint", "-timestamp_created"],
                name="resource_endpoint_time_idx",
            ),
        ),
    ]
