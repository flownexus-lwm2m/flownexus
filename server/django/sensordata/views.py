#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core import audit
from core.logging import actor_from_user, get_logger, log_context
from core.permissions import HasLeshanToken

from .actors import Actor
from .fota import start_firmware_update
from .ingest import (
    IngestError,
    Source,
    TransportDowngradeError,
    ingest_composite,
    ingest_single,
    ingest_timestamped,
    record_registration_event,
)
from .models import Endpoint, EndpointOperation, FirmwareUpdate, Resource
from .serializers.generic_serializer import (
    EndpointOperationSerializer,
    EndpointSerializer,
    FirmwareSerializer,
    FirmwareUpdateSerializer,
)
from .serializers.ingest import (
    CompositeResourceSerializer,
    RegistrationEventSerializer,
    SingleResourceSerializer,
    TimestampedResourceSerializer,
)

log = get_logger(__name__)

# API Views


def _extract_device_id(data) -> str | None:
    if isinstance(data, dict):
        ep = data.get("ep")
        if isinstance(ep, str) and ep:
            return ep
    return None


def _api_actor(request) -> str:
    user = getattr(request, "user", None)
    if getattr(user, "is_authenticated", False):
        return actor_from_user(user)
    return "system"


def _request_actor(request, endpoint: Endpoint) -> Actor:
    user = getattr(request, "user", None)
    if getattr(user, "is_authenticated", False):
        return Actor.for_user(user, endpoint.site_id)
    return Actor()


def _resource_data(resource) -> dict:
    return {
        "resource_type": str(resource.resource_type),
        "instance_id": resource.instance_id,
        "resource_instance_id": resource.resource_instance_id,
        "value": resource.get_value(),
        "timestamp_created": resource.timestamp_created,
    }


class IngestView(APIView):
    authentication_classes = []
    permission_classes = [HasLeshanToken]
    endpoint_view: str
    log_message: str

    def ingest(self, data: dict) -> None:
        raise NotImplementedError

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
            with transaction.atomic():
                self.ingest(serializer.validated_data)
        except TransportDowngradeError as exc:
            audit.transport_downgrade_blocked(
                exc.ep, recorded=exc.recorded, endpoint_view=self.endpoint_view
            )
            return Response(
                {"detail": str(exc), "code": "transport_downgrade"},
                status=status.HTTP_403_FORBIDDEN,
            )
        except (ValidationError, IngestError) as exc:
            detail = exc.detail if isinstance(exc, ValidationError) else [str(exc)]
            log.warning(
                "ingest.validation_failed",
                self.log_message,
                device_id=_extract_device_id(request.data),
                endpoint_view=self.endpoint_view,
                errors=detail,
            )
            return Response(detail, status=status.HTTP_400_BAD_REQUEST)
        return Response(serializer.validated_data, status=status.HTTP_201_CREATED)


class PostRegistrationEventView(IngestView):
    """API View for a registration, registration update, or deregistration."""

    serializer_class = RegistrationEventSerializer
    endpoint_view = "registration"
    log_message = "Invalid registration event payload"

    def ingest(self, data):
        record_registration_event(
            data["ep"],
            data["event"],
            data["time"],
            lifetime=data.get("lifetime"),
            binding_mode=data.get("binding_mode"),
            transport_security=data.get("transport_security"),
        )


class PostSingleResourceView(IngestView):
    """API View for posting a single resource."""

    serializer_class = SingleResourceSerializer
    endpoint_view = "single_resource"
    log_message = "Invalid single resource payload"

    def ingest(self, data):
        ingest_single(data["ep"], data["obj_id"], data["val"], instance_id=data["instance_id"])


class PostCompositeResourceView(IngestView):
    """API View for posting a composite resource."""

    serializer_class = CompositeResourceSerializer
    endpoint_view = "composite_resource"
    log_message = "Invalid composite resource payload"

    def ingest(self, data):
        ingest_composite(data["ep"], data["val"])


class PostTimestampedResourceView(IngestView):
    serializer_class = TimestampedResourceSerializer
    endpoint_view = "timestamped_resource"
    log_message = "Invalid timestamped resource payload"

    def ingest(self, data):
        ingest_timestamped(
            data["ep"],
            data["val"],
            source=Source(data["source"]),
            transport_security=data["transport_security"],
        )


