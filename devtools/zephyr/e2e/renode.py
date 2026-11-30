# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Docker-backed Renode runner for STM32H753ZI + MCUboot E2E tests."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path
from queue import Empty, Queue

from .harness import HarnessError, ManagedProcess, ProcessSupervisor, free_tcp_port

# Pinned to Renode v1.16.1.16973
RENODE_IMAGE = os.environ.get(
    "FLOWNEXUS_RENODE_IMAGE",
    "antmicro/renode@sha256:7905c3295be5b35a934ddb353e43e47e64c073b97da248d378b13c664b9fb061",
)
RENODE_HOST_IP = "192.0.2.2"
RENODE_DEVICE_IP = "192.0.2.1"

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

_TAP_SETUP_SCRIPT = """\
import fcntl, socket, struct, sys, time
tap, ip = sys.argv[1].encode(), sys.argv[2]
SIOCSIFADDR, SIOCSIFNETMASK, SIOCSIFFLAGS = 0x8916, 0x891C, 0x8914
IFF_UP, IFF_RUNNING = 0x1, 0x40
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
last_err = None
for _ in range(100):
    try:
        addr = struct.pack("16sH2s4s8s", tap, socket.AF_INET, b"\\x00\\x00",
                           socket.inet_aton(ip), b"\\x00" * 8)
        mask = struct.pack("16sH2s4s8s", tap, socket.AF_INET, b"\\x00\\x00",
                           socket.inet_aton("255.255.255.0"), b"\\x00" * 8)
        flags = struct.pack("16sH14s", tap, IFF_UP | IFF_RUNNING, b"\\x00" * 14)
        fcntl.ioctl(s.fileno(), SIOCSIFADDR, addr)
        fcntl.ioctl(s.fileno(), SIOCSIFNETMASK, mask)
        fcntl.ioctl(s.fileno(), SIOCSIFFLAGS, flags)
        print("TAP_READY", flush=True)
        sys.exit(0)
    except OSError as exc:
        last_err = exc
        time.sleep(0.1)
print(f"TAP_FAILED: {last_err}", flush=True)
sys.exit(1)
"""


class RenodeUart:
    """Line-oriented TCP UART client connected to Renode's ServerSocketTerminal."""

    def __init__(self, port: int, log_path: Path, timeout: float = 30.0) -> None:
        self._sock = self._connect(port, timeout)
        self._log_file = log_path.open("w", encoding="utf-8", errors="replace")
        self._lines: Queue[str] = Queue()
        self._stop = False
        self._thread = threading.Thread(target=self._reader, daemon=True)
        self._thread.start()

    @staticmethod
    def _connect(port: int, timeout: float) -> socket.socket:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                sock = socket.create_connection(("127.0.0.1", port), timeout=1.0)
                sock.settimeout(0.5)
                return sock
            except OSError:
                time.sleep(0.2)
        raise HarnessError(f"Timed out connecting to Renode UART on port {port}")

    def _reader(self) -> None:
        buf = ""
        while not self._stop:
            try:
                chunk = self._sock.recv(4096)
            except TimeoutError:
                continue
            except OSError:
                break
            if not chunk:
                break
            text = _ANSI_ESCAPE.sub("", chunk.decode("utf-8", errors="replace"))
            self._log_file.write(text)
            self._log_file.flush()
            buf += text
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                self._lines.put(line.rstrip("\r"))

    def wait_for(self, pattern: str, *, timeout: float = 60.0) -> re.Match[str]:
        compiled = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self._lines.get(timeout=min(0.2, deadline - time.monotonic()))
            except Empty:
                continue
            if match := compiled.search(line):
                return match
        raise HarnessError(f"Timed out waiting for Renode UART pattern {pattern!r}")

    def send_command(self, cmd: str) -> None:
        # Pace writes so Zephyr's 64-byte shell_uart RX ring buffer does not overflow.
        data = f"{cmd}\r\n".encode()
        for i in range(0, len(data), 16):
            self._sock.sendall(data[i : i + 16])
            time.sleep(0.02)

    def close(self) -> None:
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)
        self._log_file.close()


