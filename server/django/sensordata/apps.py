#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.apps import AppConfig


class SensordataConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "sensordata"

    def ready(self) -> None:
        from core.audit import connect_auth_audit_signals

        connect_auth_audit_signals()
