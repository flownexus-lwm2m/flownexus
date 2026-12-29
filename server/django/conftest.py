#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import pytest


@pytest.fixture(autouse=True)
def clear_resource_type_cache():
    """Tests roll back their ResourceType rows, but the cache is per process."""
    from sensordata import ingest

    ingest.clear_resource_type_cache()
