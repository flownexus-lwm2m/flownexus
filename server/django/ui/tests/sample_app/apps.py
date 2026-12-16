#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from fleet.metrics import TOP_N, Metric
from ui.customer_apps import CustomerAppConfig


class SampleAppConfig(CustomerAppConfig):
    name = "ui.tests.sample_app"
    label = "sample_app"
    verbose_name = "Sample App"
    slug = "sample"
    default = True
    theme_css = "sample_app/theme.css"
    fleet_metrics = (Metric("sample_models", "Device models", "/3/0/1", TOP_N, top=3),)
