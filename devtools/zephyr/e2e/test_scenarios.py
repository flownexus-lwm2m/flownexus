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
    poll_until,
    resource_at,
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


def _queue_binary(root: Path) -> Path:
    return root / "devtools/zephyr/client/build-queue/zephyr/zephyr.exe"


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
        return poll_until(
            lambda: self.api.operation(operation_id),
            lambda row: row.get("status") in statuses,
            timeout=self.config.timeout,
            description=description,
        )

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

    def send_operation(self, path: str, value: object) -> dict:
        """Write through /api/v1/; Django sends it at once to the registered device."""
        return self.api.write(path, value)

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

    def start_manual_downloading(self, version: str, payload: bytes) -> dict:
        """Start a manual-mode FOTA update and advance it to DOWNLOADING."""
        self.wait_registered(True)
        self.device.shell.command(ShellContract.fota_mode("manual"))
        update = self.api.create_firmware_update(version, payload)
        uri = f"{self.stack.firmware_base_url}{update['firmware']['binary']}"
        self.device.logs.wait_for(re.escape(f"write 5/0/1={uri}"), timeout=self.config.timeout)
        self.device.shell.command(ShellContract.fota_report(1, 0))
        self.wait_firmware_update(update["id"], "status DOWNLOADING", status="DOWNLOADING")
        return update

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
        api_token = stack.provision_api(config.endpoint)
        binary = _binary(root)
        device = start_zephyr(
            supervisor,
            config,
            binary=binary,
            arguments=os.getenv("FLOWNEXUS_ZEPHYR_ARGS", "").split(),
        )
        server = f"coap://127.0.0.1:{config.leshan_coap_port}"
        device.shell.command(ShellContract.start(config.endpoint, server))
        api = DjangoApi(stack.django_url, config.endpoint, api_token)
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
            value.get("name") == e2e_context.config.endpoint and value.get("registered") is True
        ),
        timeout=e2e_context.config.timeout,
        description=f"registration of {e2e_context.config.endpoint}",
    )
    assert endpoint["name"] == e2e_context.config.endpoint
    assert endpoint["site"] == "e2e"
    assert endpoint["reachability"] == "online"
    assert endpoint["lifetime"] > 0
    assert endpoint["binding_mode"] == "U"


def test_exact_telemetry_and_event_delivery(e2e_context: E2EContext) -> None:
    value = 17.25
    e2e_context.device.shell.command(ShellContract.write_float("/3303/0/5700", value))
    initial_events = e2e_context.api.events()
    e2e_context.device.shell.command(ShellContract.send("/3303/0/5700", "/3304/0/5700"))

    resources = poll_until(
        lambda: e2e_context.api.resources("/3303/0/5700"),
        lambda rows: matching_resource(rows, "/3303/0/5700", value),
        timeout=e2e_context.config.timeout,
        description="exact temperature telemetry",
    )
    assert matching_resource(resources, "/3303/0/5700", value)
    events = poll_until(
        e2e_context.api.events,
        lambda rows: len(rows) > len(initial_events),
        timeout=e2e_context.config.timeout,
        description="telemetry event",
    )
    assert any(event["type"] in {"3303", "3304"} for event in events[len(initial_events) :])


@pytest.mark.parametrize(
    ("target", "resource"),
    [("/3303/0/5700", "/3303/0/5700"), ("/3304/0", "/3304/0/5700")],
    ids=["resource", "instance"],
)
def test_observed_value_change_is_ingested(
    e2e_context: E2EContext, target: str, resource: str
) -> None:
    """A changed value arrives through Observe, without an LwM2M Send."""

    api, device, config = e2e_context.api, e2e_context.device, e2e_context.config
    log_path = target.strip("/")
    e2e_context.wait_registered(True)
    observation = api.observe(target)
    device.logs.wait_for(rf"Observer added for {log_path}\b", timeout=config.timeout)
    poll_until(
        api.observations,
        lambda rows: any(
            row["id"] == observation["id"] and row["status"] == "active" for row in rows
        ),
        timeout=config.timeout,
        description=f"active observation of {target}",
    )

    for value in (41.25, 42.5):
        device.shell.command(ShellContract.write_float(resource, value))
        poll_until(
            lambda: api.resources(resource),
            lambda rows, value=value: matching_resource(rows, resource, value),
            timeout=config.timeout,
            description=f"notification {resource}={value}",
        )

    api.cancel_observation(observation["id"])
    device.logs.wait_for(rf"Observer removed for {log_path}\b", timeout=config.timeout)
    assert api.observations() == []


