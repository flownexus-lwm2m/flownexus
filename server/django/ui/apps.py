#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.apps import AppConfig
from django.core import checks


class UiConfig(AppConfig):
    name = "ui"

    def ready(self):
        from .customer_apps import check_registered_apps

        checks.register(check_registered_apps)
