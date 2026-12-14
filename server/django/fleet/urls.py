#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.urls import path

from . import views

app_name = "fleet"

urlpatterns = [
    path("", views.index, name="index"),
    path("endpoints/", views.endpoints, name="endpoints"),
    path("firmware/", views.firmware, name="firmware"),
    path("operations/", views.operations, name="operations"),
    path("issues/", views.issues, name="issues"),
    path("logs/", views.logs, name="logs"),
    path("settings/", views.settings, name="settings"),
    path("profile/", views.profile, name="profile"),
]
