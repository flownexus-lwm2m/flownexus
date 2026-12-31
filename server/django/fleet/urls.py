#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.urls import path, re_path
from django.views.generic.base import RedirectView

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
    re_path(rf"^endpoints/{NAME}/lwm2m/write/$", views.endpoint_write, name="endpoint-write"),
    re_path(rf"^endpoints/{NAME}/lwm2m/read/$", views.endpoint_read, name="endpoint-read"),
    re_path(rf"^endpoints/{NAME}/lwm2m/execute/$", views.endpoint_execute, name="endpoint-execute"),
    re_path(
        rf"^endpoints/{NAME}/observations/create/$",
        views.observation_create,
        name="observation-create",
    ),
    re_path(
        rf"^endpoints/{NAME}/observations/cancel/$",
        views.observation_cancel,
        name="observation-cancel",
    ),
    re_path(rf"^endpoints/{NAME}/(?P<tab>{TAB_PATTERN})/$", views.endpoint, name="endpoint-tab"),
    path("firmware/", views.firmware, name="firmware"),
    path("firmware/upload/", views.firmware_upload, name="firmware-upload"),
    path("firmware/<int:pk>/download/", views.firmware_download, name="firmware-download"),
    path("firmware/delete/", views.firmware_delete, name="firmware-delete"),
    path("firmware/restore/", views.firmware_restore, name="firmware-restore"),
    path("firmware/updates/", views.firmware_updates, name="firmware-updates"),
    path("firmware/rollouts/", views.firmware_rollouts, name="firmware-rollouts"),
    path("firmware/updates/start/", views.update_start, name="update-start"),
    path("firmware/updates/cancel/", views.update_cancel, name="update-cancel"),
    path("operations/", views.operations, name="operations"),
    path("issues/", views.issues, name="issues"),
    path("logs/", views.logs, name="logs"),
    path("settings/", views.settings, name="settings"),
    path("settings/tokens/", views.settings_tokens, name="settings-tokens"),
    path("settings/sites/", views.settings_sites, name="settings-sites"),
    path("settings/members/save/", views.member_save, name="member-save"),
    path("settings/members/remove/", views.member_remove, name="member-remove"),
    path("settings/tokens/create/", views.token_create, name="token-create"),
    path("settings/tokens/revoke/", views.token_revoke, name="token-revoke"),
    path("settings/sites/create/", views.site_create, name="site-create"),
    path("settings/sites/edit/", views.site_edit, name="site-edit"),
    path("settings/users/create/", views.user_create, name="user-create"),
    path("settings/users/superuser/", views.user_superuser, name="user-superuser"),
    path("settings/endpoints/move/", views.endpoints_move, name="endpoints-move"),
    path(
        "profile/",
        RedirectView.as_view(pattern_name="account", permanent=True),
        name="profile",
    ),
]
