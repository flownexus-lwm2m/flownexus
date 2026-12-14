#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.urls import path

from . import views

app_name = "ui"

urlpatterns = [
    path("home/", views.home, name="home"),
    path("switch-site/", views.switch_site, name="switch_site"),
]
