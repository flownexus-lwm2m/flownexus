#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#


class ServiceError(Exception):
    """Base class of the errors callers map to HTTP or form errors."""


class NotFound(ServiceError):
    pass


class PermissionDenied(ServiceError):
    pass


class InvalidRequest(ServiceError):
    def __init__(self, errors: dict[str, str]) -> None:
        super().__init__("; ".join(f"{key}: {msg}" for key, msg in errors.items()))
        self.errors = errors


class ImageInUse(InvalidRequest):
    """A firmware image cannot be deleted while active updates use it."""

    def __init__(self, active: int) -> None:
        super().__init__({"firmware": f"{active} active update(s) use this image."})
        self.active = active
