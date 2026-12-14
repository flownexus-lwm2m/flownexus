#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.urls import path, re_path

from api.urls import NAME

from . import views
from .views.endpoint import TAB_PATTERN

app_name = "fleet"

urlpatterns = [
    path("", views.index, name="index"),
    path("endpoints/", views.endpoints, name="endpoints"),
    path("endpoints.csv", views.endpoints_export, name="endpoints-export"),
    re_path(rf"^endpoints/{NAME}/$", views.endpoint, name="endpoint"),
    re_path(rf"^endpoints/{NAME}/reboot/$", views.endpoint_reboot, name="endpoint-reboot"),
    re_path(rf"^endpoints/{NAME}/(?P<tab>{TAB_PATTERN})/$", views.endpoint, name="endpoint-tab"),
    path("firmware/", views.firmware, name="firmware"),
    path("operations/", views.operations, name="operations"),
    path("issues/", views.issues, name="issues"),
    path("logs/", views.logs, name="logs"),
    path("settings/", views.settings, name="settings"),
    path("profile/", views.profile, name="profile"),
]
