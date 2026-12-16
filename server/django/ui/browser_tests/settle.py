#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#
"""Wait for a page to settle without networkidle's fixed 500 ms quiet window."""

import time
from weakref import WeakKeyDictionary

_inflight = WeakKeyDictionary()


def track_requests(page):
    _inflight[page] = 0

    def started(_request):
        _inflight[page] += 1

    def ended(_request):
        _inflight[page] = max(0, _inflight[page] - 1)

    page.on("request", started)
    page.on("requestfinished", ended)
    page.on("requestfailed", ended)


# Above ui.js LIVE_REFRESH_MS (250 ms), the delay of the refresh after the stream
# opens, with headroom for timer jitter on loaded CI runners
QUIET_MS = 400


def wait_for_settled(page, quiet_ms=QUIET_MS, timeout_ms=10_000):
    """Wait for the load event and no request in flight for quiet_ms."""
    page.wait_for_load_state("load")
    deadline = time.monotonic() + timeout_ms / 1000
    quiet_since = None
    while time.monotonic() < deadline:
        if _inflight.get(page, 0) > 0:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= quiet_ms / 1000:
            return
        page.wait_for_timeout(20)
    raise TimeoutError(f"requests still in flight after {timeout_ms} ms")
