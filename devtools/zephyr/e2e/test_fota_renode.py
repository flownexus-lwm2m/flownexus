# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Tier-2 Renode + MCUboot FOTA E2E tests on nucleo_h753zi.

Run with ``FLOWNEXUS_RUN_RENODE=1`` after building the signed MCUboot images
(``make build-renode``) and pulling ``antmicro/renode:latest``.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from .harness import (
    DjangoApi,
    ProcessSupervisor,
    RunConfig,
    ShellContract,
    poll_until,
    write_run_metadata,
)
from .renode import RENODE_HOST_IP, RenodeDevice
from .stack import LocalStack

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[3]
CLIENT_DIR = ROOT / "devtools/zephyr/client"


MCUBOOT_HEX = CLIENT_DIR / "build-renode-v1/mcuboot/zephyr/zephyr.hex"
V1_HEX = CLIENT_DIR / "build-renode-v1/client/zephyr/zephyr.signed.hex"
V1_OBSERVE_HEX = CLIENT_DIR / "build-renode-v1-observe/client/zephyr/zephyr.signed.hex"
V2_BIN = CLIENT_DIR / "build-renode-v2/client/zephyr/zephyr.signed.bin"
V2_OBSERVE_BIN = CLIENT_DIR / "build-renode-v2-observe/client/zephyr/zephyr.signed.bin"
V2_UNCONFIRMED_BIN = CLIENT_DIR / "build-renode-v2-unconfirmed/client/zephyr/zephyr.signed.bin"
ARTIFACTS = (MCUBOOT_HEX, V1_HEX, V1_OBSERVE_HEX, V2_BIN, V2_OBSERVE_BIN, V2_UNCONFIRMED_BIN)


def _require_renode_artifacts() -> None:
    missing = [p for p in ARTIFACTS if not p.is_file()]
    if missing:
        msg = f"Missing Renode MCUboot build artifacts (run make build-renode): {missing}"
        if os.environ.get("FLOWNEXUS_RUN_RENODE") == "1":
            pytest.fail(msg)
        pytest.skip(msg)


@dataclass
class RenodeEnv:
    """Running Renode MCUboot device paired with Django/Leshan test helpers."""

    config: RunConfig
    endpoint: str
    server: str
    device: RenodeDevice
    api: DjangoApi
    _boot_count: int = 0

    def wait_boot(self, *patterns: str) -> None:
        """Wait for MCUboot/app log patterns in order, ending with Client initialized."""
        for pattern in (*patterns, r"Client initialized"):
            self.device.uart.wait_for(pattern, timeout=self.config.timeout)

    def start_client(self, ready_pattern: str = r"Registration complete") -> None:
        """Start the LwM2M client over UART shell and wait for the ready log line."""
        self._boot_count += 1
        time.sleep(0.3)
        self.device.uart.send_command(
            ShellContract.start(self.endpoint, self.server, rng_skip=self._boot_count * 16)
        )
        self.device.uart.wait_for(ready_pattern, timeout=self.config.timeout)

    def wait_update(self, update_id: int, desc: str, **expected: object) -> dict:
        def row_for(rows: list[dict]) -> dict | None:
            return next((row for row in rows if row["id"] == update_id), None)

        rows = poll_until(
            self.api.firmware_updates,
            lambda rows: (
                (row := row_for(rows)) is not None
                and all(row[key] == value for key, value in expected.items())
            ),
            timeout=self.config.timeout,
            interval=0.5,
            description=desc,
        )
        row = row_for(rows)
        assert row is not None
        return row


@pytest.fixture(scope="module")
def renode_stack(tmp_path_factory: pytest.TempPathFactory):
    if os.getenv("FLOWNEXUS_RUN_RENODE") != "1":
        pytest.skip("set FLOWNEXUS_RUN_RENODE=1 to run Renode + MCUboot FOTA E2E tests")
    _require_renode_artifacts()
    artifact_root = Path(
        os.getenv("FLOWNEXUS_E2E_ARTIFACT_ROOT", tmp_path_factory.mktemp("renode"))
    )
    config = RunConfig.create(ROOT, artifact_root)
    write_run_metadata(config)
    stack = LocalStack(
        config,
        firmware_base_url=f"http://{RENODE_HOST_IP}:{config.django_port}",
        coap_bind_host="0.0.0.0",
    )
    try:
        stack.start()
        yield config, stack
    finally:
        stack.stop()


