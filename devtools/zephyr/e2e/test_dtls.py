# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""DTLS 1.2 with X.509 and Connection ID, and mTLS FOTA, on native_sim.

The DTLS client build compiles in the device sets of the test-only PKI
(devtools/test-pki) and selects one with ``--pki-set``. The device reaches
Leshan through a UDP relay that can move to a new source port, and downloads
firmware from nginx rendered from the Ansible firmware host template.
"""

from __future__ import annotations

import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

import pytest
import requests

from .harness import (
    DjangoApi,
    LogStream,
    ProcessSupervisor,
    RunConfig,
    ShellContract,
    UdpRelay,
    ZephyrDevice,
    matching_resource,
    poll_until,
    start_zephyr,
    write_run_metadata,
)
from .stack import FirmwareMtlsHost, LocalStack

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[3]
TEST_PKI = ROOT / "devtools/test-pki"
ENDPOINT = "e2e-dtls-1"
HANDSHAKE, CID_DATA = 22, 25


def _dtls_binary() -> Path:
    candidate = os.getenv("FLOWNEXUS_ZEPHYR_DTLS_BINARY")
    if candidate:
        return Path(candidate).expanduser().resolve()
    return ROOT / "devtools/zephyr/client/build-dtls/zephyr/zephyr.exe"


def _plain_binary() -> Path:
    candidate = os.getenv("FLOWNEXUS_ZEPHYR_BINARY")
    if candidate:
        return Path(candidate).expanduser().resolve()
    return ROOT / "devtools/zephyr/client/build/zephyr/zephyr.exe"


@dataclass(frozen=True)
class DtlsContext:
    config: RunConfig
    stack: LocalStack
    firmware: FirmwareMtlsHost
    relay: UdpRelay
    supervisor: ProcessSupervisor
    device: ZephyrDevice
    api: DjangoApi

    @property
    def coaps_server(self) -> str:
        return f"coaps://localhost:{self.config.leshan_coaps_port}"

    def wait_operation(self, operation_id: int, statuses: set[str]) -> dict:
        return poll_until(
            lambda: self.api.operation(operation_id),
            lambda row: row.get("status") in statuses,
            timeout=self.config.timeout,
            description=f"operation {operation_id} in {statuses}",
        )

    def send_and_check(self, value: float) -> None:
        self.device.shell.command(ShellContract.write_float("/3303/0/5700", value))
        self.device.shell.command(ShellContract.send("/3303/0/5700"))
        poll_until(
            lambda: self.api.resources("/3303/0/5700"),
            lambda rows: matching_resource(rows, "/3303/0/5700", value),
            timeout=self.config.timeout,
            description=f"temperature {value} over DTLS",
        )

    def write_and_confirm(self, value: str) -> None:
        operation = self.api.write("/3/0/14", value)
        self.device.logs.wait_for(re.escape(f"write 3/0/14={value}"), timeout=self.config.timeout)
        assert self.wait_operation(operation["id"], {"confirmed"})["status"] == "confirmed"

    def start_device(self, name: str, pki_set: str | None, plaintext: bool = False) -> ZephyrDevice:
        binary = _plain_binary() if plaintext else _dtls_binary()
        if not binary.is_file() and plaintext and os.getenv("FLOWNEXUS_ZEPHYR_BINARY"):
            pytest.fail(f"FLOWNEXUS_ZEPHYR_BINARY does not exist: {binary}")
        if not binary.is_file():
            pytest.skip(f"Missing native_sim binary (run make build-native_sim): {binary}")
        arguments = () if plaintext or pki_set is None else (f"--pki-set={pki_set}",)
        return start_zephyr(
            self.supervisor, self.config, binary=binary, arguments=arguments, name=name
        )


@pytest.fixture(scope="module")
def dtls(tmp_path_factory: pytest.TempPathFactory):
    if os.getenv("FLOWNEXUS_RUN_E2E") != "1":
        pytest.skip("set FLOWNEXUS_RUN_E2E=1 to run the DTLS E2E scenarios")
    binary = _dtls_binary()
    if not binary.is_file() and os.getenv("FLOWNEXUS_ZEPHYR_DTLS_BINARY"):
        pytest.fail(f"FLOWNEXUS_ZEPHYR_DTLS_BINARY does not exist: {binary}")
    if not binary.is_file():
        pytest.skip(f"Missing DTLS native_sim binary (run make build-native_sim): {binary}")
    artifact_root = Path(os.getenv("FLOWNEXUS_E2E_ARTIFACT_ROOT", tmp_path_factory.mktemp("dtls")))
    config = RunConfig.create(ROOT, artifact_root)
    write_run_metadata(config)
    supervisor = ProcessSupervisor(config.artifact_dir)
    firmware = FirmwareMtlsHost(config, config.artifact_dir / "media")
    stack = LocalStack(config, firmware_base_url=firmware.base_url)
    relay = UdpRelay(("127.0.0.1", config.leshan_coaps_port))
    device = None
    try:
        stack.start()
        firmware.runtime = stack.runtime
        firmware.start()
        api = DjangoApi(stack.django_url, ENDPOINT, stack.provision_api(ENDPOINT))
        device = start_zephyr(
            supervisor, config, binary=binary, arguments=[f"--pki-set={ENDPOINT}"]
        )
        device.shell.command(ShellContract.start(ENDPOINT, f"coaps://localhost:{relay.port}"))
        poll_until(
            api.endpoint_data,
            lambda value: value.get("registered") is True,
            timeout=config.timeout,
            description=f"DTLS registration of {ENDPOINT}",
        )
        yield DtlsContext(config, stack, firmware, relay, supervisor, device, api)
    finally:
        if device is not None:
            device.shell.close()
        supervisor.stop_all()
        firmware.stop()
        stack.stop()
        relay.close()
        if not config.retain_artifacts and config.artifact_dir.exists():
            shutil.rmtree(config.artifact_dir)


def _leshan_log(ctx: DtlsContext) -> str:
    return (ctx.config.artifact_dir / "leshan.log").read_text(errors="replace")


def test_registers_over_dtls_with_connection_id(dtls: DtlsContext) -> None:
    endpoint = dtls.api.endpoint_data()
    assert endpoint["transport_security"] == "dtls_x509"
    assert dtls.relay.content_types[HANDSHAKE] > 0
    assert dtls.relay.content_types[CID_DATA] > 0, "the client never sent records with a CID"
    assert 0 < dtls.relay.largest_downlink <= 1000, "above the DTLS datagram limit of the nRF9160"


def test_send_and_downlink_over_dtls(dtls: DtlsContext) -> None:
    dtls.send_and_check(21.75)
    dtls.write_and_confirm("+01:00")
    operation = dtls.api.execute("/3/0/4")
    dtls.device.logs.wait_for(re.escape("execute 3/0/4"), timeout=dtls.config.timeout)
    assert dtls.wait_operation(operation["id"], {"confirmed"})["status"] == "confirmed"


def test_connection_id_survives_source_port_change(dtls: DtlsContext) -> None:
    old_port, new_port = dtls.relay.rebind()
    assert old_port != new_port
    dtls.send_and_check(22.5)
    dtls.write_and_confirm("+04:00")
    assert dtls.relay.content_types[HANDSHAKE] == 0, "the client ran a new handshake"
    assert dtls.relay.content_types[CID_DATA] > 0


def test_plaintext_registration_of_dtls_endpoint_is_rejected(dtls: DtlsContext) -> None:
    hijacker = dtls.start_device("zephyr-hijack", "", plaintext=True)
    try:
        server = f"coap://127.0.0.1:{dtls.config.leshan_coap_port}"
        hijacker.shell.command(ShellContract.start(ENDPOINT, server))
        hijacker.logs.wait_for(r"Failed with code 4\.3", timeout=dtls.config.timeout)
        hijacker.shell.command(ShellContract.stop(), check=False)
    finally:
        hijacker.shell.close()
        hijacker.process.stop()
    endpoint = dtls.api.endpoint_data()
    assert endpoint["registered"] is True
    assert endpoint["transport_security"] == "dtls_x509"
    dtls.send_and_check(23.25)


@pytest.mark.parametrize(
    "prefix",
    ["coaps://127.0.0.1", "coaps://user@127.0.0.1", "coaps://[::1]", "coap://localhost"],
)
def test_unverifiable_dtls_server_is_refused(dtls: DtlsContext, prefix: str) -> None:
    """The engine skips the server certificate check for IP literals, so the app refuses them.

    It would also register in cleartext with a coap:// URI. No --pki-set: this also covers
    startup with the default set.
    """
    device = dtls.start_device("zephyr-unverifiable", None)
    try:
        server = f"{prefix}:{dtls.config.leshan_coaps_port}"
        device.shell.command(ShellContract.start(ENDPOINT, server), check=False)
        device.logs.wait_for(r"DTLS server URI needs coaps://", timeout=dtls.config.timeout)
        assert "start lwm2m client" not in "\n".join(_drain(device.logs)).lower()
    finally:
        device.shell.close()
        device.process.stop()


@pytest.mark.parametrize(
    ("pki_set", "device_log", "leshan_reason"),
    [
        ("e2e-dtls-2", r"Failed with code 4\.3", None),
        ("no-client-auth", r"sm_do_network_error", "clientAuth"),
        ("untrusted-ca", r"sm_do_network_error", "could not be validated"),
        ("untrusted-server", r"Cannot connect UDP \(-103\)", None),
    ],
)
def test_rejected_device_credentials(
    dtls: DtlsContext, pki_set: str, device_log: str, leshan_reason: str | None
) -> None:
    """Wrong CN: 4.03 on Register. Bad device cert: Leshan aborts the handshake.

    Untrusted server: the device aborts the handshake itself.
    """
    rejections = _leshan_log(dtls).count("security.dtls_client_rejected")
    device = dtls.start_device(f"zephyr-{pki_set}", pki_set)
    try:
        device.shell.command(ShellContract.start(ENDPOINT, dtls.coaps_server))
        device.logs.wait_for(device_log, timeout=dtls.config.timeout)
        if leshan_reason is None:
            assert _leshan_log(dtls).count("security.dtls_client_rejected") == rejections
        else:
            poll_until(
                lambda: _leshan_log(dtls),
                lambda log: (
                    re.search(rf"security\.dtls_client_rejected.*{re.escape(leshan_reason)}", log)
                    is not None
                ),
                timeout=dtls.config.timeout,
                description=f"Leshan rejects {pki_set}",
            )
        assert "Registration complete" not in "\n".join(_drain(device.logs))
    finally:
        device.shell.command(ShellContract.stop(), check=False)
        device.shell.close()
        device.process.stop()
    assert dtls.api.endpoint_data()["transport_security"] == "dtls_x509"


def _drain(logs: LogStream) -> list[str]:
    lines = []
    while not logs.process.output.empty():
        lines.append(logs.process.output.get_nowait())
    return lines


@pytest.mark.parametrize(
    ("pki_set", "scheme", "device_log"),
    [
        (ENDPOINT, "http", r"Invalid FOTA URI: http://"),
        ("untrusted-server", "https", r"FOTA HTTP download failed"),
    ],
)
def test_fota_refuses_unverified_host(
    dtls: DtlsContext, pki_set: str, scheme: str, device_log: str
) -> None:
    device = dtls.start_device(f"zephyr-fota-{scheme}", pki_set)
    try:
        host = dtls.firmware.base_url.split("://", 1)[1]
        # The shell writes resources only after a client start; nothing listens here.
        device.shell.command(ShellContract.start(ENDPOINT, "coaps://localhost:1"))
        device.shell.command(ShellContract.fota_mode("auto"))
        device.shell.command(ShellContract.write_string("/5/0/1", f"{scheme}://{host}/x"))
        device.logs.wait_for(device_log, timeout=dtls.config.timeout)
    finally:
        device.shell.close()
        device.process.stop()


def test_fota_downloads_over_mtls(dtls: DtlsContext) -> None:
    version = "dtls-2.0.0"
    dtls.device.shell.command(ShellContract.fota_mode("auto"))
    try:
        update = dtls.api.create_firmware_update(version, f"FW:{version}\nmtls".encode())
        uri = f"{dtls.firmware.base_url}{update['firmware']['binary']}"
        assert uri.startswith("https://")
        dtls.device.logs.wait_for(re.escape(f"write 5/0/1={uri}"), timeout=dtls.config.timeout)
        poll_until(
            dtls.api.firmware_updates,
            lambda rows: any(
                row["id"] == update["id"] and row["status"] == "SUCCEEDED" for row in rows
            ),
            timeout=dtls.config.timeout,
            description="FOTA over mTLS",
        )
    finally:
        dtls.device.shell.command(ShellContract.fota_mode("manual"))

    ca = TEST_PKI / "server/ca-root.pem"
    device = TEST_PKI / "devices" / ENDPOINT
    anonymous = requests.get(uri, verify=ca, timeout=10)
    assert anonymous.status_code == 400
    untrusted = TEST_PKI / "devices/untrusted-ca"
    rejected = requests.get(
        uri,
        verify=ca,
        cert=(untrusted / "device-chain.pem", untrusted / "device.key"),
        timeout=10,
    )
    assert rejected.status_code == 400
    server = TEST_PKI / "server"
    server_cert = requests.get(
        uri, verify=ca, cert=(server / "fw-chain.pem", server / "fw.key"), timeout=10
    )
    assert server_cert.status_code == 400, "a serverAuth-only certificate must not authenticate"
    allowed = requests.get(
        uri, verify=ca, cert=(device / "device-chain.pem", device / "device.key"), timeout=10
    )
    assert allowed.status_code == 200
    assert allowed.content == f"FW:{version}\nmtls".encode()
