"""
ASGI config for server project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.0/howto/deployment/asgi/
"""

import logging
import os
import time
import warnings

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "core.settings")

warnings.filterwarnings(
    "ignore",
    message=r"^StreamingHttpResponse must consume synchronous iterators",
    category=Warning,
)

DEFAULT_LIMIT_CONCURRENCY = 128
_EXEMPT_PATHS = frozenset({"/healthz", "/events/"})
_REJECT_LOG_INTERVAL_SECONDS = 5.0
log = logging.getLogger("core.asgi")


def _resolve_concurrency_limit() -> int:
    raw = (os.getenv("DJANGO_LIMIT_CONCURRENCY") or "").strip()
    if not raw:
        return DEFAULT_LIMIT_CONCURRENCY
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_LIMIT_CONCURRENCY


class ConcurrencyLimitMiddleware:
    """Cap active non-stream HTTP requests per ASGI worker.

    Bounding concurrent sync requests prevents Django's per-request
    ThreadSensitiveContext executor from exhausting container thread limits
    while keeping /healthz probes and /events/ SSE streams exempt.
    """

    def __init__(self, app, limit: int):
        self.app = app
        self.limit = limit
        self._active = 0
        self._rejected_since_log = 0
        self._last_reject_log = 0.0

    async def __call__(self, scope, receive, send):
        if self.limit <= 0 or scope.get("type") != "http" or scope.get("path") in _EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        if self._active >= self.limit:
            self._rejected_since_log += 1
            now = time.monotonic()
            if (
                self._last_reject_log == 0.0
                or now - self._last_reject_log >= _REJECT_LOG_INTERVAL_SECONDS
            ):
                log.warning(
                    "ASGI concurrency limit (%d) reached; returned 503 for %d request(s) "
                    "(latest path=%s)",
                    self.limit,
                    self._rejected_since_log,
                    scope.get("path", ""),
                )
                self._rejected_since_log = 0
                self._last_reject_log = now
            await send(
                {
                    "type": "http.response.start",
                    "status": 503,
                    "headers": [
                        (b"content-type", b"text/plain"),
                        (b"retry-after", b"1"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": b"Server busy"})
            return

        self._active += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self._active -= 1


application = ConcurrencyLimitMiddleware(get_asgi_application(), _resolve_concurrency_limit())
