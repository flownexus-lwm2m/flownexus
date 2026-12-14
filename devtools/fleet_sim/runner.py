# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Foreground runner for long-running simulated LwM2M fleets."""

from __future__ import annotations

import math
import os
import signal
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from devtools.zephyr.e2e.harness import (
    HarnessError,
    ProcessSupervisor,
    ShellContract,
    ZephyrDevice,
    attach_device,
)
from devtools.zephyr.e2e.renode import RENODE_HOST_IP, RenodeDevice

from .config import FleetSimConfig
from .logs import RotatingLogWriter, create_run_log_dir

REPO_ROOT = Path(__file__).resolve().parents[2]
CLIENT_DIR = Path("devtools/zephyr/client")


class FleetSimError(RuntimeError):
    """Raised when fleet simulator prerequisites or startup fail."""


_RENODE_FIRMWARE_DIRS = {
    "v1.0.0": "build-renode-v1",
    "v2.0.0": "build-renode-v2",
}


def renode_artifact_paths(repo_root: Path, initial_firmware: str) -> dict[str, Path]:
    """Return paths to MCUboot hex, initial app hex, and signed FOTA binaries."""

    client = repo_root / CLIENT_DIR
    fw_dir = _RENODE_FIRMWARE_DIRS[initial_firmware]
    return {
        "mcuboot_hex": client / "build-renode-v1/mcuboot/zephyr/zephyr.hex",
        "app_signed_hex": client / f"{fw_dir}/client/zephyr/zephyr.signed.hex",
        "v1_signed_bin": client / "build-renode-v1/client/zephyr/zephyr.signed.bin",
        "v2_signed_bin": client / "build-renode-v2/client/zephyr/zephyr.signed.bin",
    }


def validate_prerequisites(config: FleetSimConfig, repo_root: Path = REPO_ROOT) -> None:
    """Verify all required firmware binaries and config paths exist before launch."""

    errors: list[str] = []
    if config.native_sim.online_count > 0:
        binary = config.resolved_native_binary(repo_root)
        if not binary.is_file():
            errors.append(
                f"Missing native_sim online (U) binary: {binary}\n  Run: make build-native_sim"
            )
    if config.native_sim.queue_count > 0:
        queue_binary = config.resolved_queue_binary(repo_root)
        if not queue_binary.is_file():
            errors.append(
                f"Missing native_sim queue (UQ) binary: {queue_binary}\n"
                "  Run: make build-native_sim"
            )
    if config.renode.count > 0:
        artifacts = renode_artifact_paths(repo_root, config.renode.initial_firmware)
        missing = [
            artifacts[k] for k in ("mcuboot_hex", "app_signed_hex") if not artifacts[k].is_file()
        ]
        if missing:
            missing_list = ", ".join(str(p) for p in missing)
            errors.append(
                f"Missing Renode MCUboot artifacts: {missing_list}\n  Run: make build-renode"
            )
    if errors:
        raise FleetSimError("Prerequisites missing:\n" + "\n".join(errors))


@dataclass
class NativeSimNode:
    endpoint: str
    mode: str
    device: ZephyrDevice
    phase: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)
    is_down: bool = False

    def alive(self) -> bool:
        return self.device.process.poll() is None


@dataclass
class RenodeNode:
    endpoint: str
    index: int
    device: RenodeDevice
    watcher: threading.Thread
    phase: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)
    boot_count: int = 0
    registered: bool = False

    def alive(self) -> bool:
        return self.device.process.poll() is None


def sine_sensor_readings(elapsed_seconds: float, phase: float = 0.0) -> tuple[float, float]:
    """Return smooth sine-wave (temperature °C, humidity %RH) values."""

    angle = (2.0 * math.pi * elapsed_seconds / 600.0) + phase
    temp = round(20.0 + 4.0 * math.sin(angle), 2)
    humidity = round(50.0 + 10.0 * math.sin(angle + 1.0), 2)
    return temp, humidity


def send_native_telemetry(
    node: NativeSimNode,
    temp: float,
    humidity: float,
    *,
    log_fn: Callable[[str], None] = print,
) -> bool:
    """Write and LwM2M-Send temperature and humidity from a native_sim node."""

    with node.lock:
        if node.is_down or not node.alive():
            return False
        try:
            node.device.shell.command(ShellContract.write_float("3303/0/5700", temp), timeout=10.0)
            node.device.shell.command(
                ShellContract.write_float("3304/0/5700", humidity), timeout=10.0
            )
            node.device.shell.command(
                ShellContract.send("3303/0/5700", "3304/0/5700"), timeout=10.0
            )
        except HarnessError as exc:
            log_fn(f"[telemetry] {node.endpoint}: send failed: {exc}")
            return False
    return True


