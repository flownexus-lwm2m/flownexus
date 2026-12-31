#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""/api/v1/ URLs; included at the root so schema paths carry the full prefix."""

from django.contrib.auth.decorators import login_not_required
from django.urls import include, re_path

from . import views
from .schema import PublicSchemaView

NAME = r"(?P<name>[^/]+)"
VERSION = r"(?P<version>[^/]+)"


def route(pattern: str, view, name: str):
    # Accept paths with and without the trailing slash, also for POST
    return re_path(rf"^{pattern}/?$", login_not_required(view.as_view()), name=name)


v1 = [
    route("me", views.MeView, "me"),
    route("firmware", views.FirmwareListView, "firmware-list"),
    route(f"firmware/{VERSION}", views.FirmwareDetailView, "firmware-detail"),
    route("endpoints", views.EndpointListView, "endpoint-list"),
    route(f"endpoints/{NAME}", views.EndpointDetailView, "endpoint-detail"),
    route(f"endpoints/{NAME}/values", views.LatestValuesView, "endpoint-values"),
    route(f"endpoints/{NAME}/history", views.HistoryView, "endpoint-history"),
    route(f"endpoints/{NAME}/events", views.EventListView, "endpoint-events"),
    route(f"endpoints/{NAME}/write", views.WriteView, "endpoint-write"),
    route(f"endpoints/{NAME}/execute", views.ExecuteView, "endpoint-execute"),
    route(f"endpoints/{NAME}/read", views.ReadView, "endpoint-read"),
    route(f"endpoints/{NAME}/operations", views.OperationListView, "operation-list"),
    route(
        rf"endpoints/{NAME}/operations/(?P<operation_id>[0-9]+)",
        views.OperationDetailView,
        "operation-detail",
    ),
    route(f"endpoints/{NAME}/observations", views.ObservationListView, "observation-list"),
    route(
        rf"endpoints/{NAME}/observations/(?P<observation_id>[0-9]+)",
        views.ObservationCancelView,
        "observation-cancel",
    ),
    route(f"endpoints/{NAME}/updates", views.UpdateListView, "update-list"),
    route(
        rf"endpoints/{NAME}/updates/(?P<update_id>[0-9]+)",
        views.UpdateDetailView,
        "update-detail",
    ),
    route(
        rf"endpoints/{NAME}/updates/(?P<update_id>[0-9]+)/cancel",
        views.UpdateCancelView,
        "update-cancel",
    ),
    route("schema", PublicSchemaView, "schema"),
]

app_name = "api"
urlpatterns = [
    re_path(r"^api/?$", login_not_required(views.ApiRootView.as_view()), name="api-root"),
    re_path(r"^api/v1/?$", login_not_required(views.V1IndexView.as_view()), name="v1-index"),
    re_path(r"^api/v1/", include(v1)),
    re_path(r"^api/", login_not_required(views.NotFoundView.as_view()), name="api-not-found"),
]
