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
from core.permissions import HasGatewayToken

from .fota import start_firmware_update
from .models import Endpoint, EndpointOperation, FirmwareUpdate, Resource
from .serializers.composite_resource_serializer import CompositeResourceSerializer
from .serializers.generic_serializer import (
    EndpointOperationSerializer,
    EndpointSerializer,
    FirmwareSerializer,
    FirmwareUpdateSerializer,
)
from .serializers.registration_serializer import RegistrationEventSerializer
from .serializers.single_resource_serializer import SingleResourceSerializer
from .serializers.timestamped_resource_serializer import TimestampedResourceSerializer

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


class IngestView(APIView):
    authentication_classes = []
    permission_classes = [HasGatewayToken]


class PostRegistrationEventView(IngestView):
    """API View for a registration, registration update, or deregistration."""

    serializer_class = RegistrationEventSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        if not serializer.is_valid():
            log.warning(
                "ingest.validation_failed",
                "Invalid registration event payload",
                device_id=_extract_device_id(request.data),
                endpoint_view="registration",
                errors=serializer.errors,
            )
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            serializer.save()
        return Response(serializer.validated_data, status=status.HTTP_201_CREATED)


class PostSingleResourceView(IngestView):
    """API View for posting a single resource."""

    serializer_class = SingleResourceSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        try:
            if serializer.is_valid(raise_exception=True):
                with transaction.atomic():
                    serializer.save()
                return Response(serializer.validated_data, status=status.HTTP_201_CREATED)
        except ValidationError as exc:
            log.warning(
                "ingest.validation_failed",
                "Invalid single resource payload",
                device_id=_extract_device_id(request.data),
                endpoint_view="single_resource",
                errors=exc.detail,
            )
            return Response(exc.detail, status=status.HTTP_400_BAD_REQUEST)


class PostCompositeResourceView(IngestView):
    """API View for posting a composite resource."""

    serializer_class = CompositeResourceSerializer

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        try:
            if serializer.is_valid(raise_exception=True):
                with transaction.atomic():
                    serializer.save()
                return Response(serializer.validated_data, status=status.HTTP_201_CREATED)
        except ValidationError as exc:
            log.warning(
                "ingest.validation_failed",
                "Invalid composite resource payload",
                device_id=_extract_device_id(request.data),
                endpoint_view="composite_resource",
                errors=exc.detail,
            )
            return Response(exc.detail, status=status.HTTP_400_BAD_REQUEST)


class PostTimestampedResourceView(IngestView):
    serializer_class = TimestampedResourceSerializer

    def post(self, request):
        serializer = TimestampedResourceSerializer(data=request.data, many=False)
        try:
            if serializer.is_valid(raise_exception=True):
                with transaction.atomic():
                    serializer.save()
                return Response(serializer.validated_data, status=status.HTTP_201_CREATED)
        except ValidationError as exc:
            log.warning(
                "ingest.validation_failed",
                "Invalid timestamped resource payload",
                device_id=_extract_device_id(request.data),
                endpoint_view="timestamped_resource",
                errors=exc.detail,
            )
            return Response(exc.detail, status=status.HTTP_400_BAD_REQUEST)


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

    resource_id = serializers.IntegerField()
    resource_type = serializers.CharField()
    value = serializers.CharField()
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
        resources = Resource.objects.filter(endpoint=endpoint)
        data = [
            {
                "resource_id": r.id,
                "resource_type": str(r.resource_type),
                "value": r.get_value(),
                "timestamp_created": r.timestamp_created,
            }
            for r in resources
        ]
        return Response(data)


class EndpointResourceDetailView(APIView):
    """API View for retrieving a single resource associated with an endpoint."""

    serializer_class = EndpointResourceSerializer

    @extend_schema(
        operation_id="endpoints_resources_retrieve",
        responses={200: EndpointResourceSerializer},
    )
    def get(self, request, endpoint_id, resource_id):
        endpoint = get_object_or_404(Endpoint, endpoint=endpoint_id)
        resource = get_object_or_404(Resource, endpoint=endpoint, id=resource_id)
        data = {
            "resource_id": resource.id,
            "resource_type": str(resource.resource_type),
            "value": resource.get_value(),
            "timestamp_created": resource.timestamp_created,
        }
        return Response(data)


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
                        firmware_update = start_firmware_update(endpoint, firmware)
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
        operations = EndpointOperation.objects.filter(resource__endpoint=endpoint)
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
            resource = serializer.validated_data["resource"]
            if resource.endpoint_id != endpoint.endpoint:
                return Response(
                    {"resource": "Resource does not belong to this endpoint."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            operation = serializer.save()
            with log_context(actor=_api_actor(request)):
                audit.command_queued(operation)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
