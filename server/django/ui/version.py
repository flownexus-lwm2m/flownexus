#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import os
import subprocess
from functools import cache
from pathlib import Path


@cache
def app_version() -> str:
    """Return the flownexus version: APP_VERSION from the image build, else `git describe`."""
    version = os.environ.get("APP_VERSION", "")
    if version and version != "unknown":
        return version
    try:
        result = subprocess.run(
            ["git", "describe", "--tags", "--always", "--dirty"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
    except OSError, subprocess.SubprocessError:
        return "dev"
    return result.stdout.strip() or "dev"
