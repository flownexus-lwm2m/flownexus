#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Displayed resource values of LatestResource, Resource, and EndpointOperation rows."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from sensordata.models import ResourceType


@dataclass(frozen=True)
class Value:
    """A displayed resource value: text, a time, or missing (both None)."""

    text: str | None = None
    time: datetime | None = None
    code: bool = False


def display_value(row, unit: str | None = None) -> Value:
    """unit defaults to the units of the resource type (from the OMA object model)."""
    value = row.get_value()
    if unit is None:
        unit = row.resource_type.units
    data_type = row.resource_type.data_type
    if value is None:
        return Value()
    if data_type == ResourceType.TIME:
        try:
            return Value(time=datetime.fromtimestamp(int(value), UTC))
        except OverflowError, OSError, ValueError:
            return Value(text=str(value))
    if data_type == ResourceType.OPAQUE:
        return Value(text=bytes(value).hex(), code=True)
    if data_type == ResourceType.BOOLEAN:
        return Value(text="true" if value else "false", code=True)
    return Value(text=f"{value} {unit}" if unit else str(value))


def input_value(row) -> str:
    """The stored value as the text of a write form: hex for OPAQUE, true/false for BOOLEAN."""
    value = row.get_value()
    if value is None:
        return ""
    if row.resource_type.data_type == ResourceType.OPAQUE:
        return bytes(value).hex()
    if row.resource_type.data_type == ResourceType.BOOLEAN:
        return "true" if value else "false"
    return str(value)
