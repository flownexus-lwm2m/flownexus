"""
ASGI config for server project.

It exposes the ASGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.0/howto/deployment/asgi/
"""

import os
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

    async def __call__(self, scope, receive, send):
        if self.limit <= 0 or scope.get("type") != "http" or scope.get("path") in _EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return

        if self._active >= self.limit:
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
