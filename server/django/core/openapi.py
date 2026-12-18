#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#


def exclude_public_api(endpoints):
    """Keep /api/ out of the internal schema; api.schema builds its own."""
    return [
        endpoint
        for endpoint in endpoints
        if endpoint[0] != "/api" and not endpoint[0].startswith("/api/")
    ]
