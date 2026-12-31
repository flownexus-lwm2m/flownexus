#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from datetime import UTC

from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import exceptions, status
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.views import APIView

from sensordata import services
from sensordata.pagination import Listing

from .authentication import ApiTokenAuthentication, HasApiToken, require_capability
from .models import ApiToken
from .pagination import CursorPagination
from .serializers import (
    EndpointSerializer,
    EventSerializer,
    ExecuteRequestSerializer,
    FirmwareSerializer,
    FirmwareUpdateSerializer,
    FirmwareUploadRequestSerializer,
    ObservationRequestSerializer,
    ObservationSerializer,
    OperationSerializer,
    ReadRequestSerializer,
    ResourceValueSerializer,
    StartUpdateRequestSerializer,
    TokenInfoSerializer,
    WriteRequestSerializer,
)

PATH_FILTER = OpenApiParameter(
    "path",
    str,
    description=(
        "LwM2M path prefix filter, e.g. /3303 or /3303/0/5700. "
        "Repeat or comma-separate for multiple paths."
    ),
)

TIME_WINDOW = [
    OpenApiParameter(
        "from", OpenApiTypes.DATETIME, description="Start (inclusive), ISO 8601; UTC if naive"
    ),
    OpenApiParameter("to", OpenApiTypes.DATETIME, description="End (exclusive), ISO 8601"),
]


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


def _parse_paths(request) -> list[str]:
    raw_values = request.query_params.getlist("path")
    return [part.strip() for raw in raw_values for part in raw.split(",") if part.strip()]


def _link(request, name: str) -> str:
    return f"{request.build_absolute_uri(reverse(name)).rstrip('/')}/"


@extend_schema(exclude=True)
class ApiRootView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        return Response(
            {"v1": _link(request, "api:v1-index"), "schema": _link(request, "api:schema")}
        )


@extend_schema(exclude=True)
class V1IndexView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        return Response(
            {
                "version": "1",
                "schema": _link(request, "api:schema"),
                "me": _link(request, "api:me"),
                "endpoints": _link(request, "api:endpoint-list"),
                "firmware": _link(request, "api:firmware-list"),
            }
        )


@extend_schema(exclude=True)
class NotFoundView(APIView):
    authentication_classes = []
    permission_classes = []

    def _not_found(self, request, *args, **kwargs):
        raise exceptions.NotFound()

    get = post = put = patch = delete = head = options = _not_found


class ApiView(APIView):
    authentication_classes = [ApiTokenAuthentication]
    permission_classes = [HasApiToken]
    pagination_class = None
    allowed_query_params: frozenset[str] = frozenset()

    @property
    def principal(self) -> services.Principal:
        return self.request.auth.principal()

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        allowed: set[str] = set()
        if request.method in ("GET", "HEAD"):
            allowed.update(self.allowed_query_params)
            if self.pagination_class is not None:
                allowed.update(("limit", "cursor"))
        if api_settings.URL_FORMAT_OVERRIDE:
            allowed.add(api_settings.URL_FORMAT_OVERRIDE)
        unknown = sorted(set(request.query_params) - allowed)
        if unknown:
            raise exceptions.ValidationError(
                {name: ["Unknown query parameter."] for name in unknown}
            )

    def handle_exception(self, exc):
        if isinstance(exc, services.NotFound):
            detail = str(exc)
            if isinstance(self.request.auth, ApiToken) and detail.startswith("Endpoint "):
                detail = f"{detail.rstrip('.')} in site {self.request.auth.site.name!r}."
            exc = exceptions.NotFound(detail)
        elif isinstance(exc, services.PermissionDenied):
            exc = exceptions.PermissionDenied(str(exc))
        elif isinstance(exc, services.InvalidRequest):
            exc = exceptions.ValidationError(exc.errors)
        return super().handle_exception(exc)

    def paginate(self, listing: Listing, serializer_class, **context):
        paginator = self.pagination_class()
        page = paginator.paginate_listing(listing, self.request)
        data = serializer_class(page, many=True, context=context).data
        return paginator.get_paginated_response(data)


class MeView(ApiView):
    @extend_schema(
        operation_id="me",
        description="Site, scope, and metadata of the authenticated API token.",
        responses=TokenInfoSerializer,
    )
    def get(self, request):
        return Response(TokenInfoSerializer(request.auth).data)


