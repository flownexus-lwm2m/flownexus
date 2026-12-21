#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Chart specs drawn by ui/chart.js (uPlot): the server sends data, the browser draws.

Render one with ``{% chart spec %}``. Times are Unix seconds; None breaks a line.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from statistics import median
from typing import Any

LINE, STEP, STACK = "line", "step", "stack"
# Zoom modes: drag zooms the loaded data, or fills the period of a filter form ("#form-id").
ZOOM_LOCAL = "local"


def epoch(value: datetime) -> float:
    return round(value.timestamp(), 3)


@dataclass(frozen=True)
class Series:
    label: str
    values: list[float | None]
    color: str = "--fnx-chart-seq-1"
    hatch: bool = False


@dataclass(frozen=True)
class Chart:
    kind: str
    x: list[float]
    series: list[Series]
    label: str
    unit: str = ""
    decimals: int = 3
    low: list[float | None] | None = None
    high: list[float | None] | None = None
    x_range: tuple[float, float] | None = None
    y_range: tuple[float, float] | None = None
    y_labels: dict[int, str] = field(default_factory=dict)
    zoom: str = ""
    key: str = ""

    def __post_init__(self):
        if self.kind in (LINE, STEP) and len(self.series) != 1:
            raise ValueError("line and step charts draw exactly one series")

    def spec(self) -> dict[str, Any]:
        x = list(self.x)
        columns = [list(s.values) for s in self.series]
        bands = [list(b) for b in (self.low, self.high) if b is not None]
        if self.x_range and x:
            start, end = self.x_range
            if start < x[0]:
                x.insert(0, start)
                for column in (*columns, *bands):
                    column.insert(0, None)
            if end > x[-1]:
                x.append(end)
                for column in (*columns, *bands):
                    column.append(None)
        return {
            "kind": self.kind,
            "x": x,
            "series": [
                {
                    "label": s.label,
                    "color": s.color,
                    "hatch": s.hatch,
                    "values": c,
                }
                for s, c in zip(self.series, columns, strict=True)
            ],
            "band": bands if len(bands) == 2 else None,
            "unit": self.unit,
            "decimals": self.decimals,
            "yRange": list(self.y_range) if self.y_range else None,
            "yLabels": {str(k): v for k, v in self.y_labels.items()},
            "zoom": self.zoom,
            "key": self.key,
        }


GAP_FACTOR = 3
GAP_WINDOW = 3


def _step_limit(steps: list[float], index: int) -> float:
    left = steps[max(0, index - GAP_WINDOW) : index]
    right = steps[index + 1 : index + 1 + GAP_WINDOW]
    local = [median(side) for side in (left, right) if side]
    return GAP_FACTOR * max(local) if local else 0.0


def with_gaps(
    times: Sequence[float], columns: Sequence[Sequence[float | None]], gap: float | None = None
) -> tuple[list[float], list[list[float | None]]]:
    """Insert a None row where samples are further apart than gap (default 3x local cadence)."""
    x = list(times)
    out = [list(column) for column in columns]
    if len(x) < 2 or (len(x) < 3 and gap is None):
        return x, out
    steps = [b - a for a, b in zip(x, x[1:], strict=False)]
    new_x = [x[0]]
    new_out = [[column[0]] for column in out]
    for index, step in enumerate(steps):
        limit = gap if gap is not None else _step_limit(steps, index)
        if limit > 0 and step > limit:
            new_x.append((x[index] + x[index + 1]) / 2)
            for column in new_out:
                column.append(None)
        new_x.append(x[index + 1])
        for column, src in zip(new_out, out, strict=True):
            column.append(src[index + 1])
    return new_x, new_out