def test_object_model_multi_instance_and_signal_resources(e2e_context: E2EContext) -> None:
    """Objects 3 and 4 as typed by the OMA models: multi-instance resources and /4/0/2."""
    api = e2e_context.api
    e2e_context.device.shell.command(ShellContract.write_int("/4/0/2", -75, bits=16))
    e2e_context.device.shell.command(ShellContract.send("/4/0/2"))

    signal = poll_until(
        lambda: api.resources("/4/0/2"),
        lambda rows: matching_resource(rows, "/4/0/2", -75),
        timeout=e2e_context.config.timeout,
        description="radio signal strength",
    )
    assert resource_at(signal, "/4/0/2")["name"] == "Radio Signal Strength"
    voltages = poll_until(
        lambda: api.resources("/3/0/7"),
        lambda rows: any(row["path"] == "/3/0/7/0" for row in rows),
        timeout=e2e_context.config.timeout,
        description="power source voltage instances from the registration read",
    )
    assert resource_at(voltages, "/3/0/7/0")["name"] == "Power Source Voltage"


def test_server_operation_is_received_by_device_and_confirmed(e2e_context: E2EContext) -> None:
    """Queue a write of Device/UTC offset and deliver it on registration update."""

    value = "+02:00"
    operation = e2e_context.send_operation("/3/0/14", value)
    e2e_context.device.logs.wait_for(
        re.escape(f"write 3/0/14={value}"), timeout=e2e_context.config.timeout
    )
    confirmed = e2e_context.wait_operation(
        operation["id"], {"confirmed"}, f"operation {operation['id']} confirmed"
    )
    assert confirmed["status"] == "confirmed"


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

    # Simulated reboot into the new image: Django reads /3 after re-registration -> VERIFYING.
    e2e_context.device.shell.command(ShellContract.write_string("/3/0/3", version))
    e2e_context.device.shell.command(ShellContract.stop())
    e2e_context.device.logs.wait_for(r"Disconnected", timeout=e2e_context.config.timeout)
    e2e_context.restart_client()

    e2e_context.wait_firmware_update(update["id"], "status VERIFYING", status="VERIFYING")

    # Device confirms MCUboot image and reports 5/0/3=0, 5/0/5=1 -> SUCCEEDED.
    e2e_context.device.shell.command(ShellContract.fota_report(0, 1))
    finished = e2e_context.wait_firmware_update(update["id"], "FOTA success", status="SUCCEEDED")
    assert finished["firmware"]["version"] == version
    new_operations = e2e_context.api.operations()[ops_before:]
    assert [row["status"] for row in new_operations] == ["confirmed", "confirmed"]


def test_fota_lost_downloaded_send_reconciles_on_update(e2e_context: E2EContext) -> None:
    """F2: a lost 5/0/3=2 report is recovered via GET /5 on the next registration update."""

    version = e2e_context.version("2.7.0")
    update = e2e_context.start_manual_downloading(version, b"fota-f2-payload")

    # Set 5/0/3=2 locally without Send or observation, simulating a lost report.
    response = requests.delete(
        f"http://127.0.0.1:{e2e_context.config.leshan_http_port}"
        f"/api/clients/{e2e_context.config.endpoint}/5/0/observe",
        params={"timeout": 5},
        timeout=10,
    )
    response.raise_for_status()
    e2e_context.device.shell.command(ShellContract.write_uint("/5/0/3", 2, bits=8))
    e2e_context.device.shell.command(ShellContract.update())

    e2e_context.device.logs.wait_for(
        re.escape("execute 5/0/2 (update)"), timeout=e2e_context.config.timeout
    )
    e2e_context.wait_firmware_update(update["id"], "F2 reconciled UPDATING", status="UPDATING")

    # F4: updating /3/0/3 locally and sending a registration update retries GET /3 -> VERIFYING.
    e2e_context.device.shell.command(ShellContract.write_string("/3/0/3", version))
    e2e_context.device.shell.command(ShellContract.update())
    e2e_context.wait_firmware_update(update["id"], "F4 retried /3 -> VERIFYING", status="VERIFYING")

    # Confirm with 5/0/5=1 so the endpoint is clean for subsequent scenarios.
    e2e_context.device.shell.command(ShellContract.fota_report(0, 1))
    e2e_context.wait_firmware_update(update["id"], "F2/F4 SUCCEEDED", status="SUCCEEDED")


def test_fota_revert_during_verifying_marks_failed(e2e_context: E2EContext) -> None:
    """F5: reverting 3/0/3 before 5/0/5=1 confirmation marks a VERIFYING update FAILED."""

    version = e2e_context.version("2.8.0")
    update = e2e_context.start_manual_downloading(version, b"fota-f5-revert")
    e2e_context.device.shell.command(ShellContract.fota_state(2))
    e2e_context.device.logs.wait_for(
        re.escape("execute 5/0/2 (update)"), timeout=e2e_context.config.timeout
    )
    e2e_context.wait_firmware_update(update["id"], "status UPDATING", status="UPDATING")

    # First boot on new version -> VERIFYING (not yet confirmed).
    e2e_context.device.shell.command(ShellContract.write_string("/3/0/3", version))
    e2e_context.device.shell.command(ShellContract.stop())
    e2e_context.device.logs.wait_for(r"Disconnected", timeout=e2e_context.config.timeout)
    e2e_context.restart_client()
    e2e_context.wait_firmware_update(update["id"], "status VERIFYING", status="VERIFYING")

    # Simulated MCUboot revert back to old version before confirmation -> FAILED.
    e2e_context.device.shell.command(ShellContract.write_string("/3/0/3", "1.0.0"))
    e2e_context.device.shell.command(ShellContract.stop())
    e2e_context.device.logs.wait_for(r"Disconnected", timeout=e2e_context.config.timeout)
    e2e_context.restart_client()

    failed = e2e_context.wait_firmware_update(update["id"], "reverted FAILED", status="FAILED")
    assert "reverted" in failed["failure_reason"].lower()


