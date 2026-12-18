#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import os
import re
import threading

import pytest
from django.conf import settings

from ui.browser_tests.settle import track_requests

os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")


@pytest.fixture(autouse=True)
def request_tracker(page):
    track_requests(page)


@pytest.fixture(scope="session")
def _drain_live_server(live_server):
    """Wait until live_server finishes every in-flight WSGI response, including close()."""
    httpd = live_server.thread.httpd
    condition = threading.Condition()
    active = 0
    app = httpd.get_app()

    def done():
        nonlocal active
        with condition:
            active -= 1
            if active == 0:
                condition.notify_all()

    class _ClosingBody:
        def __init__(self, body):
            self._body = body
            self._closed = False

        def __iter__(self):
            return iter(self._body)

        def close(self):
            if self._closed:
                return
            self._closed = True
            try:
                if hasattr(self._body, "close"):
                    self._body.close()
            finally:
                done()

    def tracked(environ, start_response):
        nonlocal active
        with condition:
            active += 1
        try:
            return _ClosingBody(app(environ, start_response))
        except BaseException:
            done()
            raise

    httpd.set_app(tracked)

    def drain(timeout: float = 10.0) -> None:
        with condition:
            condition.wait_for(lambda: active == 0, timeout=timeout)

    return drain


@pytest.fixture(autouse=True)
def stub_event_stream(transactional_db, page, _drain_live_server):
    """Stub /events/* and drain live_server before transactional_db flushes the database."""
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
    _drain_live_server()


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
