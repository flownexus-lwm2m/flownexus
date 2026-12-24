#!/usr/bin/env python3
#
# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0
#

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
COMPOSE_FILE = ROOT_DIR / "server/compose.yml"
OBS_COMPOSE_FILE = ROOT_DIR / "server/compose.observability.yml"
CORE_LWM2M_MODELS_DIR = ROOT_DIR / "server/lwm2m-models"
MERGE_MODELS_SCRIPT = ROOT_DIR / "deploy/ansible/roles/stack/files/merge-lwm2m-models.sh"
SCENARIO_DIR = ROOT_DIR / "devtools/mock/scenarios"
SIM_CONFIG = ROOT_DIR / "devtools/mock/config.yaml"
DEFAULT_TIMESCALEDB_IMAGE = (
    "docker.io/timescale/timescaledb:2.32.3-pg17"
    "@sha256:5e9d87b4a007faff6d15c1c9cef8dfecdb7a178a5dcc5cc01aac942504c97764"
)

processes = []
log_handles = []
valkey_started = False
observability_started = False
observability_log_dir: Path | None = None
customer_models_dir: Path | None = None
media_dir: Path | None = None
timescaledb_container: str | None = None
container_runtime: str | None = None
compose_cmd: list[str] | None = None


def detect_container_runtime() -> str:
    configured = os.environ.get("CONTAINER_RUNTIME", "").strip()
    if configured:
        return configured
    for candidate in ("podman", "docker"):
        if shutil.which(candidate) is None:
            continue
        if subprocess.run([candidate, "info"], capture_output=True, check=False).returncode == 0:
            return candidate
    sys.exit("No working container runtime found (podman or docker)")


def compose_command(runtime: str) -> list[str]:
    if runtime == "podman" and shutil.which("podman-compose"):
        return ["podman-compose"]
    return [runtime, "compose"]


def resolve_customer_apps(raw_paths: list[str]) -> list[Path]:
    apps = []
    for raw in raw_paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_dir():
            sys.exit(f"Customer app directory not found: {raw}")
        apps.append(path)
    return apps


def uv_app_args(customer_apps: list[Path]) -> list[str]:
    args = []
    for app in customer_apps:
        args.extend(["--with-editable", str(app)])
    return args


def prepare_customer_models(customer_apps: list[Path], scenario_name: str, temp_dir: Path) -> Path:
    dest = temp_dir / f"flownexus_mock_models_{scenario_name}"
    sources = [str(CORE_LWM2M_MODELS_DIR), *(str(app / "lwm2m-models") for app in customer_apps)]
    result = subprocess.run(
        [str(MERGE_MODELS_SCRIPT), str(dest), *sources],
        cwd=ROOT_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.exit(result.stderr.strip() or "Merging customer app LwM2M models failed")
    return dest


def free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_env(pg_port: int):
    env = os.environ.copy()
    env["POSTGRES_HOST"] = "127.0.0.1"
    env["POSTGRES_PORT"] = str(pg_port)
    env["POSTGRES_DB"] = "flownexus"
    env["POSTGRES_USER"] = "flownexus"
    env["POSTGRES_PASSWORD"] = "flownexus"
    env["LESHAN_URI"] = "http://localhost:8081"
    env.setdefault("FLOWNEXUS_ALLOW_PLAINTEXT_COAP", "true")
    env.setdefault("FLOWNEXUS_LESHAN_TOKEN", "dev-leshan-token")
    env["PYTHONPATH"] = str(ROOT_DIR / "server/django")
    env["PYTHONUNBUFFERED"] = "1"
    return env


def load_scenario(scenario_name):
    scenario_path = SCENARIO_DIR / f"{scenario_name}.yaml"
    if not scenario_path.exists():
        sys.exit(f"Scenario not found: {scenario_path}")

    with scenario_path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle) or {}


def create_sim_config(scenario, temp_dir):
    """Create a temporary simulation config based on scenario settings."""
    devices = scenario.get("devices", {})
    # Explicit endpoints are seeded by load_scenario and must not be overwritten by
    # registrations/telemetry. Scenarios can still opt in with simulated_count.
    simulated_count = devices.get("simulated_count")
    if simulated_count is None:
        simulated_count = 0 if scenario.get("endpoints") else devices.get("count", 5)
    config = {
        "type": "mock",
        "url": "http://localhost:8000/flownexus/ingest",
        "device_count": int(simulated_count),
        "interval": devices.get("interval", 2.0),
        "duration": 0,
        "run": True,
        "enable_leshan_api": True,
    }

    config_path = temp_dir / "mock_sim_config.yaml"
    with open(config_path, "w") as f:
        yaml.dump(config, f)

    return config_path


