# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Golden files for the Leshan to Django contract.

A golden file lists the steps of one device scenario and the HTTP requests
Leshan sent to Django for each step. ``contract/leshan/README.rst``
describes the format and the placeholders.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ENDPOINT = "<endpoint>"
TIME = "<time>"
TIMESTAMP = "<timestamp>"
BATCH_SUFFIX = "/batch"

_ISO_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?Z$")


def normalize(value: object, endpoint: str) -> object:
    """Replace the volatile parts of a recorded request body with placeholders."""

    if isinstance(value, dict):
        if value.get("type") == "TIME" and "value" in value:
            value = {**value, "value": TIME}
        return {
            (TIMESTAMP if _ISO_TIMESTAMP.match(key) else key): normalize(item, endpoint)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [normalize(item, endpoint) for item in value]
    if isinstance(value, str):
        return TIMESTAMP if _ISO_TIMESTAMP.match(value) else value.replace(endpoint, ENDPOINT)
    return value


@dataclass
class Recorded:
    method: str
    path: str
    body: object
    status: int

    def normalized(self, endpoint: str) -> dict:
        return {"method": self.method, "path": self.path, "body": normalize(self.body, endpoint)}


@dataclass
class RecordingSink:
    """HTTP server that stands in for Django and records each request.

    A batch is recorded as the matching single requests, but keeps its path if it
    contains a Firmware Update report. An empty batch is refused.

    ``status`` is the response code for every request, so a test can also
    simulate a failing Django.
    """

    host: str = "0.0.0.0"
    port: int = 0
    status: int = 201
    requests: list[Recorded] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._changed = threading.Condition()
        sink = self

        class Handler(BaseHTTPRequestHandler):
            def _record(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length).decode() if length else ""
                body = json.loads(raw) if raw else None
                status = sink.status
                path, items, answer = self.path, [body], b""
                if path.endswith(BATCH_SUFFIX):
                    if batch := body.get("items"):
                        items = batch
                        # Reports must be sent alone, so keep a path no golden file has
                        if not any('"/5/' in json.dumps(item) for item in items):
                            path = path.removesuffix(BATCH_SUFFIX)
                        if status < 300:
                            status = 200
                            answer = json.dumps({"accepted": len(items), "rejected": []}).encode()
                    else:
                        status = 400
                with sink._changed:
                    sink.requests.extend(Recorded(self.command, path, i, status) for i in items)
                    sink._changed.notify_all()
                self.send_response(status)
                if answer:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            do_POST = do_PUT = _record

            def log_message(self, format, *args):
                return

        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def for_endpoint(self, endpoint: str) -> list[Recorded]:
        with self._changed:
            return [r for r in self.requests if _endpoint_of(r.body) == endpoint]

    def wait_settled(
        self,
        endpoint: str,
        *,
        known: int,
        timeout: float,
        quiet: float = 1.5,
        require: bool = True,
    ) -> list[Recorded]:
        """Wait for a request after the first ``known`` ones, then for ``quiet`` seconds
        without another request. Return all requests of ``endpoint``. With
        ``require=False``, only wait for the quiet period."""

        with self._changed:
            if require and not self._changed.wait_for(
                lambda: len(self.for_endpoint(endpoint)) > known, timeout=timeout
            ):
                raise TimeoutError(f"no Leshan request for {endpoint} within {timeout}s")
            while self._changed.wait(quiet):
                pass
            return self.for_endpoint(endpoint)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _endpoint_of(body: object) -> str | None:
    return body.get("ep") if isinstance(body, dict) else None


def load(path: Path) -> dict:
    return json.loads(path.read_text())


def dump(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, indent=2) + "\n")
