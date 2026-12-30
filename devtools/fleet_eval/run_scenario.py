# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Run an fn_fleetsim scenario against local FlowNexus with isolated ground truth."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
import yaml

from devtools.fleet_eval.compare import load_ground_truth

EVAL_DIR = Path(__file__).resolve().parent
FLOWNEXUS_ROOT = EVAL_DIR.parents[1]
DEFAULT_FLEETSIM_DIR = FLOWNEXUS_ROOT.parent / "fn_fleetsim"
DEFAULT_SCENARIOS_DIR = DEFAULT_FLEETSIM_DIR / "examples" / "scenarios"

SCENARIO_DEFAULT_DURATIONS: dict[str, str] = {
    "sensor_drift": "210s",
}
DEFAULT_DURATION = "150s"


def resolve_scenario_path(scenario_arg: str, scenarios_dir: Path = DEFAULT_SCENARIOS_DIR) -> Path:
    """Resolve a scenario YAML path or short name (e.g. 'blackout')."""
    candidate = Path(scenario_arg)
    if candidate.is_file():
        return candidate.resolve()
    named = scenarios_dir / (
        scenario_arg if scenario_arg.endswith((".yaml", ".yml")) else f"{scenario_arg}.yaml"
    )
    if named.is_file():
        return named.resolve()
    raise FileNotFoundError(
        f"Scenario not found: {scenario_arg!r} (checked {candidate} and {named})"
    )


def resolve_fleetsim_binary(
    explicit: Path | None = None, fleetsim_dir: Path = DEFAULT_FLEETSIM_DIR
) -> Path:
    """Locate the compiled fn_fleetsim binary."""
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"fn_fleetsim binary not found: {explicit}")
        return explicit.resolve()
    for rel in ("target/release/fn_fleetsim", "target/debug/fn_fleetsim"):
        candidate = fleetsim_dir / rel
        if candidate.is_file():
            return candidate.resolve()
    on_path = shutil.which("fn_fleetsim")
    if on_path:
        return Path(on_path)
    raise FileNotFoundError(
        f"fn_fleetsim binary not found under {fleetsim_dir}/target/{{release,debug}} or PATH. "
        "Build it with `cargo build` in ../fn_fleetsim."
    )