class EndpointListView(ApiView):
    pagination_class = CursorPagination
    allowed_query_params = frozenset({"q", "state", "fw", "sort"})

    @extend_schema(
        operation_id="endpoints_list",
        description="Endpoints of the token's site. A cursor is valid only for its sort.",
        parameters=[
            OpenApiParameter("q", str, description="Part of the endpoint name"),
            OpenApiParameter("state", str, enum=list(services.STATE_FILTERS)),
            OpenApiParameter(
                "fw", str, description=f"Reported 3/0/3, {services.NOT_REPORTED} for none"
            ),
            OpenApiParameter(
                "sort", str, enum=[f"{p}{s}" for s in services.ENDPOINT_SORTS for p in ("", "-")]
            ),
        ],
        responses=EndpointSerializer(many=True),
    )
    def get(self, request):
        now = timezone.now()
        query = services.EndpointQuery.from_params(request.query_params)
        listing = services.query_endpoints(self.principal, query, now=now)
        return self.paginate(listing, EndpointSerializer, now=now)


class EndpointDetailView(ApiView):
    @extend_schema(
        operation_id="endpoints_retrieve",
        description="Endpoint in the token's site; returns 404 if absent or in another site.",
        responses=EndpointSerializer,
    )
    def get(self, request, name):
        endpoint = services.get_endpoint(self.principal, name)
        return Response(EndpointSerializer(endpoint).data)


class LatestValuesView(ApiView):
    allowed_query_params = frozenset({"path"})

    @extend_schema(
        operation_id="endpoints_values_latest",
        description="Newest value of each resource the endpoint has reported.",
        parameters=[PATH_FILTER],
        responses=ResourceValueSerializer(many=True),
    )
    def get(self, request, name):
        values = services.latest_values(self.principal, name, path=_parse_paths(request))
        return Response(ResourceValueSerializer(values, many=True).data)


class HistoryView(ApiView):
    pagination_class = CursorPagination
    allowed_query_params = frozenset({"path", "from", "to"})

    @extend_schema(
        operation_id="endpoints_history",
        description=(
            "Stored values, newest first, optionally below LwM2M paths. Registration lifecycle "
            "events are stored under /10240 (/10240/0/0 ep_registered, /10240/0/1 "
            "ep_unregistered, /10240/0/2 ep_registration_update)."
        ),
        parameters=[PATH_FILTER, *TIME_WINDOW],
        responses=ResourceValueSerializer(many=True),
    )
    def get(self, request, name):
        values = services.resource_history(
            self.principal,
            name,
            path=_parse_paths(request),
            start=_parse_time(request, "from"),
            end=_parse_time(request, "to"),
        )
        return self.paginate(Listing(values, services.HISTORY_ORDER), ResourceValueSerializer)


class EventListView(ApiView):
    pagination_class = CursorPagination
    allowed_query_params = frozenset({"from", "to"})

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
        return self.paginate(Listing(events, services.EVENTS_ORDER), EventSerializer)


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


class ReadView(ApiView):
    @extend_schema(
        operation_id="endpoints_read",
        description="Queue a read of an object instance or a resource, delivered like a write but "
        "after all earlier writes and executes of the endpoint. Once the operation is confirmed, "
        "values and history contain the answer. Needs scope read+write.",
        request=ReadRequestSerializer,
        responses={202: OperationSerializer},
    )
    def post(self, request, name):
        body = ReadRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        operation = services.queue_read(self.principal, name, body.validated_data["path"])
        return Response(OperationSerializer(operation).data, status=status.HTTP_202_ACCEPTED)


class OperationListView(ApiView):
    pagination_class = CursorPagination
    allowed_query_params = frozenset({"status"})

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
        return self.paginate(Listing(operations, services.OPERATIONS_ORDER), OperationSerializer)


class OperationDetailView(ApiView):
    @extend_schema(operation_id="endpoints_operations_retrieve", responses=OperationSerializer)
    def get(self, request, name, operation_id):
        operation = services.get_operation(self.principal, name, operation_id)
        return Response(OperationSerializer(operation).data)


class ObservationListView(ApiView):
    permission_classes = [HasApiToken, require_capability(services.Capability.OPERATE)]
    pagination_class = CursorPagination

    @extend_schema(
        operation_id="endpoints_observations_list",
        description="LwM2M observations of the endpoint, oldest first.",
        responses=ObservationSerializer(many=True),
    )
    def get(self, request, name):
        observations = services.list_observations(self.principal, name)
        return self.paginate(
            Listing(observations, services.OBSERVATIONS_ORDER), ObservationSerializer
        )

    @extend_schema(
        operation_id="endpoints_observations_create",
        description="Observe an object instance or a resource. The observation is pending until "
        "the endpoint accepts it, and is renewed at each registration. gt, lt, and st need a "
        "numeric resource. Needs scope read+write.",
        request=ObservationRequestSerializer,
        responses={202: ObservationSerializer},
    )
    def post(self, request, name):
        body = ObservationRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        observation = services.create_observation(self.principal, name, **body.validated_data)
        return Response(ObservationSerializer(observation).data, status=status.HTTP_202_ACCEPTED)


