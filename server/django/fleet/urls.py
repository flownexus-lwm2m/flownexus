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
]
