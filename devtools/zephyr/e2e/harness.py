# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Process and protocol helpers for local Flownexus E2E tests.

The harness deliberately owns every process it starts.  It does not use
``pkill`` or a shared compose project, and each run gets a fresh database,
Valkey namespace, endpoint identity, and artifact directory.
"""

from __future__ import annotations

import json
import os
import re
import select
import signal
import socket
import subprocess
import threading
import time
import tty
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Any
from urllib.parse import quote

import requests


class HarnessError(RuntimeError):
    """Raised when a local E2E prerequisite or process fails."""


def free_tcp_port() -> int:
    """Return an unused TCP port.

    Ports are reserved only for discovery.  The caller must still handle a
    bind race when starting its process.
    """

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def free_udp_port() -> int:
    """Return an unused UDP port."""

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass(frozen=True)
class RunConfig:
    """Paths, ports, and bounded polling settings for one E2E run."""

    root: Path
    artifact_dir: Path
    endpoint: str
    django_port: int
    leshan_http_port: int
    leshan_coap_port: int
    valkey_port: int
    postgres_port: int
    leshan_coaps_port: int = 0
    timeout: float = 90.0
    poll_interval: float = 0.25
    retain_artifacts: bool = True

    @classmethod
    def create(cls, root: Path, artifact_root: Path | None = None) -> RunConfig:
        run_id = uuid.uuid4().hex[:12]
        artifact_dir = (artifact_root or root / "devtools/zephyr/e2e-artifacts") / run_id
        return cls(
            root=root,
            artifact_dir=artifact_dir,
            endpoint=f"urn:imei:e2e-{run_id}",
            django_port=free_tcp_port(),
            leshan_http_port=free_tcp_port(),
            leshan_coap_port=free_udp_port(),
            valkey_port=free_tcp_port(),
            postgres_port=free_tcp_port(),
            leshan_coaps_port=free_udp_port(),
        )


@dataclass
class ManagedProcess:
    """A subprocess and its retained output file."""

    name: str
    process: subprocess.Popen[bytes]
    log_path: Path
    output: Queue[str] = field(default_factory=Queue)

    def poll(self) -> int | None:
        return self.process.poll()

    def stop(self, timeout: float = 10.0) -> None:
        if self.process.poll() is not None:
            return
        try:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5)


class ProcessSupervisor:
    """Start, inspect, and stop only the processes owned by this run."""

    def __init__(
        self,
        artifact_dir: Path,
        *,
        log_writer_factory: Callable[[Path], Any] | None = None,
        max_output_queue: int = 0,
    ) -> None:
        self.artifact_dir = artifact_dir
        self._log_writer_factory = log_writer_factory
        self._max_output_queue = max_output_queue
        self.processes: list[ManagedProcess] = []

    def start(
        self,
        name: str,
        command: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
    ) -> ManagedProcess:
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.artifact_dir / f"{name}.log"
        process = subprocess.Popen(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        output: Queue[str] = Queue(maxsize=self._max_output_queue)
        managed = ManagedProcess(name, process, log_path, output=output)
        threading.Thread(
            target=self._capture_output,
            args=(managed, self._log_writer_factory, self._max_output_queue),
            daemon=True,
        ).start()
        self.processes.append(managed)
        return managed

    @staticmethod
    def _capture_output(
        managed: ManagedProcess,
        log_writer_factory: Callable[[Path], Any] | None = None,
        max_output_queue: int = 0,
    ) -> None:
        stdout = managed.process.stdout
        if stdout is None:
            return
        log_ctx = (
            log_writer_factory(managed.log_path)
            if log_writer_factory is not None
            else managed.log_path.open("w", encoding="utf-8", errors="replace")
        )
        with log_ctx as log_file:
            for raw_line in iter(stdout.readline, b""):
                line = raw_line.decode(errors="replace").rstrip("\r\n")
                log_file.write(f"{line}\n")
                log_file.flush()
                if max_output_queue > 0:
                    while True:
                        try:
                            managed.output.put_nowait(line)
                            break
                        except Full:
                            try:
                                managed.output.get_nowait()
                            except Empty:
                                break
                else:
                    managed.output.put(line)

    def stop_all(self) -> None:
        for process in reversed(self.processes):
            process.stop()


def wait_for_http(
    url: str, *, timeout: float, process: ManagedProcess | None = None
) -> requests.Response:
    """Poll an HTTP endpoint and fail early if its owner exits."""

    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise HarnessError(
                f"{process.name} exited with status {process.poll()}; see {process.log_path}"
            )
        try:
            response = requests.get(url, timeout=1)
            if response.ok:
                return response
            last_error = HarnessError(f"{url} returned HTTP {response.status_code}")
        except requests.RequestException as exc:
            last_error = exc
        time.sleep(0.2)
    raise HarnessError(f"Timed out waiting for {url}: {last_error}")


def poll_until(
    callback,
    predicate,
    *,
    timeout: float,
    interval: float = 0.25,
    description: str,
):
    """Poll ``callback`` until ``predicate`` accepts its value."""

    deadline = time.monotonic() + timeout
    value = None
    while time.monotonic() < deadline:
        value = callback()
        if predicate(value):
            return value
        time.sleep(interval)
    raise HarnessError(f"Timed out waiting for {description}; last value: {value!r}")


_SHELL_ERROR = re.compile(r"failed|no lwm2m context|wrong parameter count|command not found")
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PTY_ANNOUNCEMENT = r"connected to pseudotty: (/dev/pts/\d+)"
DEFAULT_PROMPT = "uart:~$ "


class LogStream:
    """Log lines a process writes to stdout, consumed in order."""

    def __init__(self, process: ManagedProcess) -> None:
        self.process = process

    def wait_for(self, pattern: str, *, timeout: float = 30.0) -> re.Match[str]:
        """Read until a line matches ``pattern`` or the process exits."""

        compiled = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                line = self.process.output.get(timeout=min(0.2, deadline - time.monotonic()))
            except Empty:
                if self.process.poll() is not None:
                    raise HarnessError(
                        f"{self.process.name} exited while waiting for {pattern!r}; "
                        f"see {self.process.log_path}"
                    ) from None
                continue
            if match := compiled.search(line):
                return match
        raise HarnessError(f"Timed out waiting for {self.process.name} log {pattern!r}")


class ZephyrShell:
    """Shell transport over the native_sim UART pseudo terminal.

    Logs stay on the process stdout, so the terminal carries only command
    echoes, responses, and prompts.
    """

    def __init__(
        self,
        pty_path: str,
        process: ManagedProcess,
        *,
        log_path: Path,
        prompt: str = DEFAULT_PROMPT,
        log_file: Any | None = None,
    ) -> None:
        self.process = process
        self.log_path = log_path
        self._log_file = log_file
        self._prompt = prompt
        self._fd = os.open(pty_path, os.O_RDWR | os.O_NOCTTY)
        tty.setraw(self._fd)
        self._buffer = ""
        self._changed = threading.Condition()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        log_ctx = (
            self._log_file
            if self._log_file is not None
            else self.log_path.open("w", encoding="utf-8", errors="replace")
        )
        with log_ctx as log_file:
            while True:
                try:
                    chunk = os.read(self._fd, 4096)
                except OSError:
                    return
                if not chunk:
                    return
                text = _ANSI_ESCAPE.sub("", chunk.decode(errors="replace")).replace("\r", "")
                log_file.write(text)
                log_file.flush()
                with self._changed:
                    self._buffer += text
                    self._changed.notify_all()

    def command(self, command: str, *, timeout: float = 10.0, check: bool = True) -> list[str]:
        """Run ``command`` and return its response lines without echo and prompt."""

        if self.process.poll() is not None:
            raise HarnessError(f"Zephyr exited before {command!r}; see {self.process.log_path}")
        with self._changed:
            self._buffer = ""
        os.write(self._fd, f"{command}\n".encode())

        deadline = time.monotonic() + timeout
        with self._changed:
            while (response := self._response(command)) is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HarnessError(
                        f"Timed out waiting for prompt after {command!r}: {self._buffer!r}"
                    )
                if self.process.poll() is not None:
                    raise HarnessError(
                        f"Zephyr exited while running {command!r}; see {self.process.log_path}"
                    )
                self._changed.wait(min(0.2, remaining))

        lines = [line.strip() for line in response.splitlines() if line.strip()]
        if check and any(_SHELL_ERROR.search(line) for line in lines):
            raise HarnessError(f"Zephyr command {command!r} failed: {lines!r}")
        return lines

    def _response(self, command: str) -> str | None:
        start = self._buffer.find(command) + len(command) if command else 0
        if command and start < len(command):
            return None
        end = self._buffer.find(self._prompt, start)
        return None if end < 0 else self._buffer[start:end]

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:
            pass


class UdpRelay:
    """Relay one UDP client to an upstream; ``rebind`` moves to a new source port.

    The upstream then sees the client at a new address, as after a NAT rebinding.
    ``content_types`` counts the DTLS record type of each client datagram since
    the last rebind (22: handshake, 23: application data, 25: data with a CID).
    ``largest_downlink`` is the size of the largest upstream datagram.
    """

    def __init__(self, upstream: tuple[str, int]) -> None:
        self._upstream = upstream
        self._listen = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._listen.bind(("127.0.0.1", 0))
        self.port = self._listen.getsockname()[1]
        self._out = self._new_upstream_socket()
        self._client: tuple[str, int] | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.content_types: Counter[int] = Counter()
        self.largest_downlink = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    @staticmethod
    def _new_upstream_socket() -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        return sock

    @property
    def source_port(self) -> int:
        return self._out.getsockname()[1]

    def rebind(self) -> tuple[int, int]:
        """Switch to a new upstream source port; return the old and new port."""
        with self._lock:
            old = self._out
            self._out = self._new_upstream_socket()
            self.content_types = Counter()
        old_port = old.getsockname()[1]
        old.close()
        return old_port, self.source_port

    def _count(self, data: bytes) -> None:
        if data:
            self.content_types[data[0]] += 1

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                out = self._out
            try:
                ready, _, _ = select.select([self._listen, out], [], [], 0.1)
            except OSError, ValueError:
                continue
            for sock in ready:
                try:
                    data, addr = sock.recvfrom(65535)
                except OSError:
                    continue
                with self._lock:
                    if sock is self._listen:
                        self._client = addr
                        self._count(data)
                        self._out.sendto(data, self._upstream)
                    elif sock is self._out and self._client is not None:
                        self.largest_downlink = max(self.largest_downlink, len(data))
                        self._listen.sendto(data, self._client)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._listen.close()
        self._out.close()


@dataclass
class ZephyrDevice:
    """A running native_sim binary: shell on its pty, logs on stdout."""

    process: ManagedProcess
    shell: ZephyrShell
    logs: LogStream


def start_zephyr(
    supervisor: ProcessSupervisor,
    config: RunConfig,
    *,
    binary: Path,
    arguments: Iterable[str] = (),
    environment: dict[str, str] | None = None,
    name: str = "zephyr",
) -> ZephyrDevice:
    """Launch one native_sim binary and attach to its shell terminal."""

    if not binary.is_file():
        raise HarnessError(f"Zephyr binary does not exist: {binary}")
    env = os.environ.copy()
    if environment:
        env.update(environment)
    process = supervisor.start(
        name,
        [str(binary), *(arg for arg in arguments if arg)],
        cwd=binary.parent,
        env=env,
    )
    return attach_device(process, config.artifact_dir, timeout=config.timeout)


def attach_device(
    process: ManagedProcess,
    artifact_dir: Path,
    *,
    timeout: float,
    shell_log_file: Any | None = None,
) -> ZephyrDevice:
    """Open the shell pty announced on stdout and wait for the client to boot."""

    logs = LogStream(process)
    pty_path = logs.wait_for(_PTY_ANNOUNCEMENT, timeout=timeout).group(1)
    shell = ZephyrShell(
        pty_path,
        process,
        log_path=artifact_dir / f"{process.name}-shell.log",
        log_file=shell_log_file,
    )
    logs.wait_for(r"Client initialized", timeout=timeout)
    shell.command("", timeout=timeout)
    return ZephyrDevice(process, shell, logs)


class ShellContract:
    """Zephyr shell commands that drive the Flownexus client."""

    @staticmethod
    def start(endpoint: str, server: str, *, rng_skip: int | None = None) -> str:
        cmd = f"flownexus start {endpoint} {server}"
        if rng_skip is not None:
            cmd = f"{cmd} {rng_skip}"
        return cmd

    @staticmethod
    def write_float(path: str, value: float) -> str:
        return f"lwm2m write {path} -f {value}"

    @staticmethod
    def write_int(path: str, value: int, bits: int = 32) -> str:
        return f"lwm2m write {path} -s{bits} {value}"

    @staticmethod
    def write_uint(path: str, value: int, bits: int = 8) -> str:
        return f"lwm2m write {path} -u{bits} {value}"

    @staticmethod
    def send(*paths: str) -> str:
        return f"lwm2m send {' '.join(paths)}"

    @staticmethod
    def update() -> str:
        return "lwm2m update"

    @staticmethod
    def pause() -> str:
        return "lwm2m pause"

    @staticmethod
    def resume() -> str:
        return "lwm2m resume"

    @staticmethod
    def stop() -> str:
        return "lwm2m stop"

    @staticmethod
    def write_string(path: str, value: str) -> str:
        return f"lwm2m write {path} -s {value}"

    @staticmethod
    def fota_state(state: int) -> str:
        return f"flownexus fota state {state}"

    @staticmethod
    def fota_report(state: int, result: int) -> str:
        return f"flownexus fota report {state} {result}"

    @staticmethod
    def fota_mode(mode: str) -> str:
        return f"flownexus fota mode {mode}"

    @staticmethod
    def net_down() -> str:
        return "flownexus net down"

    @staticmethod
    def net_up() -> str:
        return "flownexus net up"


@dataclass
class DjangoApi:
    """Client of the public device API (/api/v1/) for one endpoint.

    Firmware updates are not part of /api/v1/ yet, so they use the internal
    ingest routes with the admin account.
    """

    base_url: str
    endpoint: str
    api_token: str = ""
    auth: tuple[str, str] = ("admin", "admin")
    _session: requests.Session = field(init=False, repr=False)
    _internal: requests.Session = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {self.api_token}"
        self._internal = requests.Session()
        self._internal.auth = self.auth

    def _url(self, suffix: str = "") -> str:
        return f"{self.base_url}/api/v1/endpoints/{quote(self.endpoint, safe=':')}/{suffix}"

    def _get(self, url: str, params: dict | None = None):
        response = self._session.get(url, params=params, timeout=2)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def _all_pages(self, suffix: str) -> list[dict]:
        rows: list[dict] = []
        url: str | None = self._url(suffix)
        params: dict | None = {"limit": 1000}
        while url:
            page = self._get(url, params)
            if page is None:
                return []
            rows.extend(page["results"])
            url, params = page["next"], None
        return rows

    def _post(self, action: str, payload: dict) -> dict:
        response = self._session.post(self._url(action), json=payload, timeout=2)
        response.raise_for_status()
        return response.json()

    def endpoint_data(self) -> dict:
        return self._get(self._url()) or {}

    def values(self) -> list[dict]:
        return self._get(self._url("values/")) or []

    def resources(self, path: str | None = None) -> list[dict]:
        """Return the newest 1000 stored values, newest first."""
        page = self._get(self._url("history/"), {"limit": 1000, "path": path})
        return page["results"] if page else []

    def events(self) -> list[dict]:
        return sorted(self._all_pages("events/"), key=lambda row: row["id"])

    def operations(self) -> list[dict]:
        return sorted(self._all_pages("operations/"), key=lambda row: row["id"])

    def operation(self, operation_id: int) -> dict:
        return self._get(self._url(f"operations/{operation_id}/")) or {}

    def write(self, path: str, value: object) -> dict:
        return self._post("write", {"path": path, "value": value})

    def execute(self, path: str) -> dict:
        return self._post("execute", {"path": path})

    def observations(self) -> list[dict]:
        return self._all_pages("observations/")

    def observe(self, path: str) -> dict:
        return self._post("observations/", {"path": path})

    def cancel_observation(self, observation_id: int) -> None:
        response = self._session.delete(self._url(f"observations/{observation_id}/"), timeout=10)
        response.raise_for_status()

    def _firmware_url(self) -> str:
        endpoint = quote(self.endpoint, safe=":")
        return f"{self.base_url}/flownexus/ingest/endpoints/{endpoint}/firmware/"

    def create_firmware_update(self, version: str, binary: bytes) -> dict:
        response = self._internal.post(
            self._firmware_url(),
            data={"version": version},
            files={"binary": (f"{version}.bin", binary)},
            timeout=5,
        )
        response.raise_for_status()
        return response.json()

    def firmware_updates(self) -> list[dict]:
        response = self._internal.get(self._firmware_url(), timeout=2)
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return response.json()


def resource_value(resource: dict) -> object:
    """Return the value field of a /api/v1/ resource value."""

    return resource.get("value")


def resource_at(resources: Iterable[dict], path: str) -> dict | None:
    return next((row for row in resources if row.get("path") == path), None)


def named_operation(operations: Iterable[dict], operation_id: int) -> dict | None:
    return next((row for row in operations if row.get("id") == operation_id), None)


def matching_resource(resources: Iterable[dict], path: str, value: object) -> bool:
    return any(
        resource.get("path") == path and resource_value(resource) == value for resource in resources
    )


def write_run_metadata(config: RunConfig) -> None:
    config.artifact_dir.mkdir(parents=True, exist_ok=True)
    (config.artifact_dir / "run.json").write_text(
        json.dumps(
            {
                "endpoint": config.endpoint,
                "ports": {
                    "django": config.django_port,
                    "leshan_http": config.leshan_http_port,
                    "leshan_coap": config.leshan_coap_port,
                    "leshan_coaps": config.leshan_coaps_port,
                    "valkey": config.valkey_port,
                    "postgres": config.postgres_port,
                },
            },
            indent=2,
        )
        + "\n"
    )
