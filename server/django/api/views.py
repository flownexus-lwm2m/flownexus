#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import UTC

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, status
from rest_framework.pagination import CursorPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from sensordata import services

from .authentication import ApiTokenAuthentication, HasApiToken
from .serializers import (
    EndpointSerializer,
    EventSerializer,
    ExecuteRequestSerializer,
    OperationSerializer,
    ResourceValueSerializer,
    WriteRequestSerializer,
)

TIME_WINDOW = [
    OpenApiParameter(
        "from", OpenApiTypes.DATETIME, description="Start (inclusive), ISO 8601; UTC if naive"
    ),
    OpenApiParameter("to", OpenApiTypes.DATETIME, description="End (exclusive), ISO 8601"),
]


class Pagination(CursorPagination):
    page_size = 100
    page_size_query_param = "limit"
    max_page_size = 1000


def pagination(*ordering: str) -> type[Pagination]:
    return type("Pagination", (Pagination,), {"ordering": ordering})


def _parse_time(request, name: str):
    raw = request.query_params.get(name)
    if not raw:
        return None
    value = parse_datetime(raw.replace(" ", "+"))
    if value is None:
        raise exceptions.ValidationError({name: "Expected an ISO 8601 date and time."})
    if timezone.is_naive(value):
        value = value.replace(tzinfo=UTC)
    return value


class ApiView(APIView):
    authentication_classes = [ApiTokenAuthentication]
    permission_classes = [HasApiToken]

    @property
    def principal(self) -> services.Principal:
        return self.request.auth.principal()

    def handle_exception(self, exc):
        if isinstance(exc, services.NotFound):
            exc = exceptions.NotFound(str(exc))
        elif isinstance(exc, services.PermissionDenied):
            exc = exceptions.PermissionDenied(str(exc))
        elif isinstance(exc, services.InvalidRequest):
            exc = exceptions.ValidationError(exc.errors)
        return super().handle_exception(exc)

    def paginate(self, queryset, serializer_class, **context):
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(queryset, self.request, view=self)
        data = serializer_class(page, many=True, context=context).data
        return paginator.get_paginated_response(data)


class EndpointListView(ApiView):
    pagination_class = pagination("endpoint")

    @extend_schema(operation_id="endpoints_list", responses=EndpointSerializer(many=True))
    def get(self, request):
        endpoints = services.list_endpoints(self.principal)
        return self.paginate(endpoints, EndpointSerializer, now=timezone.now())


class EndpointDetailView(ApiView):
    @extend_schema(operation_id="endpoints_retrieve", responses=EndpointSerializer)
    def get(self, request, name):
        endpoint = services.get_endpoint(self.principal, name)
        return Response(EndpointSerializer(endpoint).data)


class LatestValuesView(ApiView):
    @extend_schema(
        operation_id="endpoints_values_latest",
        description="Newest value of each resource the endpoint has reported.",
        responses=ResourceValueSerializer(many=True),
    )
    def get(self, request, name):
        values = services.latest_values(self.principal, name)
        return Response(ResourceValueSerializer(values, many=True).data)


class HistoryView(ApiView):
    pagination_class = pagination(
        "-timestamp_created", "resource_type_id", "instance_id", "resource_instance_id"
    )

    @extend_schema(
        operation_id="endpoints_history",
        description="Stored values, newest first, optionally below an LwM2M path.",
        parameters=[
            OpenApiParameter("path", str, description="LwM2M path filter, e.g. /3303/0/5700"),
            *TIME_WINDOW,
        ],
        responses=ResourceValueSerializer(many=True),
    )
    def get(self, request, name):
        values = services.resource_history(
            self.principal,
            name,
            path=request.query_params.get("path"),
            start=_parse_time(request, "from"),
            end=_parse_time(request, "to"),
        )
        return self.paginate(values, ResourceValueSerializer)


class EventListView(ApiView):
    pagination_class = pagination("-time", "-id")

    @extend_schema(
        operation_id="endpoints_events",
        description="Events (one LwM2M Send or read) with their values, newest first.",
        parameters=TIME_WINDOW,
        responses=EventSerializer(many=True),
    )
    def get(self, request, name):
        events = services.list_events(
            self.principal,
            name,
            start=_parse_time(request, "from"),
            end=_parse_time(request, "to"),
        )
        return self.paginate(events, EventSerializer)


class WriteView(ApiView):
    @extend_schema(
        operation_id="endpoints_write",
        description="Queue a write. A registered endpoint gets it at once, a sleeping or "
        "unregistered one on its next registration or update. Needs scope read+write.",
        request=WriteRequestSerializer,
        responses={202: OperationSerializer},
    )
    def post(self, request, name):
        body = WriteRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        operation = services.queue_write(
            self.principal, name, body.validated_data["path"], body.validated_data["value"]
        )
        return Response(OperationSerializer(operation).data, status=status.HTTP_202_ACCEPTED)


class ExecuteView(ApiView):
    @extend_schema(
        operation_id="endpoints_execute",
        description="Queue an execute, delivered like a write. Needs scope read+write.",
        request=ExecuteRequestSerializer,
        responses={202: OperationSerializer},
    )
    def post(self, request, name):
        body = ExecuteRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        operation = services.queue_execute(self.principal, name, body.validated_data["path"])
        return Response(OperationSerializer(operation).data, status=status.HTTP_202_ACCEPTED)


class OperationListView(ApiView):
    pagination_class = pagination("-id")

    @extend_schema(
        operation_id="endpoints_operations_list",
        description="Operations of the endpoint, newest first, including FOTA operations.",
        parameters=[OpenApiParameter("status", str, description="Filter, e.g. queued")],
        responses=OperationSerializer(many=True),
    )
    def get(self, request, name):
        operations = services.list_operations(
            self.principal, name, status=request.query_params.get("status")
        )
        return self.paginate(operations, OperationSerializer)


class OperationDetailView(ApiView):
    @extend_schema(operation_id="endpoints_operations_retrieve", responses=OperationSerializer)
    def get(self, request, name, operation_id):
        operation = services.get_operation(self.principal, name, operation_id)
        return Response(OperationSerializer(operation).data)