def test_fota_deadline_expiry_reconciles_then_fails(e2e_context: E2EContext) -> None:
    """F1: an expired DOWNLOADING update fails after a final /5 read against a paused device."""

    version = e2e_context.version("2.9.0")
    update = e2e_context.start_manual_downloading(version, b"fota-f1-deadline")

    e2e_context.device.shell.command(ShellContract.pause())
    try:
        e2e_context.stack.run_django_python(
            f"from datetime import timedelta; from django.utils import timezone; "
            f"from sensordata.models import FirmwareUpdate; "
            f"from sensordata.tasks import sweep_fota_deadlines; "
            f"FirmwareUpdate.objects.filter(pk={update['id']}).update("
            f"timestamp_updated=timezone.now() - timedelta(hours=2)); "
            f"assert sweep_fota_deadlines() == 1"
        )
    finally:
        e2e_context.device.shell.command(ShellContract.resume(), check=False)

    failed = e2e_context.wait_firmware_update(update["id"], "deadline FAILED", status="FAILED")
    assert "timed out" in failed["failure_reason"].lower()


def test_queue_mode_send_dispatches_queued_operation(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """F3 + F7: sleeping Queue Mode client gets 503 (queued) and receives op on LwM2M Send."""

    if os.getenv("FLOWNEXUS_RUN_E2E") != "1":
        pytest.skip("set FLOWNEXUS_RUN_E2E=1 to run local service E2E scenarios")
    root = Path(__file__).resolve().parents[3]
    binary = _queue_binary(root)
    if not binary.is_file():
        pytest.skip(f"Missing Queue Mode native_sim binary (run make build-native_sim): {binary}")

    env_root = os.getenv("FLOWNEXUS_E2E_ARTIFACT_ROOT")
    artifact_root = Path(env_root) if env_root else tmp_path_factory.mktemp("e2e-queue")
    config = RunConfig.create(root, artifact_root)
    write_run_metadata(config)
    supervisor = ProcessSupervisor(config.artifact_dir)
    stack = LocalStack(config, queue_mode_awake_seconds=2)
    device = None
    try:
        stack.start()
        api_token = stack.provision_api(config.endpoint)
        device = start_zephyr(supervisor, config, binary=binary, name="zephyr-queue")
        server = f"coap://127.0.0.1:{config.leshan_coap_port}"
        device.shell.command(ShellContract.start(config.endpoint, server))
        api = DjangoApi(stack.django_url, config.endpoint, api_token)

        poll_until(
            api.endpoint_data,
            lambda value: value.get("registered") is True and "Q" in value.get("binding_mode", ""),
            timeout=config.timeout,
            description="Queue Mode registration",
        )
        # Wait until the configured 2 s awake window elapses so Leshan and Django mark it sleeping.
        poll_until(
            api.endpoint_data,
            lambda value: value.get("reachability") == "sleeping",
            timeout=config.timeout,
            interval=0.5,
            description="Queue Mode sleeping reachability (F7)",
        )

        # Queue a write while sleeping: wait until Celery tries Leshan, gets 503, and defers
        # without burning retry attempts (last_attempt_at set, attempts == 0, status == 'queued').
        operation = api.write("/3/0/14", "+03:00")
        poll_until(
            lambda: api.operation(operation["id"]),
            lambda row: (
                row.get("status") == "queued"
                and row.get("last_attempt_at") is not None
                and row.get("attempts") == 0
            ),
            timeout=config.timeout,
            description="operation deferred as queued after Leshan 503 while sleeping",
        )

        # Waking with a plain LwM2M Send (no registration update) must dispatch the queued op (F3).
        device.shell.command(ShellContract.send("/3303/0/5700"))
        device.logs.wait_for(re.escape("write 3/0/14=+03:00"), timeout=config.timeout)
        confirmed = poll_until(
            lambda: api.operation(operation["id"]),
            lambda row: row.get("status") == "confirmed",
            timeout=config.timeout,
            description="queued operation confirmed after LwM2M Send (F3)",
        )
        assert confirmed["status"] == "confirmed"
    finally:
        if device is not None:
            device.shell.close()
        supervisor.stop_all()
        stack.stop()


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
            "confirmed",
            "confirmed",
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
            send_op_id, {"ambiguous"}, f"operation {send_op_id} marked AMBIGUOUS after 504"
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
    """Write Application Type of a Temperature instance the device does not have."""

    operation = e2e_context.send_operation("/3303/9/5750", "Rejected")
    finished = e2e_context.wait_operation(
        operation["id"], {"confirmed", "failed"}, f"operation {operation['id']} finished"
    )
    assert finished["status"] == "failed"