def send_renode_telemetry(
    node: RenodeNode,
    temp: float,
    humidity: float,
    *,
    log_fn: Callable[[str], None] = print,
) -> bool:
    """Write and LwM2M-Send temperature and humidity from a registered Renode node."""

    with node.lock:
        if not node.registered or not node.alive():
            return False
        try:
            node.device.uart.send_command(ShellContract.write_float("3303/0/5700", temp))
            node.device.uart.send_command(ShellContract.write_float("3304/0/5700", humidity))
            node.device.uart.send_command(ShellContract.send("3303/0/5700", "3304/0/5700"))
        except OSError as exc:
            log_fn(f"[telemetry] {node.endpoint}: UART send failed: {exc}")
            return False
    return True


def run_churn_cycle(
    nodes: list[NativeSimNode],
    *,
    count: int,
    down_seconds: float,
    stop_event: threading.Event,
    offset: int = 0,
    log_fn: Callable[[str], None] = print,
) -> int:
    """Take a rotating slice of alive native_sim nodes down, wait, and bring them back up."""

    alive_nodes = [n for n in nodes if n.alive()]
    if not alive_nodes or count <= 0:
        return offset

    batch_size = min(count, len(alive_nodes))
    selected = [alive_nodes[(offset + i) % len(alive_nodes)] for i in range(batch_size)]
    next_offset = (offset + batch_size) % len(alive_nodes)

    downed: list[NativeSimNode] = []
    for node in selected:
        if stop_event.is_set():
            break
        with node.lock:
            if not node.alive():
                continue
            try:
                node.device.shell.command(ShellContract.net_down(), timeout=10.0)
                node.is_down = True
                downed.append(node)
            except HarnessError as exc:
                log_fn(f"[churn] {node.endpoint}: net down failed: {exc}")

    if downed:
        names = ", ".join(n.endpoint for n in downed)
        log_fn(f"[churn] net down: {names} (for {down_seconds:.0f}s)")

    if stop_event.wait(down_seconds):
        return next_offset

    brought_up: list[str] = []
    for node in downed:
        if stop_event.is_set():
            break
        with node.lock:
            if not node.alive():
                node.is_down = False
                continue
            try:
                node.device.shell.command(ShellContract.net_up(), timeout=10.0)
                node.is_down = False
                brought_up.append(node.endpoint)
            except HarnessError as exc:
                log_fn(f"[churn] {node.endpoint}: net up failed: {exc}")

    if brought_up:
        log_fn(f"[churn] net up: {', '.join(brought_up)}")
    return next_offset


def run_queue_wakeup_step(
    node: NativeSimNode,
    *,
    telemetry: tuple[float, float] | None = None,
    log_fn: Callable[[str], None] = print,
) -> bool:
    """Send ``lwm2m update`` (and optional sensor reading) to a Queue Mode node."""

    with node.lock:
        if node.mode != "UQ" or node.is_down or not node.alive():
            return False
        try:
            node.device.shell.command(ShellContract.update(), timeout=10.0)
            if telemetry is not None:
                temp, humidity = telemetry
                node.device.shell.command(
                    ShellContract.write_float("3303/0/5700", temp), timeout=10.0
                )
                node.device.shell.command(
                    ShellContract.write_float("3304/0/5700", humidity), timeout=10.0
                )
                node.device.shell.command(
                    ShellContract.send("3303/0/5700", "3304/0/5700"), timeout=10.0
                )
        except HarnessError as exc:
            log_fn(f"[wakeup] {node.endpoint}: lwm2m update failed: {exc}")
            return False
    return True


