#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from django.urls import path

from . import views

urlpatterns = [
    path("endpoints/", views.EndpointListView.as_view(), name="endpoint-list"),
    path(
        "endpoints/<str:endpoint_id>/", views.EndpointDetailView.as_view(), name="endpoint-detail"
    ),
    path(
        "endpoints/<str:endpoint_id>/resources/",
        views.EndpointResourceListView.as_view(),
        name="endpoint-resource-list",
    ),
    path(
        "endpoints/<str:endpoint_id>/firmware/",
        views.EndpointFirmwareView.as_view(),
        name="endpoint-firmware",
    ),
    path(
        "endpoints/<str:endpoint_id>/operations/",
        views.EndpointOperationView.as_view(),
        name="endpoint-operations",
    ),
    path("registration", views.PostRegistrationEventView.as_view(), name="post-registration-event"),
    path(
        "registration/batch",
        views.PostRegistrationBatchView.as_view(),
        name="post-registration-batch",
    ),
    path("resource/single", views.PostSingleResourceView.as_view(), name="post-single-resource"),
    path(
        "resource/composite",
        views.PostCompositeResourceView.as_view(),
        name="post-composite-resource",
    ),
    path(
        "resource/timestamped",
        views.PostTimestampedResourceView.as_view(),
        name="post-timestamped-resource",
    ),
    path(
        "resource/timestamped/batch",
        views.PostTimestampedBatchView.as_view(),
        name="post-timestamped-batch",
    ),
]
