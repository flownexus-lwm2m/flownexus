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

application = get_asgi_application()
