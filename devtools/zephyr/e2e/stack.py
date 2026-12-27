# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Local service stack used by the Zephyr E2E scenarios."""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import time
from pathlib import Path

from .harness import (
    HarnessError,
    ManagedProcess,
    ProcessSupervisor,
    RunConfig,
    free_tcp_port,
    free_udp_port,
    wait_for_http,
)

DEFAULT_TIMESCALEDB_IMAGE = (
    "docker.io/timescale/timescaledb:2.32.3-pg17"
    "@sha256:5e9d87b4a007faff6d15c1c9cef8dfecdb7a178a5dcc5cc01aac942504c97764"
)
# Committed test-only PKI (devtools/test-pki), relative to the repository root.
TEST_PKI_SERVER_DIR = "devtools/test-pki/server"
DEFAULT_NGINX_IMAGE = (
    "docker.io/library/nginx:1.26"
    "@sha256:41b194461e4bae16f9b25d68b0976ed4735b89ca625c89aad88e1c1c3b7e8860"
)
FW_HOST = "localhost"
VALKEY_IMAGE = (
    "docker.io/valkey/valkey:9.2-alpine"
    "@sha256:ae04a5023e8dcdcf6aee74542ca38e1e55769bad888e7b2fb99c232b6a63b21a"
)


class LocalStack:
    """Run TimescaleDB, Django, Celery, Valkey, and the Leshan image in isolation."""

    def __init__(
        self,
        config: RunConfig,
        *,
        firmware_base_url: str | None = None,
        coap_bind_host: str = "127.0.0.1",
        queue_mode_awake_seconds: int | None = None,
    ) -> None:
        self.config = config
        self.supervisor = ProcessSupervisor(config.artifact_dir)
        run_suffix = config.endpoint.rsplit("-", 1)[-1]
        self._timescaledb_container = f"flownexus-e2e-timescaledb-{run_suffix}"
        self._valkey_container = f"flownexus-e2e-valkey-{run_suffix}"
        self._leshan_container = f"flownexus-e2e-leshan-{run_suffix}"
        self._containers = (
            self._timescaledb_container,
            self._valkey_container,
            self._leshan_container,
        )
        self._processes: dict[str, ManagedProcess] = {}
        self._runtime: str | None = None
        self.postgres_password = secrets.token_hex(16)
        self.media_path = config.artifact_dir / "media"
        self._firmware_base_url = firmware_base_url
        self._coap_bind_host = coap_bind_host
        self._queue_mode_awake_seconds = queue_mode_awake_seconds
        self.leshan_token = os.environ.get(
            "FLOWNEXUS_LESHAN_TOKEN", ""
        ).strip() or secrets.token_hex(24)

    @property
    def runtime(self) -> str | None:
        return self._runtime

    @property
    def db_dsn(self) -> str:
        return (
            f"postgresql://flownexus:{self.postgres_password}"
            f"@127.0.0.1:{self.config.postgres_port}/flownexus"
        )

    @property
    def django_url(self) -> str:
        return f"http://127.0.0.1:{self.config.django_port}"

    @property
    def firmware_base_url(self) -> str:
        return self._firmware_base_url or self.django_url

    @property
    def ingest_url(self) -> str:
        return f"{self.django_url}/flownexus/ingest"

    @property
    def leshan_url(self) -> str:
        return f"http://127.0.0.1:{self.config.leshan_http_port}"

    @property
    def valkey_url(self) -> str:
        return f"redis://127.0.0.1:{self.config.valkey_port}/0"

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "DJANGO_SETTINGS_MODULE": "core.settings",
                "POSTGRES_HOST": "127.0.0.1",
                "POSTGRES_PORT": str(self.config.postgres_port),
                "POSTGRES_DB": "flownexus",
                "POSTGRES_USER": "flownexus",
                "POSTGRES_PASSWORD": self.postgres_password,
                "MEDIA_ROOT": str(self.media_path),
                "FIRMWARE_BASE_URL": self.firmware_base_url,
                "DJANGO_ALLOWED_HOSTS": (
                    "127.0.0.1,localhost,192.0.2.2,host.docker.internal,host.containers.internal"
                ),
                "CELERY_BROKER_URL": self.valkey_url,
                "CELERY_RESULT_BACKEND": self.valkey_url,
                "LESHAN_URI": self.leshan_url,
                "FLOWNEXUS_LESHAN_TOKEN": self.leshan_token,
                "PYTHONUNBUFFERED": "1",
            }
        )
        if self._queue_mode_awake_seconds is not None:
            env["FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS"] = str(self._queue_mode_awake_seconds)
        return env

    def run_django_python(self, code: str, env: dict[str, str] | None = None) -> str:
        """Execute a Python snippet inside Django manage.py shell."""
        return self._run_management("shell", "-c", code, env=env)

    def _run_management(self, *arguments: str, env: dict[str, str] | None = None) -> str:
        """Run a Django management command and return its stdout."""
        command = ["uv", "run", "--no-sync", "--no-dev", "python", "manage.py", *arguments]
        log_path = self.config.artifact_dir / f"management-{arguments[0]}.log"
        result = subprocess.run(
            command,
            cwd=self.config.root / "server/django",
            env={**self._env(), **(env or {})},
            capture_output=True,
            text=True,
            check=False,
        )
        with log_path.open("a") as log_file:
            log_file.write(f"$ {' '.join(command)}\n{result.stdout}{result.stderr}")
        if result.returncode:
            raise HarnessError(f"Django command failed ({arguments[0]}); see {log_path}")
        return result.stdout

    def provision_api(self, *endpoints: str) -> str:
        """Assign the endpoints to the site e2e and return a read+write API token.

        /api/v1/ shows only endpoints of the token's site, and Django creates
        endpoints without a site on registration, so they are created first.
        """
        assign = (
            "import os\n"
            "from sensordata.models import Endpoint, Site\n"
            "site, _ = Site.objects.get_or_create(name='e2e')\n"
            "for name in os.environ['E2E_ENDPOINTS'].split():\n"
            "    Endpoint.objects.update_or_create(endpoint=name, defaults={'site': site})\n"
        )
        self._run_management("shell", "-c", assign, env={"E2E_ENDPOINTS": " ".join(endpoints)})
        token = self._run_management(
            "create_api_token", "--site", "e2e", "--name", "e2e", "--scope", "read+write"
        )
        return token.strip().splitlines()[-1]

    def _require_command(self, command: str) -> None:
        if shutil.which(command) is None:
            raise HarnessError(f"Required command is missing: {command}")

    def _select_runtime(self) -> tuple[str, str]:
        """Return the first working runtime that has the Leshan image, and the image.

        Hosts can run podman and docker side by side with separate image
        stores, so the runtime that built the image must also run it.
        """

        image = os.environ.get("FLOWNEXUS_LESHAN_IMAGE", "localhost/flownexus-leshan:latest")
        runtimes = []
        for command in ("podman", "docker"):
            if shutil.which(command) is None:
                continue
            if subprocess.run([command, "info"], capture_output=True, check=False).returncode:
                continue
            runtimes.append(command)
            inspect = [command, "image", "inspect", image]
            if subprocess.run(inspect, capture_output=True, check=False).returncode == 0:
                return command, image
        if not runtimes:
            raise HarnessError("No working container runtime (podman or docker)")
        raise HarnessError(
            f"Leshan image {image} is missing in {', '.join(runtimes)}; "
            "build it with make leshan-image"
        )

    def _host_gateway(self) -> tuple[str, str]:
        if self._runtime == "docker":
            return "host.docker.internal:host-gateway", "host.docker.internal"
        return "host.containers.internal:host-gateway", "host.containers.internal"

    def _wait_tcp(self, host: str, port: int, process: ManagedProcess, description: str) -> None:
        deadline = time.monotonic() + self.config.timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise HarnessError(
                    f"{description} exited with {process.poll()}; see {process.log_path}"
                )
            try:
                with socket.create_connection((host, port), timeout=1):
                    return
            except OSError:
                time.sleep(0.2)
        raise HarnessError(f"Timed out waiting for {description}; see {process.log_path}")

    def start(self) -> None:
        """Start the stack and clean partial startup on any failure."""

        try:
            self._start()
        except BaseException:
            self.stop()
            raise

    def start_leshan(self, data_sender_port: int) -> None:
        """Start only Leshan (local JAR if FLOWNEXUS_LESHAN_JAR is set, else container)."""

        try:
            self.config.artifact_dir.mkdir(parents=True, exist_ok=True)
            jar = os.environ.get("FLOWNEXUS_LESHAN_JAR", "").strip()
            if jar:
                self._start_leshan_jar(Path(jar), data_sender_port)
            else:
                self._runtime, image = self._select_runtime()
                self._start_leshan(image, data_sender_port)
        except BaseException:
            self.stop()
            raise

    def _start(self) -> None:
        """Initialize and start all services, failing on the first bad owner."""

        self._require_command("uv")
        self._runtime, leshan_image = self._select_runtime()
        self.config.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.media_path.mkdir(parents=True, exist_ok=True)

        timescaledb_image = os.environ.get("FLOWNEXUS_TIMESCALEDB_IMAGE", DEFAULT_TIMESCALEDB_IMAGE)
        timescaledb = self.supervisor.start(
            "timescaledb",
            [
                self._runtime,
                "run",
                "--rm",
                "--name",
                self._timescaledb_container,
                "--shm-size=256m",
                "--tmpfs",
                "/var/lib/postgresql/data:rw,noexec,nosuid,size=512m",
                "-p",
                f"127.0.0.1:{self.config.postgres_port}:5432",
                "-e",
                "POSTGRES_DB=flownexus",
                "-e",
                "POSTGRES_USER=flownexus",
                "-e",
                f"POSTGRES_PASSWORD={self.postgres_password}",
                "-e",
                "NO_TS_TUNE=1",
                "-e",
                "TIMESCALEDB_TELEMETRY=off",
                timescaledb_image,
                "postgres",
                "-c",
                "shared_buffers=128MB",
                "-c",
                "max_connections=30",
                "-c",
                "fsync=off",
                "-c",
                "synchronous_commit=off",
                "-c",
                "full_page_writes=off",
                "-c",
                "timescaledb.max_background_workers=2",
                "-c",
                "timescaledb.telemetry_level=off",
            ],
            cwd=self.config.root,
            env=self._env(),
        )
        self._processes["timescaledb"] = timescaledb
        self._wait_timescaledb(timescaledb)

        valkey = self.supervisor.start(
            "valkey",
            [
                self._runtime,
                "run",
                "--rm",
                "--name",
                self._valkey_container,
                "-p",
                f"127.0.0.1:{self.config.valkey_port}:6379",
                VALKEY_IMAGE,
                "valkey-server",
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            cwd=self.config.root,
            env=self._env(),
        )
        self._processes["valkey"] = valkey
        self._wait_tcp("127.0.0.1", self.config.valkey_port, valkey, "Valkey")

        self._run_management("migrate", "--noinput")
        self._run_management("loaddata", "db_initial_data.json")
        self._run_management("sync_lwm2m_models")

        django = self.supervisor.start(
            "django",
            [
                "uv",
                "run",
                "--no-sync",
                "--no-dev",
                "uvicorn",
                "core.asgi:application",
                "--host",
                "0.0.0.0",
                "--port",
                str(self.config.django_port),
                "--workers",
                "1",
                "--no-access-log",
                "--log-config",
                "core/uvicorn_log_config.json",
            ],
            cwd=self.config.root / "server/django",
            env=self._env(),
        )
        self._processes["django"] = django
        wait_for_http(f"{self.django_url}/healthz", timeout=self.config.timeout, process=django)

        celery = self.supervisor.start(
            "celery",
            [
                "uv",
                "run",
                "--no-sync",
                "--no-dev",
                "celery",
                "-A",
                "core",
                "-q",
                "worker",
                "--pool=solo",
                "--hostname",
                f"e2e-{self.config.endpoint.rsplit('-', 1)[-1]}@%h",
            ],
            cwd=self.config.root / "server/django",
            env=self._env(),
        )
        self._processes["celery"] = celery
        # A Celery worker does not expose HTTP readiness.  Its process must
        # stay alive through a short broker round trip before tests proceed.
        self._wait_celery(celery)
        self._start_leshan(leshan_image, self.config.django_port)

    def _start_leshan(self, image: str, data_sender_port: int) -> None:
        add_host, host_alias = self._host_gateway()
        leshan_cmd = [
            self._runtime,
            "run",
            "--rm",
            "--name",
            self._leshan_container,
            "--add-host",
            add_host,
            "-e",
            f"DATA_SENDER_URI=http://{host_alias}:{data_sender_port}",
            "-e",
            f"FLOWNEXUS_LESHAN_TOKEN={self.leshan_token}",
            "-e",
            "FLOWNEXUS_ALLOW_PLAINTEXT_COAP=true",
            "-v",
            f"{self.config.root / TEST_PKI_SERVER_DIR}:/etc/flownexus/pki:ro,z",
        ]
        if self._queue_mode_awake_seconds is not None:
            leshan_cmd.extend(
                ["-e", f"FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS={self._queue_mode_awake_seconds}"]
            )
        leshan_cmd.extend(
            [
                "-p",
                f"127.0.0.1:{self.config.leshan_http_port}:8080",
                "-p",
                f"{self._coap_bind_host}:{self.config.leshan_coap_port}:5683/udp",
                *(
                    ["-p", f"{self._coap_bind_host}:{self.config.leshan_coaps_port}:5684/udp"]
                    if self.config.leshan_coaps_port
                    else []
                ),
                image,
            ]
        )
        leshan = self.supervisor.start(
            "leshan",
            leshan_cmd,
            cwd=self.config.root,
            env=self._env(),
        )
        self._processes["leshan"] = leshan
        wait_for_http(f"{self.leshan_url}/health", timeout=self.config.timeout, process=leshan)

    def _start_leshan_jar(self, jar: Path, data_sender_port: int) -> None:
        self._require_command("java")
        jar_path = jar if jar.is_absolute() else self.config.root / jar
        if not jar_path.is_file():
            raise HarnessError(
                f"FLOWNEXUS_LESHAN_JAR does not exist: {jar_path} "
                "(build with cd server/leshan && mvn -B package)"
            )
        coaps_port = self.config.leshan_coaps_port or free_udp_port()
        env = self._env()
        env.update(
            {
                "DATA_SENDER_URI": f"http://127.0.0.1:{data_sender_port}",
                "FLOWNEXUS_LESHAN_TOKEN": self.leshan_token,
                "FLOWNEXUS_ALLOW_PLAINTEXT_COAP": "true",
                "FLOWNEXUS_PKI_DIR": str(self.config.root / TEST_PKI_SERVER_DIR),
                "FLOWNEXUS_LWM2M_BUILTIN_MODELS_DIR": str(
                    self.config.root / "contract/lwm2m-models"
                ),
                "FLOWNEXUS_HTTP_PORT": str(self.config.leshan_http_port),
                "FLOWNEXUS_COAP_PORT": str(self.config.leshan_coap_port),
                "FLOWNEXUS_COAPS_PORT": str(coaps_port),
            }
        )
        if self._queue_mode_awake_seconds is not None:
            env["FLOWNEXUS_QUEUE_MODE_AWAKE_SECONDS"] = str(self._queue_mode_awake_seconds)
        leshan = self.supervisor.start(
            "leshan",
            ["java", "-jar", str(jar_path)],
            cwd=self.config.root,
            env=env,
        )
        self._processes["leshan"] = leshan
        wait_for_http(f"{self.leshan_url}/health", timeout=self.config.timeout, process=leshan)

    def _wait_timescaledb(self, process: ManagedProcess) -> None:
        deadline = time.monotonic() + self.config.timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise HarnessError(
                    f"TimescaleDB exited with {process.poll()}; see {process.log_path}"
                )
            ready = subprocess.run(
                [
                    self._runtime,
                    "exec",
                    self._timescaledb_container,
                    "pg_isready",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "flownexus",
                    "-d",
                    "flownexus",
                ],
                capture_output=True,
                check=False,
            )
            if ready.returncode == 0:
                try:
                    with socket.create_connection(
                        ("127.0.0.1", self.config.postgres_port), timeout=1
                    ):
                        return
                except OSError:
                    pass
            time.sleep(0.25)
        raise HarnessError(f"Timed out waiting for TimescaleDB; see {process.log_path}")

    def _wait_celery(self, process: ManagedProcess) -> None:
        deadline = time.monotonic() + self.config.timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise HarnessError(f"Celery exited with {process.poll()}; see {process.log_path}")
            result = subprocess.run(
                [
                    "uv",
                    "run",
                    "--no-sync",
                    "--no-dev",
                    "celery",
                    "-A",
                    "core",
                    "inspect",
                    "ping",
                    "--timeout=1",
                ],
                cwd=self.config.root / "server/django",
                env=self._env(),
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode == 0 and "pong" in result.stdout:
                return
            time.sleep(0.5)
        raise HarnessError(f"Timed out waiting for Celery worker; see {process.log_path}")

    def stop(self) -> None:
        """Stop owned processes and remove only this run's containers."""

        self.supervisor.stop_all()
        if self._runtime is not None:
            for container in self._containers:
                subprocess.run(
                    [self._runtime, "stop", "-t", "2", container],
                    capture_output=True,
                    check=False,
                )
        self._processes.clear()


class FirmwareMtlsHost:
    """nginx rendered from the Ansible template, serving the firmware host with mTLS.

    It serves ``web_root`` (Django's MEDIA_ROOT) on ``https://localhost:<port>``
    with the server certificate of the test PKI and requires a device certificate.
    """

    def __init__(self, config: RunConfig, web_root: Path, runtime: str | None = None) -> None:
        self.config = config
        self.web_root = web_root
        self.port = free_tcp_port()
        self.runtime = runtime
        self.container = f"flownexus-e2e-fw-{config.endpoint.rsplit('-', 1)[-1]}"
        self.supervisor = ProcessSupervisor(config.artifact_dir)

    @property
    def base_url(self) -> str:
        return f"https://{FW_HOST}:{self.port}"

    def _render(self, conf: Path) -> None:
        subprocess.run(
            [
                "uv",
                "run",
                "--only-group",
                "deploy",
                "ansible-playbook",
                "-i",
                "localhost,",
                "-e",
                f"output={conf}",
                "-e",
                "flownexus_dashboard_host=dashboard.e2e.test",
                "-e",
                f"flownexus_fw_host={FW_HOST}",
                "-e",
                "flownexus_tls_cert_dir=/etc/nginx/tls",
                "-e",
                "flownexus_pki_dir=/etc/nginx/test-pki",
                "tests/render-nginx.yml",
            ],
            cwd=self.config.root / "deploy/ansible",
            check=True,
            capture_output=True,
        )

    def start(self) -> None:
        runtime = self.runtime or ("podman" if shutil.which("podman") else "docker")
        self.runtime = runtime
        conf_dir = self.config.artifact_dir / "nginx"
        pki = conf_dir / "test-pki"
        tls = conf_dir / "tls"
        pki.mkdir(parents=True, exist_ok=True)
        tls.mkdir(exist_ok=True)
        self._render(conf_dir / "default.conf")
        server = self.config.root / TEST_PKI_SERVER_DIR
        for name in ("ca-root.pem", "fw-chain.pem", "fw.key"):
            shutil.copyfile(server / name, pki / name)
        # The dashboard block of the template needs a certificate too.
        shutil.copyfile(server / "fw-chain.pem", tls / "fullchain.pem")
        shutil.copyfile(server / "fw.key", tls / "privkey.pem")
        for key in (pki / "fw.key", tls / "privkey.pem"):
            key.chmod(0o644)  # public test keys; nginx workers run as another uid
        process = self.supervisor.start(
            "nginx-fw",
            [
                runtime,
                "run",
                "--rm",
                "--name",
                self.container,
                "-p",
                f"127.0.0.1:{self.port}:443",
                "-v",
                f"{conf_dir / 'default.conf'}:/etc/nginx/conf.d/default.conf:ro,z",
                "-v",
                f"{pki}:/etc/nginx/test-pki:ro,z",
                "-v",
                f"{tls}:/etc/nginx/tls:ro,z",
                "-v",
                f"{self.web_root}:/var/www/flownexus/binaries:ro,z",
                os.environ.get("NGINX_IMAGE", DEFAULT_NGINX_IMAGE),
            ],
            cwd=self.config.root,
            env=os.environ.copy(),
        )
        deadline = time.monotonic() + self.config.timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise HarnessError(f"nginx exited early; see {process.log_path}")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=1):
                    return
            except OSError:
                time.sleep(self.config.poll_interval)
        raise HarnessError("nginx firmware host did not start")

    def stop(self) -> None:
        self.supervisor.stop_all()
        if self.runtime is not None:
            subprocess.run(
                [self.runtime, "stop", "-t", "2", self.container], capture_output=True, check=False
            )