@pytest.fixture
def renode_env(renode_stack, request: pytest.FixtureRequest):
    config, stack = renode_stack
    tag = request.node.originalname.rsplit("_", 1)[-1][:6]
    endpoint = f"{config.endpoint}-{tag}"
    supervisor = ProcessSupervisor(config.artifact_dir)
    device: RenodeDevice | None = None
    try:
        device = RenodeDevice(
            supervisor,
            config.artifact_dir,
            mcuboot_hex=MCUBOOT_HEX,
            app_signed_hex=getattr(request, "param", V1_HEX),
            runtime=stack._runtime or "docker",
            tcp_forwards=(config.django_port,),
            udp_forwards=(config.leshan_coap_port,),
            name=f"renode-{tag}",
            timeout=config.timeout,
        )
        env = RenodeEnv(
            config=config,
            endpoint=endpoint,
            server=f"coap://{RENODE_HOST_IP}:{config.leshan_coap_port}",
            device=device,
            api=DjangoApi(stack.django_url, endpoint, stack.provision_api(endpoint)),
        )
        env.wait_boot()
        env.start_client()
        poll_until(
            env.api.endpoint_data,
            lambda value: value.get("registered") is True,
            timeout=config.timeout,
            description=f"initial Renode registration ({endpoint})",
        )
        yield env
    finally:
        if device is not None:
            device.close()
        supervisor.stop_all()


def test_renode_mcuboot_fota_happy_path(renode_env: RenodeEnv) -> None:
    """Real HTTP pull, STM32H7 flash write, MCUboot RSA-2048 swap, and confirm."""

    update = renode_env.api.create_firmware_update("v2.0.0", V2_BIN.read_bytes())

    # Device downloads ~234 KB over HTTP, flashes slot1, requests upgrade, and reboots.
    renode_env.wait_boot(r"Swap type: test", r"Image version: v2\.0\.0")

    # Re-register v2.0.0: client confirms MCUboot image; Django reads /3 and marks SUCCEEDED.
    renode_env.start_client(ready_pattern=r"MCUboot image confirmed")

    finished = renode_env.wait_update(update["id"], "Renode FOTA success", status="SUCCEEDED")
    assert finished["firmware"]["version"] == "v2.0.0"


@pytest.mark.parametrize("renode_env", [V1_OBSERVE_HEX], indirect=True, ids=["v1-observe"])
def test_renode_mcuboot_fota_observe(renode_env: RenodeEnv) -> None:
    """Both images report Object 5 only through Observe, never with LwM2M Send."""

    update = renode_env.api.create_firmware_update("v2.1.0", V2_OBSERVE_BIN.read_bytes())

    renode_env.device.uart.wait_for(r"Observer added for 5/0\b", timeout=renode_env.config.timeout)
    renode_env.device.uart.wait_for(r"write 5/0/1=", timeout=renode_env.config.timeout)
    renode_env.wait_boot(r"Swap type: test", r"Image version: v2\.1\.0")

    renode_env.start_client(ready_pattern=r"MCUboot image confirmed")

    finished = renode_env.wait_update(update["id"], "Observe-only FOTA success", status="SUCCEEDED")
    assert finished["firmware"]["version"] == "v2.1.0"


def test_renode_mcuboot_rejects_corrupt_signature(renode_env: RenodeEnv) -> None:
    """MCUboot rejects a tampered image signature in slot1 and keeps v1.0.0."""

    tampered = bytearray(V2_BIN.read_bytes())
    # Corrupt payload bytes well past the 1 KB MCUboot header so RSA/SHA-256 verification fails.
    tampered[2048] ^= 0xFF
    tampered[2049] ^= 0xAA

    update = renode_env.api.create_firmware_update("v2.0.1", bytes(tampered))

    renode_env.wait_boot(r"Image in the secondary slot is not valid", r"Image version: v1\.0\.0")
    renode_env.start_client()

    finished = renode_env.wait_update(update["id"], "corrupt signature rejected", status="FAILED")
    assert "1.0.0" in finished["failure_reason"]


def test_renode_mcuboot_reverts_unconfirmed_image(renode_env: RenodeEnv) -> None:
    """Unconfirmed v2.0.0 reverts to v1.0.0 on hard reset; Django marks update FAILED."""

    update = renode_env.api.create_firmware_update("v2.0.2", V2_UNCONFIRMED_BIN.read_bytes())

    renode_env.wait_boot(r"Swap type: test", r"Image version: v2\.0\.0")

    # Hard reset before confirming -> MCUboot reverts slot0 back to v1.0.0!
    renode_env.device.hard_reset()
    renode_env.wait_boot(r"Swap type: revert", r"Image version: v1\.0\.0")
    renode_env.start_client()

    finished = renode_env.wait_update(update["id"], "unconfirmed image rollback", status="FAILED")
    assert "1.0.0" in finished["failure_reason"]
