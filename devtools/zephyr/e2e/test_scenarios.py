# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Initial local E2E workflows for the Zephyr application.

Run with ``FLOWNEXUS_RUN_E2E=1`` after building the Leshan image and a
native_sim binary. The device is driven through the Zephyr ``lwm2m`` shell
and the ``flownexus`` application shell.
"""

from __future__ import annotations

import os
import re
import shutil
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import requests

from .harness import (
    DjangoApi,
    ProcessSupervisor,
    RunConfig,
    ShellContract,
    ZephyrDevice,
    matching_resource,
    named_operation,
    poll_until,
    start_zephyr,
    write_run_metadata,
)
from .stack import LocalStack

pytestmark = pytest.mark.e2e


def _binary(root: Path) -> Path:
    candidate = os.getenv("FLOWNEXUS_ZEPHYR_BINARY")
    if candidate:
        return Path(candidate).expanduser().resolve()
    return root / "devtools/zephyr/client/build/zephyr/zephyr.exe"


class FirmwareFaultProxy:
    """In-process HTTP proxy in front of Django /binaries/ for fault injection."""

    def __init__(self, upstream_url: str) -> None:
        self.upstream_url = upstream_url.rstrip("/")
        self.mode = "pass"
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if proxy.mode == "http_500":
                    self.send_response(500)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if proxy.mode == "drop_mid_stream":
                    self.wfile.write(
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Length: 1024\r\n"
                        b"Connection: close\r\n\r\n"
                        b"PARTIAL"
                    )
                    self.wfile.flush()
                    self.close_connection = True
                    return
                upstream = requests.get(f"{proxy.upstream_url}{self.path}", timeout=10)
                self.send_response(upstream.status_code)
                self.send_header("Content-Length", str(len(upstream.content)))
                self.end_headers()
                self.wfile.write(upstream.content)

            def log_message(self, format, *args) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@dataclass(frozen=True)
class E2EContext:
    """Running native_sim Zephyr device paired with Django/Leshan test helpers."""

    config: RunConfig
    stack: LocalStack
    supervisor: ProcessSupervisor
    device: ZephyrDevice
    api: DjangoApi
    proxy: FirmwareFaultProxy

    def version(self, prefix: str) -> str:
        return f"{prefix}-{self.config.endpoint.rsplit('-', 1)[-1]}"

    def wait_registered(self, expected: bool = True) -> dict:
        return poll_until(
            self.api.endpoint_data,
            lambda value: value.get("registered") is expected,
            timeout=self.config.timeout,
            description=f"registered={expected} for {self.config.endpoint}",
        )

    def wait_operation(self, operation_id: int, statuses: set[str], description: str) -> dict:
        rows = poll_until(
            self.api.operations,
            lambda rows: (
                (row := named_operation(rows, operation_id)) is not None
                and row.get("status") in statuses
            ),
            timeout=self.config.timeout,
            description=description,
        )
        row = named_operation(rows, operation_id)
        assert row is not None
        return row

    def wait_firmware_update(self, update_id: int, description: str, **expected: object) -> dict:
        def update_row(rows: list[dict]) -> dict | None:
            return next((row for row in rows if row["id"] == update_id), None)

        rows = poll_until(
            self.api.firmware_updates,
            lambda rows: (
                (row := update_row(rows)) is not None
                and all(row[key] == value for key, value in expected.items())
            ),
            timeout=self.config.timeout,
            interval=self.config.poll_interval,
            description=description,
        )
        row = update_row(rows)
        assert row is not None
        return row

    def seed_and_send(
        self, object_id: int, resource_id: int, data_type: str, resource_name: str, value: str
    ) -> dict:
        """Seed a resource in Django, queue a send operation, and trigger registration update."""
        self.api.seed_resource(object_id, resource_id, data_type, value)
        resources = poll_until(
            self.api.resources,
            lambda rows: matching_resource(rows, resource_name, value),
            timeout=self.config.timeout,
            description=f"seeded {resource_name} resource",
        )
        resource = next(
            row
            for row in reversed(resources)
            if row["resource_type"].endswith(f" - {resource_name}") and row["value"] == value
        )
        operation = self.api.create_operation(resource["resource_id"], "send")
        self.device.shell.command(ShellContract.update())
        return operation

    def restart_client(self) -> None:
        """Start the client again; ``start`` fails until the engine is idle after a stop."""
        server = f"coap://127.0.0.1:{self.config.leshan_coap_port}"
        poll_until(
            lambda: self.device.shell.command(
                ShellContract.start(self.config.endpoint, server), check=False
            ),
            lambda lines: not any("failed" in line for line in lines),
            timeout=self.config.timeout,
            interval=self.config.poll_interval,
            description="client restart",
        )

    @contextmanager
    def fota_auto(self, *, proxy_mode: str = "pass", pause: bool = False) -> Iterator[None]:
        """Enable auto FOTA mode (with optional fault proxy / pause) and restore on exit."""
        self.proxy.mode = proxy_mode
        self.device.shell.command(ShellContract.fota_mode("auto"))
        if pause:
            self.device.shell.command(ShellContract.pause())
        try:
            yield
        finally:
            if pause:
                self.device.shell.command(ShellContract.resume(), check=False)
            self.proxy.mode = "pass"
            self.device.shell.command(ShellContract.fota_mode("manual"))


@pytest.fixture(scope="session")
def e2e_context(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest):
    if os.getenv("FLOWNEXUS_RUN_E2E") != "1":
        pytest.skip("set FLOWNEXUS_RUN_E2E=1 to run local service E2E scenarios")
    root = Path(__file__).resolve().parents[3]
    artifact_root = Path(os.getenv("FLOWNEXUS_E2E_ARTIFACT_ROOT", tmp_path_factory.mktemp("e2e")))
    config = RunConfig.create(root, artifact_root)
    write_run_metadata(config)
    supervisor = ProcessSupervisor(config.artifact_dir)
    proxy = FirmwareFaultProxy(f"http://127.0.0.1:{config.django_port}")
    stack = LocalStack(config, firmware_base_url=proxy.base_url)
    device = None
    try:
        stack.start()
        binary = _binary(root)
        device = start_zephyr(
            supervisor,
            config,
            binary=binary,
            arguments=os.getenv("FLOWNEXUS_ZEPHYR_ARGS", "").split(),
        )
        server = f"coap://127.0.0.1:{config.leshan_coap_port}"
        device.shell.command(ShellContract.start(config.endpoint, server))
        api = DjangoApi(
            stack.ingest_url,
            config.endpoint,
            config.artifact_dir / "db.sqlite3",
            gateway_token=stack.gateway_token,
        )
        yield E2EContext(config, stack, supervisor, device, api, proxy)
    finally:
        if device is not None:
            device.shell.close()
        supervisor.stop_all()
        stack.stop()
        proxy.close()
        if not config.retain_artifacts and config.artifact_dir.exists():
            shutil.rmtree(config.artifact_dir)


def test_registration_is_for_the_current_endpoint(e2e_context: E2EContext) -> None:
    endpoint = poll_until(
        e2e_context.api.endpoint_data,
        lambda value: (
            value.get("endpoint") == e2e_context.config.endpoint and value.get("registered") is True
        ),
        timeout=e2e_context.config.timeout,
        description=f"registration of {e2e_context.config.endpoint}",
    )
    assert endpoint == {"endpoint": e2e_context.config.endpoint, "registered": True}


def test_exact_telemetry_and_event_delivery(e2e_context: E2EContext) -> None:
    value = 17.25
    e2e_context.device.shell.command(ShellContract.write_float("/3303/0/5700", value))
    initial_events = e2e_context.api.events()
    e2e_context.device.shell.command(ShellContract.send("/3303/0/5700", "/3304/0/5700"))

    resources = poll_until(
        e2e_context.api.resources,
        lambda rows: matching_resource(rows, "temperature", value),
        timeout=e2e_context.config.timeout,
        description="exact temperature telemetry",
    )
    assert matching_resource(resources, "temperature", value)
    events = poll_until(
        e2e_context.api.events,
        lambda rows: len(rows) > len(initial_events),
        timeout=e2e_context.config.timeout,
        description="telemetry event",
    )
    assert any(event["event_type"] in {"3303", "3304"} for event in events[len(initial_events) :])


def test_server_operation_is_received_by_device_and_confirmed(e2e_context: E2EContext) -> None:
    """Queue a write of Device/UTC offset and deliver it on registration update."""

    value = "+02:00"
    operation = e2e_context.seed_and_send(3, 14, "STRING", "utc_offset", value)
    e2e_context.device.logs.wait_for(
        re.escape(f"write 3/0/14={value}"), timeout=e2e_context.config.timeout
    )
    confirmed = e2e_context.wait_operation(
        operation["id"], {"CONFIRMED"}, f"operation {operation['id']} confirmed"
    )
    assert confirmed["status"] == "CONFIRMED"


def test_fota_through_firmware_object(e2e_context: E2EContext) -> None:
    """Run FOTA through Object 5 in manual mode and confirm via post-reboot 3/0/3 read."""

    version = e2e_context.version("2.0.0")
    e2e_context.wait_registered(True)
    e2e_context.device.shell.command(ShellContract.fota_mode("manual"))
    ops_before = len(e2e_context.api.operations())
    update = e2e_context.api.create_firmware_update(version, b"flownexus e2e firmware")

    # Package URI is dispatched immediately on creation (no lwm2m update required).
    uri = f"{e2e_context.stack.firmware_base_url}{update['firmware']['binary']}"
    e2e_context.device.logs.wait_for(
        re.escape(f"write 5/0/1={uri}"), timeout=e2e_context.config.timeout
    )

    # Co-reporting 5/0/3=1 + 5/0/5=0 must NOT abort the update.
    e2e_context.device.shell.command(ShellContract.fota_report(1, 0))
    e2e_context.wait_firmware_update(update["id"], "status DOWNLOADING", status="DOWNLOADING")

    # Duplicate DOWNLOADED reports must only create one 5/0/2 execute operation.
    e2e_context.device.shell.command(ShellContract.fota_state(2))
    e2e_context.device.shell.command(ShellContract.fota_state(2))
    e2e_context.device.logs.wait_for(
        re.escape("execute 5/0/2 (update)"), timeout=e2e_context.config.timeout
    )
    e2e_context.wait_firmware_update(update["id"], "status UPDATING", status="UPDATING")

    # Simulated reboot into the new image: Django reads /3 after re-registration.
    e2e_context.device.shell.command(ShellContract.write_string("/3/0/3", version))
    e2e_context.device.shell.command(ShellContract.stop())
    e2e_context.device.logs.wait_for(r"Disconnected", timeout=e2e_context.config.timeout)
    e2e_context.restart_client()

    finished = e2e_context.wait_firmware_update(update["id"], "FOTA success", status="SUCCEEDED")
    assert finished["firmware"]["version"] == version
    new_operations = e2e_context.api.operations()[ops_before:]
    assert [row["status"] for row in new_operations] == ["CONFIRMED", "CONFIRMED"]


def test_fota_auto_real_http_download_and_apply(e2e_context: E2EContext) -> None:
    """Real HTTP pull from Django /binaries/ in auto mode, apply, and confirm via 5/0/5=1."""

    version = e2e_context.version("2.1.0")
    with e2e_context.fota_auto():
        update = e2e_context.api.create_firmware_update(
            version, f"FW:{version}\nvalid-payload".encode()
        )
        uri = f"{e2e_context.stack.firmware_base_url}{update['firmware']['binary']}"
        e2e_context.device.logs.wait_for(
            re.escape(f"write 5/0/1={uri}"), timeout=e2e_context.config.timeout
        )

        finished = e2e_context.wait_firmware_update(
            update["id"], "auto FOTA success", status="SUCCEEDED", result=1
        )
        assert finished["state"] == 0
        assert [row["status"] for row in e2e_context.api.operations()[-2:]] == [
            "CONFIRMED",
            "CONFIRMED",
        ]


def test_fota_auto_corrupt_image_fails_integrity_without_execute(e2e_context: E2EContext) -> None:
    """Corrupt payload downloaded over HTTP fails with 5/0/5=5 and never executes 5/0/2."""

    with e2e_context.fota_auto():
        update = e2e_context.api.create_firmware_update(
            e2e_context.version("2.2.0"), b"CORRUPT_IMAGE_DATA"
        )
        finished = e2e_context.wait_firmware_update(
            update["id"], "corrupt image failure", status="FAILED", result=5
        )
        assert finished["execute_operation"] is None


def test_fota_auto_rollback_marks_update_failed(e2e_context: E2EContext) -> None:
    """Simulated rollback after 5/0/2 execute reports 5/0/5=8 and marks update FAILED."""

    with e2e_context.fota_auto():
        update = e2e_context.api.create_firmware_update(
            e2e_context.version("2.3.0"), b"FW:ROLLBACK\nbad-boot-image"
        )
        finished = e2e_context.wait_firmware_update(
            update["id"], "rollback failure", status="FAILED", result=8
        )
        assert finished["execute_operation"] is not None


def test_fota_auto_http_500_fails_without_execute(e2e_context: E2EContext) -> None:
    """HTTP 500 during firmware download fails with 5/0/5=8 and never executes 5/0/2."""

    version = e2e_context.version("2.4.0")
    with e2e_context.fota_auto(proxy_mode="http_500"):
        update = e2e_context.api.create_firmware_update(version, f"FW:{version}\nignored".encode())
        finished = e2e_context.wait_firmware_update(
            update["id"], "HTTP 500 failure", status="FAILED", result=8
        )
        assert finished["execute_operation"] is None


def test_fota_auto_mid_stream_tcp_drop_fails_connection_lost(e2e_context: E2EContext) -> None:
    """Mid-stream TCP drop during download fails with 5/0/5=4 and never executes 5/0/2."""

    version = e2e_context.version("2.5.0")
    with e2e_context.fota_auto(proxy_mode="drop_mid_stream"):
        update = e2e_context.api.create_firmware_update(version, f"FW:{version}\nignored".encode())
        finished = e2e_context.wait_firmware_update(
            update["id"], "mid-stream drop failure", status="FAILED", result=4
        )
        assert finished["execute_operation"] is None


def test_fota_504_timeout_reconciles_on_reconnect(e2e_context: E2EContext) -> None:
    """504 timeout on 5/0/1 marks op AMBIGUOUS and reconciles via GET /5 on reconnect."""

    version = e2e_context.version("2.6.0")
    with e2e_context.fota_auto(pause=True):
        update = e2e_context.api.create_firmware_update(
            version, f"FW:{version}\nreconciled".encode()
        )
        send_op_id = update["send_uri_operation"]
        e2e_context.wait_operation(
            send_op_id, {"AMBIGUOUS"}, f"operation {send_op_id} marked AMBIGUOUS after 504"
        )

        # Resume device and trigger registration update so Django reconciles via GET /5.
        e2e_context.device.shell.command(ShellContract.resume())
        e2e_context.device.shell.command(ShellContract.update())

        finished = e2e_context.wait_firmware_update(
            update["id"], "reconciled FOTA success", status="SUCCEEDED", result=1
        )
        assert finished["state"] == 0


def test_deregistration_marks_endpoint_unregistered(e2e_context: E2EContext) -> None:
    e2e_context.wait_registered(True)
    e2e_context.device.shell.command(ShellContract.stop())
    e2e_context.device.logs.wait_for(r"Disconnected", timeout=e2e_context.config.timeout)
    e2e_context.wait_registered(False)

    e2e_context.restart_client()
    e2e_context.wait_registered(True)


def test_write_rejected_by_device_fails_operation(e2e_context: E2EContext) -> None:
    """Write the read-only Device/Manufacturer; the device answers 4.05."""

    operation = e2e_context.seed_and_send(3, 0, "STRING", "manufacturer", "Rejected")
    finished = e2e_context.wait_operation(
        operation["id"], {"CONFIRMED", "FAILED"}, f"operation {operation['id']} finished"
    )
    assert finished["status"] == "FAILED"