class ObservationCancelView(ApiView):
    permission_classes = [HasApiToken, require_capability(services.Capability.OPERATE)]

    @extend_schema(
        operation_id="endpoints_observations_cancel",
        description="Cancel and delete an observation. Needs scope read+write.",
        responses={204: None},
    )
    def delete(self, request, name, observation_id):
        services.cancel_observation(self.principal, name, observation_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class FirmwareListView(ApiView):
    permission_classes = [HasApiToken, require_capability(services.Capability.MANAGE_FIRMWARE)]
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        operation_id="firmware_list",
        description="Available (non-deleted) firmware images, newest version first.",
        responses=FirmwareSerializer(many=True),
    )
    def get(self, request):
        images = services.list_firmware(self.principal)
        return Response(FirmwareSerializer(images, many=True).data)

    @extend_schema(
        operation_id="firmware_upload",
        description=(
            "Upload a global firmware image (multipart/form-data: version, file; at most 1 MB). "
            "Needs scope read+write+firmware."
        ),
        request={"multipart/form-data": FirmwareUploadRequestSerializer},
        responses={201: FirmwareSerializer},
    )
    def post(self, request):
        version = str(request.data.get("version") or "")
        binary = request.FILES.get("file")
        firmware = services.upload_firmware(self.principal, version, binary)
        return Response(FirmwareSerializer(firmware).data, status=status.HTTP_201_CREATED)


class FirmwareDetailView(ApiView):
    permission_classes = [HasApiToken, require_capability(services.Capability.MANAGE_FIRMWARE)]

    @extend_schema(
        operation_id="firmware_retrieve",
        description="One available (non-deleted) firmware image.",
        responses=FirmwareSerializer,
    )
    def get(self, request, version):
        firmware = services.get_firmware(self.principal, version)
        return Response(FirmwareSerializer(firmware).data)

    @extend_schema(
        operation_id="firmware_delete",
        description=(
            "Soft-delete a global firmware image; rejected with 400 while active updates use it. "
            "Needs scope read+write+firmware."
        ),
        responses={204: None},
    )
    def delete(self, request, version):
        services.delete_firmware(self.principal, version)
        return Response(status=status.HTTP_204_NO_CONTENT)


class UpdateListView(ApiView):
    permission_classes = [HasApiToken, require_capability(services.Capability.OPERATE)]
    pagination_class = CursorPagination
    allowed_query_params = frozenset({"status"})

    @extend_schema(
        operation_id="endpoints_updates_list",
        description="Firmware updates of the endpoint, newest first.",
        parameters=[
            OpenApiParameter(
                "status",
                str,
                description=(
                    "Filter by group (active, succeeded, failed, cancelled) "
                    "or state (pending, uri_sent, downloading, downloaded, updating, verifying)."
                ),
            )
        ],
        responses=FirmwareUpdateSerializer(many=True),
    )
    def get(self, request, name):
        updates = services.list_updates(
            self.principal, name, status=request.query_params.get("status")
        )
        return self.paginate(Listing(updates, services.UPDATES_ORDER), FirmwareUpdateSerializer)

    @extend_schema(
        operation_id="endpoints_updates_create",
        description=(
            "Start a firmware update on the endpoint and queue the LwM2M 5/0/1 Package URI write. "
            "Needs scope read+write."
        ),
        request=StartUpdateRequestSerializer,
        responses={202: FirmwareUpdateSerializer},
    )
    def post(self, request, name):
        body = StartUpdateRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        update = services.start_update(self.principal, name, body.validated_data["version"])
        update = services.get_update(self.principal, name, update.pk)
        return Response(FirmwareUpdateSerializer(update).data, status=status.HTTP_202_ACCEPTED)


class UpdateDetailView(ApiView):
    @extend_schema(
        operation_id="endpoints_updates_retrieve",
        description="One firmware update of the endpoint.",
        responses=FirmwareUpdateSerializer,
    )
    def get(self, request, name, update_id):
        update = services.get_update(self.principal, name, update_id)
        return Response(FirmwareUpdateSerializer(update).data)


class UpdateCancelView(ApiView):
    permission_classes = [HasApiToken, require_capability(services.Capability.OPERATE)]

    @extend_schema(
        operation_id="endpoints_updates_cancel",
        description="Cancel an active firmware update and abort its pending operations. "
        "Needs scope read+write.",
        request=None,
        responses={200: FirmwareUpdateSerializer},
    )
    def post(self, request, name, update_id):
        update = services.cancel_update(self.principal, name, update_id)
        update = services.get_update(self.principal, name, update.pk)
        return Response(FirmwareUpdateSerializer(update).data)