class FleetRunner:
    """Lifecycle manager for native_sim and Renode devices."""

    def __init__(
        self,
        config: FleetSimConfig,
        *,
        repo_root: Path = REPO_ROOT,
        output: Callable[[str], None] = print,
    ) -> None:
        self.config = config
        self.repo_root = repo_root
        self._out = output
        self._stop_event = threading.Event()
        self.log_dir = config.resolved_log_dir(repo_root)
        self.run_dir: Path | None = None
        self.supervisor: ProcessSupervisor | None = None
        self.native_nodes: list[NativeSimNode] = []
        self.renode_nodes: list[RenodeNode] = []
        self._churn_thread: threading.Thread | None = None
        self._wakeup_thread: threading.Thread | None = None
        self._telemetry_thread: threading.Thread | None = None
        self._started_at: float = 0.0
        self._stopped = False

    def _make_log_writer(self, path: Path) -> RotatingLogWriter:
        return RotatingLogWriter(
            path,
            max_bytes=self.config.log_max_bytes,
            backup_count=self.config.log_backup_count,
        )

    def start(self) -> None:
        """Create run directory, start all configured devices, and launch background tasks."""

        validate_prerequisites(self.config, self.repo_root)
        self.run_dir = create_run_log_dir(self.log_dir)
        self.supervisor = ProcessSupervisor(
            self.run_dir,
            log_writer_factory=self._make_log_writer,
            max_output_queue=1024,
        )
        self._started_at = time.monotonic()
        self._print_banner()

        try:
            self._start_native_sim_nodes()
            self._start_renode_nodes()
            self._start_churn_thread()
            self._start_wakeup_thread()
            self._start_telemetry_thread()
        except BaseException:
            self.stop()
            raise

    def _print_banner(self) -> None:
        assert self.run_dir is not None
        latest_link = self.log_dir / "latest"
        self._out(f"flownexus fleet simulator targeting {self.config.server_uri}")
        self._out(f"  Run logs:    {self.run_dir}")
        self._out(f"  Latest link: {latest_link}")
        if self.config.renode.count > 0:
            artifacts = renode_artifact_paths(self.repo_root, self.config.renode.initial_firmware)
            self._out("  Renode FOTA signed binaries (upload in Fleet UI):")
            self._out(f"    v1.0.0: {artifacts['v1_signed_bin']}")
            self._out(f"    v2.0.0: {artifacts['v2_signed_bin']}")

    def _resolve_native_server_uri(self) -> str:
        """Resolve hostname to IPv4 because the Zephyr test client has no DNS resolver."""

        host = self.config.server_host
        try:
            resolved_ip = socket.gethostbyname(host)
        except OSError as exc:
            raise FleetSimError(f"Failed to resolve server host {host!r}: {exc}") from exc
        return f"{self.config.server_scheme}://{resolved_ip}:{self.config.server_port}"

    def _start_native_sim_nodes(self) -> None:
        assert self.supervisor is not None and self.run_dir is not None
        ns = self.config.native_sim
        specs: list[tuple[str, str, Path]] = []
        online_bin = self.config.resolved_native_binary(self.repo_root)
        queue_bin = self.config.resolved_queue_binary(self.repo_root)

        for i in range(1, ns.online_count + 1):
            specs.append((f"{ns.endpoint_prefix}-{i:02d}", "U", online_bin))
        for i in range(1, ns.queue_count + 1):
            specs.append((f"{ns.endpoint_prefix}-q{i:02d}", "UQ", queue_bin))

        if not specs:
            return

        native_server_uri = self._resolve_native_server_uri()

        for idx, (endpoint, mode, binary) in enumerate(specs):
            if self._stop_event.is_set():
                return
            process = self.supervisor.start(
                endpoint,
                [str(binary)],
                cwd=binary.parent,
                env=os.environ.copy(),
            )
            shell_log = self._make_log_writer(self.run_dir / f"{endpoint}-shell.log")
            device = attach_device(
                process,
                self.run_dir,
                timeout=30.0,
                shell_log_file=shell_log,
            )
            device.shell.command(
                ShellContract.start(
                    endpoint,
                    native_server_uri,
                    rng_skip=((idx * 16) % 1024) + 1,
                ),
                timeout=15.0,
            )
            self.native_nodes.append(
                NativeSimNode(endpoint=endpoint, mode=mode, device=device, phase=idx * 0.7)
            )
            self._out(f"  [native_sim/{mode}] started {endpoint}")
            if ns.stagger_seconds > 0 and idx + 1 < len(specs):
                if self._stop_event.wait(ns.stagger_seconds):
                    return

    def _start_renode_nodes(self) -> None:
        assert self.supervisor is not None and self.run_dir is not None
        rc = self.config.renode
        if rc.count <= 0:
            return

        artifacts = renode_artifact_paths(self.repo_root, rc.initial_firmware)
        runtime = self.config.effective_renode_runtime()
        upstream_host = self.config.effective_renode_upstream_host()
        tcp_forwards = self.config.effective_renode_tcp_ports()
        udp_forwards = (self.config.server_port,)
        renode_server_uri = (
            f"{self.config.server_scheme}://{RENODE_HOST_IP}:{self.config.server_port}"
        )

        for idx in range(1, rc.count + 1):
            if self._stop_event.is_set():
                return
            endpoint = f"{rc.endpoint_prefix}-{idx:02d}"
            uart_log_path = self.run_dir / f"{endpoint}-uart.log"
            device = RenodeDevice(
                self.supervisor,
                self.run_dir,
                mcuboot_hex=artifacts["mcuboot_hex"],
                app_signed_hex=artifacts["app_signed_hex"],
                runtime=runtime,
                tcp_forwards=tcp_forwards,
                udp_forwards=udp_forwards,
                name=endpoint,
                timeout=90.0,
                cleanup_stale=False,
                upstream_host=upstream_host,
                process_log_name=f"{endpoint}-renode",
                uart_log_path=uart_log_path,
                uart_log_file=self._make_log_writer(uart_log_path),
                stage_root=self.run_dir / ".renode-stage",
                max_uart_queue=1024,
            )
            node = RenodeNode(
                endpoint=endpoint,
                index=idx,
                device=device,
                watcher=threading.Thread(target=lambda: None, daemon=True),
                phase=idx * 1.1,
            )
            watcher = threading.Thread(
                target=self._watch_renode_uart,
                args=(node, renode_server_uri),
                name=f"renode-uart-{endpoint}",
                daemon=True,
            )
            node.watcher = watcher
            watcher.start()
            self.renode_nodes.append(node)
            self._out(
                f"  [renode/{rc.initial_firmware}] started {endpoint} "
                f"(container={device.container_name}, relay->{upstream_host or 'localhost'})"
            )

    def _watch_renode_uart(self, node: RenodeNode, renode_server_uri: str) -> None:
        """Auto-start LwM2M on initial boot and on every subsequent MCUboot FOTA reboot."""

        while not self._stop_event.is_set():
            line = node.device.uart.readline(timeout=0.2)
            if line is None:
                if not node.alive():
                    return
                continue
            if "Client initialized" in line:
                with node.lock:
                    node.registered = False
                    node.boot_count += 1
                    boot_count = node.boot_count
                if self._stop_event.wait(0.3):
                    return
                cmd = ShellContract.start(
                    node.endpoint,
                    renode_server_uri,
                    rng_skip=((node.index * 100 + boot_count * 16) % 1024) + 1,
                )
                try:
                    with node.lock:
                        node.device.uart.send_command(cmd)
                except OSError as exc:
                    self._out(f"  [{node.endpoint}] UART send failed on boot #{boot_count}: {exc}")
                    return
                label = "initial boot" if boot_count == 1 else f"reboot #{boot_count}"
                self._out(f"  [{node.endpoint}] {label} -> sent flownexus start")
            elif "MCUboot image confirmed" in line:
                self._out(f"  [{node.endpoint}] MCUboot image confirmed")
            elif "Registration complete" in line:
                with node.lock:
                    node.registered = True
                self._out(f"  [{node.endpoint}] LwM2M registration complete")

    def _start_churn_thread(self) -> None:
        churn = self.config.native_sim.churn
        if not churn.enabled or churn.count <= 0 or not self.native_nodes:
            return
        self._churn_thread = threading.Thread(
            target=self._churn_loop,
            name="fleet-sim-churn",
            daemon=True,
        )
        self._churn_thread.start()
        self._out(
            f"  [churn] enabled: {churn.count} node(s) down for {churn.down_seconds:.0f}s "
            f"every {churn.interval_seconds:.0f}s"
        )

    def _churn_loop(self) -> None:
        churn = self.config.native_sim.churn
        offset = 0
        # Wait one interval before the first churn cycle so initial registrations settle.
        if self._stop_event.wait(churn.interval_seconds):
            return
        while not self._stop_event.is_set():
            offset = run_churn_cycle(
                self.native_nodes,
                count=churn.count,
                down_seconds=churn.down_seconds,
                stop_event=self._stop_event,
                offset=offset,
                log_fn=self._out,
            )
            remaining = max(0.0, churn.interval_seconds - churn.down_seconds)
            if self._stop_event.wait(remaining):
                return

    def _start_wakeup_thread(self) -> None:
        period = self.config.native_sim.queue_wakeup_seconds
        uq_nodes = [n for n in self.native_nodes if n.mode == "UQ"]
        if period <= 0 or not uq_nodes:
            return
        self._wakeup_thread = threading.Thread(
            target=self._wakeup_loop,
            args=(uq_nodes, period),
            name="fleet-sim-queue-wakeup",
            daemon=True,
        )
        self._wakeup_thread.start()
        self._out(
            f"  [wakeup] enabled: {len(uq_nodes)} UQ node(s) waking every {period:.0f}s (staggered)"
        )

    def _wakeup_loop(self, uq_nodes: list[NativeSimNode], period: float) -> None:
        step = period / len(uq_nodes)
        # Wait one step after boot so initial 30s awake windows can settle into sleep first.
        if self._stop_event.wait(step):
            return
        idx = 0
        while not self._stop_event.is_set():
            node = uq_nodes[idx % len(uq_nodes)]
            telemetry = (
                sine_sensor_readings(time.monotonic() - self._started_at, node.phase)
                if self.config.telemetry_interval_seconds > 0
                else None
            )
            run_queue_wakeup_step(node, telemetry=telemetry, log_fn=self._out)
            idx += 1
            if self._stop_event.wait(step):
                return

    def _start_telemetry_thread(self) -> None:
        period = self.config.telemetry_interval_seconds
        targets: list[NativeSimNode | RenodeNode] = [
            *(n for n in self.native_nodes if n.mode == "U"),
            *self.renode_nodes,
        ]
        if period <= 0 or not targets:
            return
        self._telemetry_thread = threading.Thread(
            target=self._telemetry_loop,
            args=(targets, period),
            name="fleet-sim-telemetry",
            daemon=True,
        )
        self._telemetry_thread.start()
        self._out(
            f"  [telemetry] enabled: {len(targets)} online node(s) sending sine sensor data "
            f"every {period:.0f}s (staggered)"
        )

    def _telemetry_loop(self, targets: list[NativeSimNode | RenodeNode], period: float) -> None:
        step = period / len(targets)
        if self._stop_event.wait(min(5.0, step)):
            return
        idx = 0
        while not self._stop_event.is_set():
            node = targets[idx % len(targets)]
            temp, humidity = sine_sensor_readings(time.monotonic() - self._started_at, node.phase)
            if isinstance(node, NativeSimNode):
                send_native_telemetry(node, temp, humidity, log_fn=self._out)
            else:
                send_renode_telemetry(node, temp, humidity, log_fn=self._out)
            idx += 1
            if self._stop_event.wait(step):
                return

    def status_summary(self) -> str:
        """Return a concise one-line fleet status summary."""

        u_alive = sum(1 for n in self.native_nodes if n.mode == "U" and n.alive())
        u_total = sum(1 for n in self.native_nodes if n.mode == "U")
        uq_alive = sum(1 for n in self.native_nodes if n.mode == "UQ" and n.alive())
        uq_total = sum(1 for n in self.native_nodes if n.mode == "UQ")
        down_count = sum(1 for n in self.native_nodes if n.is_down)
        renode_alive = sum(1 for n in self.renode_nodes if n.alive())
        renode_total = len(self.renode_nodes)
        uptime = int(time.monotonic() - self._started_at) if self._started_at else 0

        parts = [
            f"uptime={uptime}s",
            f"native_sim(U)={u_alive}/{u_total}",
            f"native_sim(UQ)={uq_alive}/{uq_total}",
        ]
        if down_count:
            parts.append(f"churn_down={down_count}")
        if renode_total:
            parts.append(f"renode={renode_alive}/{renode_total}")
        return "[status] " + " | ".join(parts)

    def request_stop(self) -> None:
        """Signal the runner to exit its foreground loop and begin teardown."""

        self._stop_event.set()

    def stop(self) -> None:
        """Stop churn, close shells, remove Renode containers, and terminate all processes."""

        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()

        if self._churn_thread is not None:
            self._churn_thread.join(timeout=5.0)
        if self._wakeup_thread is not None:
            self._wakeup_thread.join(timeout=5.0)
        if self._telemetry_thread is not None:
            self._telemetry_thread.join(timeout=5.0)

        for node in self.native_nodes:
            try:
                node.device.shell.close()
            except OSError:
                pass

        for rnode in self.renode_nodes:
            try:
                rnode.device.close()
            except Exception as exc:
                self._out(f"  [{rnode.endpoint}] error during Renode cleanup: {exc}")
            rnode.watcher.join(timeout=3.0)

        if self.supervisor is not None:
            self.supervisor.stop_all()

    def run_forever(self) -> None:
        """Start the fleet, install signal handlers, and run until SIGINT/SIGTERM."""

        prev_handlers: dict[int, object] = {}
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, lambda _s, _f: self.request_stop())

        try:
            self.start()
            self._out("Fleet running (Press Ctrl+C to stop).")
            self._out(self.status_summary())
            while not self._stop_event.wait(self.config.status_interval_seconds):
                self._out(self.status_summary())
        finally:
            self._out("Stopping simulated fleet...")
            self.stop()
            for sig, handler in prev_handlers.items():
                signal.signal(sig, handler)  # type: ignore[arg-type]
            self._out("Simulated fleet stopped.")