class EndpointListView(APIView):
    """API View for listing all endpoints."""

    serializer_class = EndpointSerializer

    @extend_schema(
        operation_id="endpoints_list",
        responses={200: EndpointSerializer(many=True)},
    )
    def get(self, request):
        endpoints = Endpoint.objects.all()
        serializer = EndpointSerializer(endpoints, many=True)
        return Response(serializer.data)


class EndpointDetailView(APIView):
    """API View for retrieving a single endpoint."""

    serializer_class = EndpointSerializer

    @extend_schema(
        operation_id="endpoints_retrieve",
        responses={200: EndpointSerializer},
    )
    def get(self, request, endpoint_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        serializer = EndpointSerializer(endpoint)
        return Response(serializer.data)


class EndpointResourceSerializer(serializers.Serializer):
    """Serializer for endpoint resource data."""

    resource_type = serializers.CharField()
    instance_id = serializers.IntegerField()
    resource_instance_id = serializers.IntegerField()
    value = serializers.CharField(allow_null=True)
    timestamp_created = serializers.DateTimeField()


class EndpointResourceListView(APIView):
    """API View for listing resources associated with an endpoint."""

    serializer_class = EndpointResourceSerializer

    @extend_schema(
        operation_id="endpoints_resources_list",
        responses={200: EndpointResourceSerializer(many=True)},
    )
    def get(self, request, endpoint_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        resources = (
            Resource.objects.filter(endpoint=endpoint)
            .select_related("resource_type")
            .order_by("timestamp_created")
        )
        return Response([_resource_data(r) for r in resources])


class EndpointFirmwareView(APIView):
    """API View for retrieving and posting firmware updates for an endpoint."""

    serializer_class = FirmwareUpdateSerializer

    @extend_schema(
        operation_id="endpoints_firmware_list",
        responses={200: FirmwareUpdateSerializer(many=True)},
    )
    def get(self, request, endpoint_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        firmware_updates = FirmwareUpdate.objects.filter(endpoint=endpoint)
        serializer = FirmwareUpdateSerializer(firmware_updates, many=True)
        return Response(serializer.data)

    @extend_schema(
        operation_id="endpoints_firmware_create",
        request=FirmwareSerializer,
        responses={201: FirmwareUpdateSerializer},
    )
    def post(self, request, endpoint_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        firmware_serializer = FirmwareSerializer(data=request.data)
        if firmware_serializer.is_valid():
            firmware = None
            with log_context(actor=_api_actor(request)):
                try:
                    with transaction.atomic():
                        firmware = firmware_serializer.save()
                        firmware_update = start_firmware_update(
                            endpoint, firmware, _request_actor(request, endpoint)
                        )
                except DjangoValidationError as e:
                    if firmware is not None and firmware.binary:
                        firmware.binary.delete(save=False)
                    return Response({"detail": e.messages}, status=status.HTTP_400_BAD_REQUEST)
                audit.firmware_uploaded(firmware)
            update_serializer = FirmwareUpdateSerializer(firmware_update)
            return Response(update_serializer.data, status=status.HTTP_201_CREATED)
        return Response(firmware_serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class EndpointOperationView(APIView):
    """API View for retrieving and posting operations to be performed on an endpoint."""

    serializer_class = EndpointOperationSerializer

    @extend_schema(
        operation_id="endpoints_operations_list",
        responses={200: EndpointOperationSerializer(many=True)},
    )
    def get(self, request, endpoint_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        operations = EndpointOperation.objects.filter(endpoint=endpoint).select_related(
            "endpoint", "resource_type"
        )
        serializer = EndpointOperationSerializer(operations, many=True)
        return Response(serializer.data)

    @extend_schema(
        operation_id="endpoints_operations_create",
        request=EndpointOperationSerializer,
        responses={201: EndpointOperationSerializer},
    )
    def post(self, request, endpoint_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        serializer = EndpointOperationSerializer(data=request.data)
        if serializer.is_valid():
            operation = serializer.save(
                endpoint=endpoint, **_request_actor(request, endpoint).operation_fields()
            )
            with log_context(actor=_api_actor(request)):
                audit.command_queued(operation)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
