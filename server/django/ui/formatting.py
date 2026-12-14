#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import math


def percent(part: int, total: int) -> str:
    """Return a share of a total, rounded half up; a non-zero share below 0.5 % is "<1 %"."""
    if not total:
        return "0 %"
    value = math.floor(100 * part / total + 0.5)
    return f"{'<1' if part and not value else value} %"
