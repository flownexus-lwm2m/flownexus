#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

from rest_framework.pagination import BasePagination
from rest_framework.response import Response
from rest_framework.utils.urls import replace_query_param

from sensordata.pagination import DEFAULT_LIMIT, MAX_LIMIT, Listing, parse_limit


class CursorPagination(BasePagination):
    """DRF adapter of the service layer cursor pagination (`cursor` and `limit`)."""

    def paginate_listing(self, listing: Listing, request) -> list:
        self.request = request
        limit = parse_limit(request.query_params.get("limit"))
        self.page = listing.page(cursor=request.query_params.get("cursor"), limit=limit)
        return self.page.items

    def _link(self, cursor: str | None) -> str | None:
        if cursor is None:
            return None
        return replace_query_param(self.request.build_absolute_uri(), "cursor", cursor)

    def get_paginated_response(self, data):
        return Response(
            {
                "next": self._link(self.page.next_cursor),
                "previous": self._link(self.page.previous_cursor),
                "results": data,
            }
        )

    def get_paginated_response_schema(self, schema):
        link = {"type": "string", "nullable": True, "format": "uri"}
        return {
            "type": "object",
            "required": ["results"],
            "properties": {"next": link, "previous": link, "results": schema},
        }

    def get_schema_operation_parameters(self, view):
        return [
            {
                "name": "cursor",
                "required": False,
                "in": "query",
                "description": "Opaque position from the next or previous link.",
                "schema": {"type": "string"},
            },
            {
                "name": "limit",
                "required": False,
                "in": "query",
                "description": f"Page size, default {DEFAULT_LIMIT}, at most {MAX_LIMIT}.",
                "schema": {"type": "integer"},
            },
        ]