def resolve_scenario_log_dir(scenario_path: Path) -> Path:
    """Resolve the scenario YAML's ``log_dir`` relative to the YAML file's parent directory."""
    raw_log_dir = "logs"
    for line in scenario_path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*log_dir\s*:\s*(.+?)\s*(?:#.*)?$", line)
        if match:
            raw_log_dir = match.group(1).strip().strip("\"'")
            break
    candidate = Path(raw_log_dir)
    if candidate.is_absolute():
        return candidate
    return (scenario_path.parent / candidate).resolve()


def resolve_scenario_control_addr(scenario_path: Path) -> str:
    """Resolve the scenario YAML's ``control_addr`` (default: 127.0.0.1:9100)."""
    for line in scenario_path.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*control_addr\s*:\s*(.+?)\s*(?:#.*)?$", line)
        if match:
            return match.group(1).strip().strip("\"'")
    return "127.0.0.1:9100"


def scenario_expects_faults(scenario_path: Path) -> bool:
    """Return True when the scenario YAML defines at least one entry in ``faults``."""
    try:
        data = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"Failed to parse scenario YAML {scenario_path}: {exc}") from exc
    if not isinstance(data, dict):
        return False
    faults = data.get("faults")
    return isinstance(faults, list) and len(faults) > 0


def fetch_simulation_endpoints(
    fleetsim_bin: Path, control_addr: str, *, wait_timeout: float = 30.0
) -> set[str]:
    """Query ``fn_fleetsim status --json`` for the endpoint names owned by this run."""
    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        proc = subprocess.run(
            [str(fleetsim_bin), "status", "--control", control_addr, "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError:
                payload = {}
            details = payload.get("endpoint_details")
            if isinstance(details, list) and details:
                names = {
                    str(item["endpoint"])
                    for item in details
                    if isinstance(item, dict) and item.get("endpoint")
                }
                if names:
                    return names
        time.sleep(0.5)
    raise RuntimeError(
        f"Timed out querying fn_fleetsim status at {control_addr} for simulation endpoints."
    )


def default_duration_for(scenario_name: str) -> str:
    """Return the default run duration for a scenario."""
    return SCENARIO_DEFAULT_DURATIONS.get(scenario_name, DEFAULT_DURATION)


def make_neutral_run_id() -> str:
    """Generate an opaque run_id that leaks no scenario name to Agent-B."""
    timestamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return f"run-{timestamp}-{uuid.uuid4().hex[:6]}"


def _fetch_all_pages(
    session: requests.Session, url: str, params: dict[str, Any] | None = None
) -> list[dict[str, Any]] | dict[str, Any]:
    rows: list[dict[str, Any]] = []
    next_url: str | None = url
    query: dict[str, Any] | None = {"limit": 1000, **(params or {})}
    try:
        while next_url:
            resp = session.get(next_url, params=query, timeout=10)
            if not resp.ok:
                return {"error": f"HTTP {resp.status_code}", "detail": resp.text[:500]}
            payload = resp.json()
            if isinstance(payload, list):
                rows.extend(payload)
                break
            rows.extend(payload.get("results", []))
            next_url, query = payload.get("next"), None
    except requests.RequestException as exc:
        return {"error": str(exc)}
    return rows


def _fetch_json(session: requests.Session, url: str) -> Any:
    try:
        resp = session.get(url, timeout=10)
        if not resp.ok:
            return {"error": f"HTTP {resp.status_code}", "detail": resp.text[:500]}
        return resp.json()
    except requests.RequestException as exc:
        return {"error": str(exc)}


def export_flownexus_snapshot(
    base_url: str,
    api_token: str,
    *,
    window_start: str | None = None,
    window_end: str | None = None,
) -> dict[str, Any]:
    """Export read-only FlowNexus /api/v1/ data visible to Agent-B."""
    session = requests.Session()
    session.headers["Authorization"] = f"Bearer {api_token}"
    base = base_url.rstrip("/")

    time_params: dict[str, Any] = {}
    if window_start:
        time_params["from"] = window_start
    if window_end:
        time_params["to"] = window_end

    firmware_resp = _fetch_json(session, f"{base}/api/v1/firmware/")
    endpoints_resp = _fetch_all_pages(session, f"{base}/api/v1/endpoints/")
    if isinstance(endpoints_resp, dict) and "error" in endpoints_resp:
        return {
            "exported_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "flownexus_url": base,
            "window": {"from": window_start, "to": window_end},
            "firmware": firmware_resp,
            "endpoints_error": endpoints_resp,
            "endpoint_count": 0,
            "endpoints": {},
        }

    assert isinstance(endpoints_resp, list)
    details: dict[str, Any] = {}
    for ep in endpoints_resp:
        name = ep.get("name") or ep.get("endpoint")
        if not name:
            continue
        encoded = quote(str(name), safe=":")
        details[str(name)] = {
            "endpoint": ep,
            "values": _fetch_json(session, f"{base}/api/v1/endpoints/{encoded}/values/"),
            "history": _fetch_all_pages(
                session, f"{base}/api/v1/endpoints/{encoded}/history/", time_params
            ),
            "events": _fetch_all_pages(
                session, f"{base}/api/v1/endpoints/{encoded}/events/", time_params
            ),
            "operations": _fetch_all_pages(
                session, f"{base}/api/v1/endpoints/{encoded}/operations/"
            ),
            "observations": _fetch_all_pages(
                session, f"{base}/api/v1/endpoints/{encoded}/observations/"
            ),
            "updates": _fetch_all_pages(session, f"{base}/api/v1/endpoints/{encoded}/updates/"),
        }

    return {
        "exported_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "flownexus_url": base,
        "window": {"from": window_start, "to": window_end},
        "firmware": firmware_resp,
        "endpoint_count": len(details),
        "endpoints": details,
    }


def _ensure_firmware_version(session: requests.Session, base: str, version: str) -> None:
    """Reuse an existing firmware version or upload a virtual-slot image cleanly."""
    encoded_ver = quote(version, safe="")
    existing = session.get(f"{base}/api/v1/firmware/{encoded_ver}/", timeout=10)
    if existing.status_code == 200:
        return
    if existing.status_code != 404:
        raise RuntimeError(
            f"Unexpected response checking firmware {version!r}: "
            f"HTTP {existing.status_code} {existing.text[:200]}"
        )

    fw_bytes = f"FW:{version}\n".encode()
    upload = session.post(
        f"{base}/api/v1/firmware/",
        data={"version": version},
        files={"file": (f"fw-{version}.bin", fw_bytes, "application/octet-stream")},
        timeout=10,
    )
    if upload.status_code not in (200, 201):
        raise RuntimeError(
            f"Failed to upload firmware {version!r}: HTTP {upload.status_code} {upload.text[:200]}"
        )


def _trigger_fota_for_registered(
    base_url: str,
    api_token: str,
    version: str,
    *,
    sim_endpoints: set[str],
    wait_timeout: float = 60.0,
    poll_interval: float = 1.0,
    session: requests.Session | None = None,
) -> int:
    """Upload a virtual-slot firmware image and trigger FOTA ONLY on this run's endpoints.

    Waits until all ``sim_endpoints`` are registered (or ``wait_timeout`` expires), then
    triggers FOTA on every registered simulation endpoint.
    """
    if not sim_endpoints:
        raise RuntimeError("Refusing to trigger FOTA without simulation endpoint names.")

    if session is None:
        session = requests.Session()
        session.headers["Authorization"] = f"Bearer {api_token}"
    base = base_url.rstrip("/")

    _ensure_firmware_version(session, base, version)

    deadline = time.monotonic() + wait_timeout
    registered: set[str] = set()
    while True:
        endpoints = _fetch_all_pages(session, f"{base}/api/v1/endpoints/")
        if isinstance(endpoints, list):
            registered = {
                str(ep["name"])
                for ep in endpoints
                if ep.get("registered") is True
                and ep.get("name")
                and str(ep["name"]) in sim_endpoints
            }
            if registered >= sim_endpoints:
                break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    missing = sorted(sim_endpoints - registered)
    if missing:
        print(
            f"Warning: timed out waiting for all simulation endpoints to register "
            f"({len(registered)}/{len(sim_endpoints)} registered; missing: {', '.join(missing)}).",
            file=sys.stderr,
        )

    triggered = 0
    for ep_name in sorted(registered):
        encoded = quote(ep_name, safe=":")
        resp = session.post(
            f"{base}/api/v1/endpoints/{encoded}/updates/",
            json={"version": version},
            timeout=10,
        )
        if resp.ok:
            triggered += 1
        else:
            print(
                f"Warning: FOTA update trigger failed for {ep_name}: "
                f"HTTP {resp.status_code} {resp.text[:200]}",
                file=sys.stderr,
            )
    return triggered


def _prepare_output_dirs(output_dir: Path) -> tuple[Path, Path]:
    agent_dir = output_dir / "agent_visible"
    gt_dir = output_dir / "ground_truth"
    agent_dir.mkdir(parents=True, exist_ok=True)
    gt_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(gt_dir, 0o700)
    return agent_dir, gt_dir


def _reset_fresh_db() -> None:
    if os.environ.get("AGENT_SANDBOX_ACTIVE") == "1":
        raise RuntimeError(
            "--fresh-db requires host Podman/Docker and cannot run inside AGENT_SANDBOX_ACTIVE=1."
        )
    runtime = os.environ.get("CONTAINER_RUNTIME", "podman")
    compose_cmd = ["podman-compose"] if runtime == "podman" else [runtime, "compose"]
    subprocess.run(
        [*compose_cmd, "-f", "server/compose.yml", "down", "-v"],
        cwd=FLOWNEXUS_ROOT,
        check=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run an fn_fleetsim evaluation scenario and isolate ground truth."
    )
    parser.add_argument(
        "--scenario",
        required=True,
        help="Scenario YAML path or name (baseline, blackout, sensor_drift, faulty_firmware).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--attach",
        action="store_true",
        default=True,
        help="Attach to an already-running local FlowNexus stack (default).",
    )
    mode.add_argument(
        "--fresh-db",
        action="store_true",
        help="Reset compose stack volumes via compose down -v (host Podman/Docker only).",
    )
    parser.add_argument(
        "--duration",
        default=None,
        help=(
            "Run duration passed to fn_fleetsim run --duration "
            "(default: 210s for sensor_drift, 150s otherwise)."
        ),
    )
    parser.add_argument(
        "--fota-version",
        default=None,
        help="Trigger FOTA to this version via FlowNexus /api/v1/ (default: 2.0.0 for "
        "faulty_firmware).",
    )
    parser.add_argument(
        "--flownexus-url",
        default="http://127.0.0.1:8000",
        help="Local FlowNexus HTTP base URL (default: http://127.0.0.1:8000).",
    )
    parser.add_argument(
        "--coap-url",
        default="coap://127.0.0.1:5683",
        help="Local FlowNexus Leshan CoAP URL (default: coap://127.0.0.1:5683).",
    )
    parser.add_argument(
        "--api-token",
        default=os.environ.get("FLOWNEXUS_API_TOKEN", ""),
        help="FlowNexus /api/v1/ Bearer token (or set FLOWNEXUS_API_TOKEN).",
    )
    parser.add_argument(
        "--fn-fleetsim-bin",
        type=Path,
        default=None,
        help="Explicit path to the fn_fleetsim binary.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Output directory (default: /tmp/flownexus-fleet-eval/<neutral-run-id>).",
    )
    parser.add_argument(
        "--allow-no-faults",
        action="store_true",
        help="Allow scenarios with configured faults to finish with 0 active ground-truth faults.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print resolved paths and neutral run layout without running fn_fleetsim.",
    )
    args = parser.parse_args(argv)

    scenario_path = resolve_scenario_path(args.scenario)
    scenario_name = scenario_path.stem
    duration = args.duration or default_duration_for(scenario_name)
    fota_version = args.fota_version or ("2.0.0" if scenario_name == "faulty_firmware" else None)
    run_id = make_neutral_run_id()
    log_dir = resolve_scenario_log_dir(scenario_path)
    output_dir = (
        args.output_dir.resolve()
        if args.output_dir is not None
        else Path(f"/tmp/flownexus-fleet-eval/{run_id}")
    )

    if args.dry_run:
        print(f"Run ID:     {run_id}")
        print(f"Scenario:   {scenario_path} (stored only in ground_truth/)")
        print(f"Duration:   {duration}")
        print(f"Log dir:    {log_dir}")
        if fota_version:
            print(f"FOTA:       trigger version {fota_version}")
        print(f"Output dir: {output_dir}")
        print(f"  agent_visible/: {output_dir / 'agent_visible'}")
        print(f"  ground_truth/:  {output_dir / 'ground_truth'} (mode 0700)")
        return 0

    fleetsim_bin = resolve_fleetsim_binary(args.fn_fleetsim_bin)
    if args.fresh_db:
        _reset_fresh_db()

    agent_dir, gt_dir = _prepare_output_dirs(output_dir)
    shutil.copy2(EVAL_DIR / "agent_b_prompt.md", agent_dir / "agent_b_prompt.md")
    shutil.copy2(EVAL_DIR / "report_schema.json", agent_dir / "report_schema.json")
    shutil.copy2(scenario_path, gt_dir / "scenario.yaml")

    started_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    cmd = [
        str(fleetsim_bin),
        "run",
        "--config",
        str(scenario_path),
        "--server",
        args.coap_url,
        "--duration",
        duration,
        "--reset-state",
    ]
    if fota_version and args.api_token:
        control_addr = resolve_scenario_control_addr(scenario_path)
        proc = subprocess.Popen(cmd)
        try:
            sim_endpoints = fetch_simulation_endpoints(fleetsim_bin, control_addr)
            triggered = _trigger_fota_for_registered(
                args.flownexus_url,
                args.api_token,
                fota_version,
                sim_endpoints=sim_endpoints,
            )
            print(f"Triggered FOTA to {fota_version} on {triggered} simulation endpoint(s).")
            rc = proc.wait()
            if rc != 0:
                raise subprocess.CalledProcessError(rc, cmd)
        except BaseException:
            proc.terminate()
            proc.wait(timeout=10)
            raise
    else:
        if fota_version and not args.api_token:
            print(
                f"Warning: --api-token is required to auto-trigger FOTA ({fota_version}).",
                file=sys.stderr,
            )
        subprocess.run(cmd, check=True)
    ended_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")

    events_src = log_dir / "latest" / "events.jsonl"
    if not events_src.is_file():
        raise FileNotFoundError(f"Could not locate events.jsonl at {events_src}")
    gt_events = gt_dir / "events.jsonl"
    shutil.copy2(events_src, gt_events)

    gt_metadata = {
        "run_id": run_id,
        "scenario": scenario_name,
        "scenario_path": str(scenario_path),
        "started_at": started_at,
        "ended_at": ended_at,
    }
    gt_meta_path = gt_dir / "metadata.json"
    gt_meta_path.write_text(json.dumps(gt_metadata, indent=2) + "\n", encoding="utf-8")
    os.chmod(gt_events, 0o600)
    os.chmod(gt_dir / "scenario.yaml", 0o600)
    os.chmod(gt_meta_path, 0o600)

    run_info = {
        "run_id": run_id,
        "started_at": started_at,
        "ended_at": ended_at,
        "flownexus_url": args.flownexus_url,
    }
    (agent_dir / "run_info.json").write_text(
        json.dumps(run_info, indent=2) + "\n", encoding="utf-8"
    )

    if args.api_token:
        snapshot = export_flownexus_snapshot(
            args.flownexus_url,
            args.api_token,
            window_start=started_at,
            window_end=ended_at,
        )
        (agent_dir / "flownexus_snapshot.json").write_text(
            json.dumps(snapshot, indent=2) + "\n", encoding="utf-8"
        )
    else:
        print(
            "Warning: --api-token not provided; skipping flownexus_snapshot.json export.",
            file=sys.stderr,
        )

    gt_faults = load_ground_truth(gt_events)
    if not args.allow_no_faults and scenario_expects_faults(scenario_path) and not gt_faults:
        print(
            f"Error: scenario {scenario_name!r} defines faults in {scenario_path.name} "
            f"but completed with 0 active ground-truth faults in {gt_events}. "
            "Pass --allow-no-faults to allow zero-fault runs.",
            file=sys.stderr,
        )
        return 1

    print(f"Evaluation artifacts written to: {output_dir}")
    print(f"  Agent-B workspace (mount ONLY this dir): {agent_dir}")
    print(f"  Ground truth (isolated, 0700):           {gt_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
