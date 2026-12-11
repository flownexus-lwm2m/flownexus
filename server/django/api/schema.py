#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from drf_spectacular.extensions import OpenApiAuthenticationExtension
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.settings import patched_settings
from drf_spectacular.utils import extend_schema
from drf_spectacular.views import SpectacularAPIView

PUBLIC_SCHEMA_SETTINGS = {
    "TITLE": "flownexus Device API",
    "DESCRIPTION": (
        "Public API to read endpoint data and send LwM2M operations. Authenticate "
        "with a site API token: Authorization: Bearer fnx_... Endpoints are "
        "addressed by name, resources by LwM2M path."
    ),
    "VERSION": "1",
    "PREPROCESSING_HOOKS": [],
}


class ApiTokenScheme(OpenApiAuthenticationExtension):
    target_class = "api.authentication.ApiTokenAuthentication"
    name = "apiToken"

    def get_security_definition(self, auto_schema):
        return {"type": "http", "scheme": "bearer", "bearerFormat": "fnx_..."}


def public_schema() -> dict:
    with patched_settings(PUBLIC_SCHEMA_SETTINGS):
        return SchemaGenerator(urlconf="api.urls").get_schema(request=None, public=True)


class PublicSchemaView(SpectacularAPIView):
    authentication_classes = []
    permission_classes = []
    urlconf = "api.urls"
    custom_settings = PUBLIC_SCHEMA_SETTINGS

    @extend_schema(exclude=True)
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)