class RenodeDevice:
    """Emulated nucleo_h753zi running MCUboot + Zephyr inside antmicro/renode."""

    def __init__(
        self,
        supervisor: ProcessSupervisor,
        artifact_dir: Path,
        *,
        mcuboot_hex: Path,
        app_signed_hex: Path,
        runtime: str = "docker",
        name: str = "renode",
        timeout: float = 60.0,
    ) -> None:
        self.runtime = runtime
        run_id = uuid.uuid4().hex[:8]
        self.container_name = f"flownexus-{name}-{run_id}"
        self.uart_port = free_tcp_port()
        self.monitor_port = free_tcp_port()
        self.tap_name = f"tapfn{run_id[:5]}"

        self._cleanup_stale_containers(runtime)
        repo_root = Path(__file__).resolve().parents[3]
        self._stage_dir = repo_root / ".pytest_cache" / f"renode-stage-{run_id}"
        self._stage_files(mcuboot_hex, app_signed_hex)

        cmd = [
            runtime,
            "run",
            "--rm",
            "--name",
            self.container_name,
            "--user",
            "0",
            "--cap-add=NET_ADMIN",
            "--device=/dev/net/tun",
            "--network=host",
            "-v",
            f"{self._stage_dir}:/stage:ro",
            "--entrypoint",
            "sh",
            RENODE_IMAGE,
            "-c",
            (
                f"python3 /stage/setup_tap.py {self.tap_name} {RENODE_HOST_IP} & "
                f"exec renode --disable-xwt --port {self.monitor_port} /stage/run.resc"
            ),
        ]
        self.process: ManagedProcess = supervisor.start(
            name, cmd, cwd=artifact_dir, env=os.environ.copy()
        )
        try:
            self.uart = RenodeUart(
                self.uart_port, artifact_dir / f"{name}-uart.log", timeout=timeout
            )
            self._wait_for_tap(timeout=min(timeout, 20.0))
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _cleanup_stale_containers(runtime: str) -> None:
        """Remove stale Renode containers that would hold conflicting 192.0.2.2 TAP routes."""
        stale = subprocess.run(
            [runtime, "ps", "-aq", "--filter", "name=flownexus-renode"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.split()
        if stale:
            subprocess.run([runtime, "rm", "-f", *stale], capture_output=True, check=False)

    def _stage_files(self, mcuboot_hex: Path, app_signed_hex: Path) -> None:
        """Stage images and scripts under .pytest_cache so host Docker can bind-mount them."""
        self._stage_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(mcuboot_hex, self._stage_dir / "mcuboot.hex")
        shutil.copyfile(app_signed_hex, self._stage_dir / "app.signed.hex")
        (self._stage_dir / "setup_tap.py").write_text(_TAP_SETUP_SCRIPT, encoding="utf-8")
        resc = f"""\
mach create "nucleo"
machine LoadPlatformDescription @platforms/boards/nucleo_h753zi.repl
emulation CreateSwitch "switch"
emulation CreateTap "{self.tap_name}" "tap"
connector Connect sysbus.ethernet switch
connector Connect host.tap switch
emulation CreateServerSocketTerminal {self.uart_port} "uart" false
connector Connect sysbus.usart3 uart
macro reset
\"\"\"
    sysbus.cpu VectorTableOffset 0x08000000
\"\"\"
sysbus LoadHEX @/stage/mcuboot.hex
sysbus LoadHEX @/stage/app.signed.hex
runMacro $reset
start
"""
        (self._stage_dir / "run.resc").write_text(resc, encoding="utf-8")

    def _wait_for_tap(self, *, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining = max(0.01, deadline - time.monotonic())
            try:
                line = self.process.output.get(timeout=min(0.2, remaining))
            except Empty:
                if self.process.poll() is not None:
                    raise HarnessError(
                        f"Renode container {self.container_name} exited before TAP setup "
                        f"completed (status={self.process.poll()}); see {self.process.log_path}"
                    ) from None
                continue
            if "TAP_READY" in line:
                return
            if "TAP_FAILED" in line:
                raise HarnessError(
                    f"Renode TAP interface {self.tap_name} setup failed ({line}); "
                    f"see {self.process.log_path}"
                )
        raise HarnessError(
            f"Timed out waiting for Renode TAP interface {self.tap_name} (TAP_READY); "
            f"see {self.process.log_path}"
        )

    def monitor(self, command: str) -> None:
        """Send a single command to the Renode monitor socket (e.g. 'machine Reset')."""
        with socket.create_connection(("127.0.0.1", self.monitor_port), timeout=5.0) as sock:
            sock.settimeout(2.0)
            try:
                sock.recv(4096)
            except TimeoutError:
                pass
            sock.sendall(f"{command}\n".encode())
            time.sleep(0.3)

    def hard_reset(self) -> None:
        """Simulate a power-cut / hardware reset of the emulated MCU."""
        self.monitor("pause; machine Reset; sysbus.cpu VectorTableOffset 0x08000000; start")

    def close(self) -> None:
        if hasattr(self, "uart"):
            self.uart.close()
        subprocess.run(
            [self.runtime, "rm", "-f", self.container_name],
            capture_output=True,
            check=False,
        )
        shutil.rmtree(self._stage_dir, ignore_errors=True)