def run_command(command, env, description, cwd=ROOT_DIR, quiet=False):
    stdout = subprocess.DEVNULL if quiet else None
    stderr = subprocess.DEVNULL if quiet else None
    result = subprocess.run(command, cwd=cwd, env=env, stdout=stdout, stderr=stderr)
    if result.returncode != 0:
        sys.exit(f"{description} failed")


def start_process(command, env, description, cwd=ROOT_DIR, quiet=False, log_path=None):
    if log_path is not None:
        handle = open(log_path, "a", encoding="utf-8", buffering=1)
        log_handles.append(handle)
        stdout = handle
        stderr = subprocess.STDOUT
    else:
        stdout = subprocess.DEVNULL if quiet else None
        stderr = subprocess.DEVNULL if quiet else None
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        preexec_fn=os.setsid,
        stdout=stdout,
        stderr=stderr,
    )
    processes.append((description, process))
    return process


def start_timescaledb(runtime: str, scenario_name: str, pg_port: int, fresh: bool, quiet: bool):
    global timescaledb_container, container_runtime
    container_runtime = runtime
    container = f"flownexus-mock-timescaledb-{scenario_name}"
    image = os.environ.get("TIMESCALEDB_IMAGE", DEFAULT_TIMESCALEDB_IMAGE)

    subprocess.run(
        [runtime, "rm", "-f", container],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    storage_args = (
        ["--tmpfs", "/var/lib/postgresql/data:rw,noexec,nosuid,size=512m"]
        if fresh
        else ["-v", f"flownexus-mock-pgdata-{scenario_name}:/var/lib/postgresql/data"]
    )
    cmd = [
        runtime,
        "run",
        "-d",
        "--name",
        container,
        "--shm-size=256m",
        *storage_args,
        "-p",
        f"127.0.0.1:{pg_port}:5432",
        "-e",
        "POSTGRES_DB=flownexus",
        "-e",
        "POSTGRES_USER=flownexus",
        "-e",
        "POSTGRES_PASSWORD=flownexus",
        "-e",
        "NO_TS_TUNE=1",
        "-e",
        "TIMESCALEDB_TELEMETRY=off",
        image,
        "postgres",
        "-c",
        "shared_buffers=128MB",
        "-c",
        "effective_cache_size=512MB",
        "-c",
        "work_mem=4MB",
        "-c",
        "maintenance_work_mem=64MB",
        "-c",
        "max_connections=30",
        "-c",
        "timescaledb.max_background_workers=2",
        "-c",
        "timescaledb.telemetry_level=off",
    ]
    run_command(cmd, os.environ.copy(), "TimescaleDB startup", quiet=quiet)
    timescaledb_container = container

    print("Waiting for TimescaleDB...")
    for _ in range(60):
        ready = subprocess.run(
            [
                runtime,
                "exec",
                container,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "flownexus",
                "-d",
                "flownexus",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if ready.returncode == 0:
            try:
                with socket.create_connection(("127.0.0.1", pg_port), timeout=1):
                    print("TimescaleDB is ready!")
                    return container
            except OSError:
                pass
        time.sleep(0.5)

    sys.exit("TimescaleDB did not become ready in time")


def shutdown(signum=None, frame=None):
    del signum, frame
    print("\nShutting down mock environment...")

    for _, process in processes:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass

    time.sleep(1)

    for _, process in processes:
        if process.poll() is None:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except ProcessLookupError:
                pass

    for handle in log_handles:
        try:
            handle.close()
        except OSError:
            pass

    if observability_started and compose_cmd:
        obs_env = os.environ.copy()
        if observability_log_dir is not None:
            obs_env["OBSERVABILITY_LOG_DIR"] = str(observability_log_dir)
        subprocess.run(
            [*compose_cmd, "-f", str(OBS_COMPOSE_FILE), "down"],
            cwd=ROOT_DIR,
            env=obs_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    if valkey_started and compose_cmd:
        subprocess.run(
            [*compose_cmd, "-f", str(COMPOSE_FILE), "stop", "valkey"],
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    for temp_path in (customer_models_dir, media_dir):
        if temp_path is not None:
            shutil.rmtree(temp_path, ignore_errors=True)

    if timescaledb_container and container_runtime:
        subprocess.run(
            [container_runtime, "stop", "-t", "10", timescaledb_container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.run(
            [container_runtime, "rm", "-f", timescaledb_container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    sys.exit(0)


def setup_database(env, scenario_name, quiet, app_args):
    print("\n--- Setting up TimescaleDB database ---")
    run_command(
        ["uv", "run", "--no-dev", *app_args, "python", "server/django/manage.py", "migrate"],
        env,
        "Database migration",
        quiet=quiet,
    )
    run_command(
        [
            "uv",
            "run",
            "--no-dev",
            *app_args,
            "python",
            "server/django/manage.py",
            "sync_lwm2m_models",
        ],
        env,
        "Resource type load",
        quiet=quiet,
    )
    run_command(
        [
            "uv",
            "run",
            "--no-dev",
            *app_args,
            "python",
            "server/django/manage.py",
            "load_scenario",
            "--config",
            scenario_name,
        ],
        env,
        "Scenario load",
        quiet=quiet,
    )
    print("Database setup complete.")


def _http_status(url: str, timeout: float = 1.0) -> int | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code
    except urllib.error.URLError, TimeoutError, OSError:
        return None


def wait_for_django():
    print("Waiting for Django...")
    for _ in range(30):
        status = _http_status("http://localhost:8000/healthz", timeout=1)
        if status is not None and status < 500:
            print("Django is ready!")
            return
        time.sleep(1)

    sys.exit("Django did not become ready in time")


def print_login_info(scenario_name, scenario):
    users = scenario.get("users", [])
    if len(users) > 1:
        print("\nTest Users:")
        for user in users:
            username = user["username"]
            password = user["password"]
            if user.get("is_superuser"):
                role = "Global superuser"
            else:
                memberships = user.get("sites", [])
                parts = []
                for site in memberships:
                    part = f"{site.get('role', 'VIEWER')} - {site['name']}"
                    if site.get("fleet_access") is False:
                        part += " (no fleet access)"
                    parts.append(part)
                role = "; ".join(parts) if parts else "No site"
            print(f"  {username} / {password} ({role})")
    else:
        admin_user = users[0] if users else {"username": "admin", "password": "admin"}
        print(f"\nDefault Login: {admin_user['username']} / {admin_user['password']}")


def wait_for_victorialogs():
    print("Waiting for VictoriaLogs (ops + audit)...")
    urls = ("http://127.0.0.1:9428/ops/health", "http://127.0.0.1:9429/audit/health")
    for _ in range(30):
        if all(_http_status(url, timeout=1) == 200 for url in urls):
            print("VictoriaLogs is ready!")
            return
        time.sleep(1)

    sys.exit("VictoriaLogs did not become ready in time")


def main():
    global valkey_started, observability_started, observability_log_dir
    global customer_models_dir, media_dir, compose_cmd

    parser = argparse.ArgumentParser(description="Run the flownexus mock environment")
    parser.add_argument("--scenario", default="default", help="Scenario config name")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Run TimescaleDB on tmpfs and keep media files in a temporary directory",
    )
    parser.add_argument(
        "--no-observability",
        dest="observability",
        action="store_false",
        help="Skip starting local VictoriaLogs (ops + audit) and Vector",
    )
    parser.set_defaults(observability=True)
    parser.add_argument(
        "--customer-app",
        action="append",
        default=[],
        metavar="PATH",
        help="Install a customer app checkout in editable mode (repeatable)",
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="Reload uvicorn on code changes (default with --customer-app)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Show subprocess output")
    args = parser.parse_args()

    scenario = load_scenario(args.scenario)
    customer_apps = resolve_customer_apps(args.customer_app)
    app_args = uv_app_args(customer_apps)
    use_reload = args.reload or bool(customer_apps)

    temp_dir = Path(tempfile.gettempdir())
    sim_config = create_sim_config(scenario, temp_dir)
    pg_port = int(os.environ.get("MOCK_POSTGRES_PORT", "0")) or free_tcp_port()
    runtime = detect_container_runtime()
    compose_cmd = compose_command(runtime)
    env = build_env(pg_port)
    if customer_apps:
        customer_models_dir = prepare_customer_models(customer_apps, args.scenario, temp_dir)
        env["FLOWNEXUS_LWM2M_MODELS_DIR"] = str(customer_models_dir)
    if args.fresh and "MEDIA_ROOT" not in env:
        media_dir = Path(tempfile.mkdtemp(prefix="flownexus_mock_media_"))
        env["MEDIA_ROOT"] = str(media_dir)
    quiet = not args.verbose

    django_log_path = None
    celery_log_path = None
    if args.observability:
        observability_log_dir = temp_dir / f"flownexus_mock_logs_{args.scenario}"
        observability_log_dir.mkdir(parents=True, exist_ok=True)
        django_log_path = observability_log_dir / "django.jsonl"
        celery_log_path = observability_log_dir / "celery.jsonl"
        if args.fresh:
            for log_file in (django_log_path, celery_log_path):
                log_file.write_text("", encoding="utf-8")

    print("\n--- Starting TimescaleDB ---")
    db_mode = "tmpfs (fresh)" if args.fresh else f"volume flownexus-mock-pgdata-{args.scenario}"
    print(f"Database: 127.0.0.1:{pg_port}/flownexus ({db_mode})")
    start_timescaledb(runtime, args.scenario, pg_port, args.fresh, quiet)
    setup_database(env, args.scenario, quiet, app_args)

    print("\n--- Starting Valkey ---")
    run_command(
        [*compose_cmd, "-f", str(COMPOSE_FILE), "up", "-d", "valkey"],
        os.environ.copy(),
        "Valkey startup",
        quiet=quiet,
    )
    valkey_started = True
    time.sleep(2)

    if args.observability and observability_log_dir is not None:
        print("--- Starting VictoriaLogs & Vector ---")
        obs_env = os.environ.copy()
        obs_env["OBSERVABILITY_LOG_DIR"] = str(observability_log_dir)
        run_command(
            [*compose_cmd, "-f", str(OBS_COMPOSE_FILE), "up", "-d"],
            obs_env,
            "Observability stack startup",
            quiet=quiet,
        )
        observability_started = True
        wait_for_victorialogs()

    print("--- Starting Django ---")
    uvicorn_cmd = [
        "uv",
        "run",
        "--no-dev",
        *app_args,
        "uvicorn",
        "core.asgi:application",
        "--app-dir",
        "server/django",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--timeout-graceful-shutdown",
        "2",
    ]
    if use_reload:
        uvicorn_cmd.extend(["--reload", "--reload-dir", "server/django"])
        for app in customer_apps:
            uvicorn_cmd.extend(["--reload-dir", str(app)])
    else:
        uvicorn_cmd.extend(["--workers", "2"])
    start_process(
        uvicorn_cmd,
        env,
        "Django",
        quiet=quiet,
        log_path=django_log_path,
    )
    wait_for_django()

    print("--- Starting Celery ---")
    start_process(
        [
            "uv",
            "run",
            "--no-dev",
            *app_args,
            "celery",
            "-A",
            "core",
            "-q",
            "worker",
            "-P",
            "gevent",
            "-c",
            "10",
        ],
        env,
        "Celery",
        cwd=ROOT_DIR / "server/django",
        quiet=quiet,
        log_path=celery_log_path,
    )
    start_process(
        [
            "uv",
            "run",
            "--no-dev",
            *app_args,
            "celery",
            "-A",
            "core",
            "-q",
            "beat",
            "-s",
            str(temp_dir / f"celerybeat-schedule-{args.scenario}"),
        ],
        env,
        "Celery beat",
        cwd=ROOT_DIR / "server/django",
        quiet=quiet,
        log_path=celery_log_path,
    )

    print("--- Starting Simulation ---")
    start_process(
        [
            "uv",
            "run",
            "--group",
            "mock",
            "python",
            "devtools/mock/run.py",
            "--config",
            str(sim_config),
        ],
        env,
        "Simulation",
        quiet=False,
    )

    print("\n" + "=" * 60)
    print("Mock Environment is UP!")
    print(f"Scenario: {args.scenario}")
    print("Dashboard: http://localhost:8000")
    if args.observability:
        print("Ops Logs UI:   http://127.0.0.1:9428/ops/select/vmui/")
        print("Audit Logs UI: http://127.0.0.1:9429/audit/select/vmui/")
    print(f"Database: postgresql://flownexus@127.0.0.1:{pg_port}/flownexus ({db_mode})")
    print("=" * 60)
    print_login_info(args.scenario, scenario)
    print("\nPress Ctrl+C to stop everything.")

    while True:
        time.sleep(1)
        for description, process in processes:
            if process.poll() is not None:
                print(f"{description} exited with code {process.returncode}")
                shutdown()


if __name__ == "__main__":
    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    main()
