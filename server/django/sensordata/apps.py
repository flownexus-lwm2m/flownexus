#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.apps import AppConfig


class SensordataConfig(AppConfig):
    name = "sensordata"

    def ready(self) -> None:
        from core.audit import connect_auth_audit_signals

        from .live_events import connect_live_event_signals

        connect_auth_audit_signals()
        connect_live_event_signals()
