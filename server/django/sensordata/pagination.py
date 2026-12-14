#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

"""Keyset cursor pagination. Sort keys must be non-null and the last one unique."""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.core.exceptions import ValidationError
from django.db import DataError, transaction
from django.db.models import Q, QuerySet

from .errors import InvalidRequest

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000


@dataclass(frozen=True)
class SortKey:
    field: str
    descending: bool = False


@dataclass(frozen=True)
class Ordering:
    name: str
    keys: tuple[SortKey, ...]

    def order_by(self, *, reverse: bool = False) -> list[str]:
        return [("-" if key.descending != reverse else "") + key.field for key in self.keys]

    def values(self, item: Any) -> list[Any]:
        return [getattr(item, key.field) for key in self.keys]

    def after(self, values: list[Any], *, reverse: bool = False) -> Q:
        condition, equal = Q(pk__in=[]), Q()
        for key, value in zip(self.keys, values, strict=True):
            lookup = "lt" if key.descending != reverse else "gt"
            condition |= equal & Q(**{f"{key.field}__{lookup}": value})
            equal &= Q(**{key.field: value})
        return condition


@dataclass(frozen=True)
class Page:
    items: list[Any]
    next_cursor: str | None
    previous_cursor: str | None


def parse_limit(raw: Any, default: int = DEFAULT_LIMIT) -> int:
    """Return the page size; invalid values fall back to the default."""
    try:
        limit = int(raw)
    except TypeError, ValueError:
        return default
    return min(limit, MAX_LIMIT) if limit > 0 else default


def _json_value(value: Any) -> Any:
    # Full microseconds; DjangoJSONEncoder would cut datetimes to milliseconds.
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Cannot encode {type(value).__name__} in a cursor")


def _encode(ordering: Ordering, values: list[Any], reverse: bool) -> str:
    payload = json.dumps({"s": ordering.name, "v": values, "r": reverse}, default=_json_value)
    return base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")


def _decode(ordering: Ordering, cursor: str) -> tuple[list[Any], bool]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        payload = json.loads(raw)
        values, reverse = payload["v"], bool(payload["r"])
        valid = (
            isinstance(values, list)
            and payload["s"] == ordering.name
            and len(values) == len(ordering.keys)
        )
    except (binascii.Error, ValueError, TypeError, KeyError, UnicodeDecodeError) as exc:
        raise InvalidRequest({"cursor": "Invalid cursor."}) from exc
    if not valid:
        raise InvalidRequest({"cursor": "Invalid cursor for this sort order."})
    return values, reverse


@dataclass(frozen=True)
class Listing:
    queryset: QuerySet
    ordering: Ordering

    def page(self, *, cursor: str | None = None, limit: int = DEFAULT_LIMIT) -> Page:
        values, reverse = _decode(self.ordering, cursor) if cursor else (None, False)
        rows = self.queryset.order_by(*self.ordering.order_by(reverse=reverse))
        if values is None:
            rows = list(rows[: limit + 1])
        else:
            try:
                with transaction.atomic():
                    rows = rows.filter(self.ordering.after(values, reverse=reverse))
                    rows = list(rows[: limit + 1])
            except (ValidationError, ValueError, TypeError, DataError) as exc:
                raise InvalidRequest({"cursor": "Invalid cursor."}) from exc
        more = len(rows) > limit
        items = rows[:limit]
        if reverse:
            items.reverse()
        if not items:
            return Page([], None, None)
        first, last = self.ordering.values(items[0]), self.ordering.values(items[-1])
        has_next = more if not reverse else True
        has_previous = more if reverse else values is not None
        return Page(
            items,
            _encode(self.ordering, last, False) if has_next else None,
            _encode(self.ordering, first, True) if has_previous else None,
        )
