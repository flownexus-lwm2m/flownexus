#
# Copyright (c) 2024 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""
Test-specific Django settings.

These settings are optimized for test execution speed while maintaining
correctness. They should NOT be used in production.
"""

from tempfile import TemporaryDirectory

from .settings import *  # noqa: F403

LESHAN_TOKEN = "test-leshan-token"

# Keep uploaded firmware out of the source tree
_media_dir = TemporaryDirectory(prefix="flownexus_test_media_")
MEDIA_ROOT = _media_dir.name

# Disable backend pooling in unit tests so pytest-xdist workers do not keep
# idle pool threads attached to test databases during teardown.
DATABASES = {
    "default": {
        **DATABASES["default"],  # noqa: F405
        "OPTIONS": {
            k: v
            for k, v in DATABASES["default"]["OPTIONS"].items()  # noqa: F405
            if k != "pool"
        },
    }
}

# Use fast password hashing to speed up user creation in tests
# MD5 is not secure but is 1000x faster than PBKDF2 - acceptable for tests
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]

# A customer app to test discovery, mounting, and the shell switcher
INSTALLED_APPS = [*INSTALLED_APPS, "ui.tests.sample_app"]  # noqa: F405

# Keep live update events in-process; tests run without Valkey
EVENTS_URL = ""

# Always execute Celery tasks synchronously in tests
CELERY_TASK_ALWAYS_EAGER = True
CELERY_TASK_EAGER_PROPAGATES = True

# Remove WhiteNoise middleware - not needed for tests (no static file serving)
# This eliminates warnings about missing static_collect directory
MIDDLEWARE = [
    m
    for m in MIDDLEWARE  # noqa: F405
    if m != "whitenoise.middleware.WhiteNoiseMiddleware"
]

# Tests run without collectstatic, so there is no manifest of hashed names
STORAGES = {
    **STORAGES,  # noqa: F405
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
