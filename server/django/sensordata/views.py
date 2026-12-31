#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import OperationalError, transaction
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
    RegistrationPayload,
    Source,
    TimestampedPayload,
    TransportDowngradeError,
    ingest_composite,
    ingest_single,
    ingest_timestamped,
    ingest_timestamped_batch,
    lock_endpoints,
    record_registration_batch,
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
    MAX_BATCH_ITEMS,
    BatchResultSerializer,
    CompositeResourceSerializer,
    RegistrationBatchSerializer,
    RegistrationEventSerializer,
    SingleResourceSerializer,
    TimestampedBatchSerializer,
    TimestampedResourceSerializer,
    validate_registration,
    validate_timestamped,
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
            return Response(self.downgrade_blocked(exc), status=status.HTTP_403_FORBIDDEN)
        except (ValidationError, IngestError) as exc:
            return Response(
                self.validation_failed(exc, request.data), status=status.HTTP_400_BAD_REQUEST
            )
        return Response(serializer.validated_data, status=status.HTTP_201_CREATED)

    def downgrade_blocked(self, exc: TransportDowngradeError) -> dict:
        audit.transport_downgrade_blocked(
            exc.ep, recorded=exc.recorded, endpoint_view=self.endpoint_view
        )
        return {"detail": str(exc), "code": "transport_downgrade"}

    def validation_failed(self, exc: ValidationError | IngestError, data):
        detail = exc.detail if isinstance(exc, ValidationError) else [str(exc)]
        log.warning(
            "ingest.validation_failed",
            self.log_message,
            device_id=_extract_device_id(data),
            endpoint_view=self.endpoint_view,
            errors=detail,
        )
        return detail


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
            expired=data.get("expired"),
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


class IngestBatchView(IngestView):
    """Base for a batch of items; a rejected item does not affect the others."""

    def parse(self, item):
        """Return the payload of an item, or raise ValidationError."""
        raise NotImplementedError

    def store(self, payloads: list) -> dict[int, Exception]:
        """Store the payloads and return the errors of the others by position."""
        raise NotImplementedError

    def post(self, request):
        items = request.data.get("items") if isinstance(request.data, dict) else None
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH_ITEMS:
            exc = ValidationError({"items": [f"Expected a list of 1 to {MAX_BATCH_ITEMS} items."]})
            return Response(self.validation_failed(exc, None), status=status.HTTP_400_BAD_REQUEST)

        rejected = []
        indexes: list[int] = []
        payloads = []
        for index, item in enumerate(items):
            try:
                payloads.append(self.parse(item))
            except ValidationError as exc:
                rejected.append(self._rejection(index, exc, item))
                continue
            indexes.append(index)
        for position, exc in (self.store(payloads) if payloads else {}).items():
            index = indexes[position]
            rejected.append(self._rejection(index, exc, items[index]))
        rejected.sort(key=lambda item: item["index"])
        return Response({"accepted": len(items) - len(rejected), "rejected": rejected})

    def log_batch_failed(self, payloads: list) -> None:
        log.error(
            "ingest.batch_failed",
            f"Storing a batch of {len(payloads)} failed, storing its items one by one",
            endpoint_view=self.endpoint_view,
            exc_info=True,
        )

    def _rejection(self, index: int, exc: Exception, item) -> dict:
        if isinstance(exc, TransportDowngradeError):
            return {
                "index": index,
                "status": status.HTTP_403_FORBIDDEN,
                **self.downgrade_blocked(exc),
            }
        if isinstance(exc, ValidationError | IngestError):
            return {
                "index": index,
                "status": status.HTTP_400_BAD_REQUEST,
                "detail": self.validation_failed(exc, item),
            }
        log.error(
            "ingest.item_failed",
            f"Storing an item of a batch failed: {type(exc).__name__}",
            device_id=_extract_device_id(item),
            endpoint_view=self.endpoint_view,
        )
        return {
            "index": index,
            "status": status.HTTP_500_INTERNAL_SERVER_ERROR,
            "detail": "Internal error.",
        }


class PostTimestampedBatchView(IngestBatchView):
    """API View for many timestamped payloads; a rejected item does not affect the others."""

    serializer_class = TimestampedBatchSerializer
    endpoint_view = "timestamped_batch"
    log_message = "Invalid timestamped resource payload"

    @extend_schema(
        operation_id="ingest_resource_timestamped_batch",
        responses={200: BatchResultSerializer},
    )
    def post(self, request):
        return super().post(request)

    def parse(self, item) -> TimestampedPayload:
        data = validate_timestamped(item)
        return TimestampedPayload(
            data["ep"],
            data["val"],
            Source(data.get("source", Source.DEVICE)),
            data["transport_security"],
        )

    def store(self, payloads: list[TimestampedPayload]) -> dict[int, Exception]:
        try:
            with transaction.atomic():
                return dict(ingest_timestamped_batch(payloads))
        except OperationalError:
            raise
        except Exception:
            self.log_batch_failed(payloads)
        errors: dict[int, Exception] = {}
        for position, payload in enumerate(payloads):
            try:
                with transaction.atomic():
                    if failed := ingest_timestamped_batch([payload]):
                        errors[position] = failed[0]
            except OperationalError as exc:
                errors.update(dict.fromkeys(range(position, len(payloads)), exc))
                break
            except Exception as exc:
                errors[position] = exc
        return errors


class PostRegistrationBatchView(IngestBatchView):
    """API View for many registration events, applied in order; see PostTimestampedBatchView."""

    serializer_class = RegistrationBatchSerializer
    endpoint_view = "registration_batch"
    log_message = "Invalid registration event payload"

    @extend_schema(
        operation_id="ingest_registration_batch",
        responses={200: BatchResultSerializer},
    )
    def post(self, request):
        return super().post(request)

    def parse(self, item) -> RegistrationPayload:
        return RegistrationPayload(**validate_registration(item))

    def store(self, payloads: list[RegistrationPayload]) -> dict[int, Exception]:
        errors: dict[int, Exception] = {}
        failed_endpoints: dict[str, Exception] = {}
        with transaction.atomic():
            try:
                with transaction.atomic():
                    return dict(record_registration_batch(payloads))
            except OperationalError:
                raise
            except Exception:
                self.log_batch_failed(payloads)
            lock_endpoints(payload.ep for payload in payloads)
            # By name, so that concurrent batches create new endpoints in the same order
            for position, payload in sorted(enumerate(payloads), key=lambda p: (p[1].ep, p[0])):
                # A later event would make the retry of the failed one stale
                if payload.ep in failed_endpoints:
                    errors[position] = failed_endpoints[payload.ep]
                    continue
                try:
                    with transaction.atomic():
                        if failed := record_registration_batch([payload]):
                            errors[position] = failed[0]
                except OperationalError:
                    raise
                except Exception as exc:
                    errors[position] = failed_endpoints[payload.ep] = exc
        return errors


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
