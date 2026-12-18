#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import os
import re

import pytest
from django.conf import settings

from ui.browser_tests.settle import track_requests

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")


@pytest.fixture(autouse=True)
def request_tracker(page):
    track_requests(page)


@pytest.fixture(autouse=True)
def stub_event_stream(page):
    """Stub /events/* so WSGI live_server does not hang on open SSE streams."""
    page.route(
        re.compile(r".*/events/(?:\?.*)?$"),
        lambda route: route.fulfill(
            status=200,
            content_type="text/event-stream",
            body="retry: 600000\n\n",
        ),
    )
    yield
    page.goto("about:blank")
    page.unroute_all(behavior="ignoreErrors")


@pytest.fixture
def console_errors(page):
    errors = []

    def on_console(msg):
        # HTMX logs "[object Event]" when a stubbed EventSource closes.
        if msg.type == "error" and msg.text != "[object Event]":
            errors.append(msg.text)

    page.on("console", on_console)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    return errors


@pytest.fixture
def login(page, live_server, client):
    def _login(user):
        client.force_login(user)
        session_cookie = {
            "name": settings.SESSION_COOKIE_NAME,
            "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
            "url": live_server.url,
        }
        page.context.add_cookies([session_cookie])

    return _login
