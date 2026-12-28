# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the deterministic Agent-B evaluation scorer and runner helpers."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from devtools.fleet_eval.compare import (
    load_agent_report,
    load_ground_truth,
    main,
    score,
)
from devtools.fleet_eval.run_scenario import (
    _trigger_fota_for_registered,
    default_duration_for,
    make_neutral_run_id,
    resolve_scenario_control_addr,
    resolve_scenario_log_dir,
)


def _write_jsonl(path: Path, events: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(ev) for ev in events) + ("\n" if events else ""),
        encoding="utf-8",
    )
    return path


def _write_report(
    path: Path, findings: list[dict], *, run_id: str = "run-20261228-140000-abcdef"
) -> Path:
    payload = {
        "run_id": run_id,
        "agent_id": "agent-b-test",
        "generated_at": "2026-12-28T14:20:00Z",
        "findings": findings,
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def test_exact_match_and_start_offsets(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:30.000Z",
                "run_id": "r1",
                "seed": 1002,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "eval-blackout",
                    "kind": {"type": "blackout", "direction": "both"},
                    "matched_endpoints": ["eval-01"],
                },
            },
            {
                "ts": "2026-12-28T14:02:00.000Z",
                "run_id": "r1",
                "seed": 1002,
                "category": "fault",
                "phase": "cleared",
                "detail": {
                    "id": "eval-blackout",
                    "kind": {"type": "blackout", "direction": "both"},
                    "reason": "expired",
                    "dropped_packets": {"eval-01": 6},
                },
            },
        ],
    )
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "blackout",
                "start_utc": "2026-12-28T14:00:42.500Z",
                "end_utc": "2026-12-28T14:02:05.000Z",
                "evidence": "No telemetry from eval-01 between 14:00:42Z and 14:02:05Z.",
            }
        ],
    )

    gt = load_ground_truth(events)
    _, findings = load_agent_report(report)
    result = score(gt, findings, tolerance_seconds=60.0)

    assert result["summary"] == {
        "ground_truth_count": 1,
        "unobserved": 0,
        "reported_count": 1,
        "detected": 1,
        "wrong_fault_type": 0,
        "missed": 0,
        "false_alarms": 0,
        "precision": 1.0,
        "recall": 1.0,
        "mean_start_offset_seconds": 12.5,
        "mean_abs_start_error_seconds": 12.5,
    }
    assert result["detected"][0]["observed_events"] == 6
    assert result["detected"][0]["start_offset_seconds"] == 12.5
    assert result["detected"][0]["abs_start_error_seconds"] == 12.5


def test_early_and_late_offsets_report_abs_error(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:01:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f1",
                    "kind": {"type": "blackout"},
                    "matched_endpoints": ["eval-01", "eval-02"],
                },
            }
        ],
    )
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "blackout",
                "start_utc": "2026-12-28T14:00:50Z",  # -10s early
                "evidence": "Early estimate.",
            },
            {
                "endpoint": "eval-02",
                "fault_type": "blackout",
                "start_utc": "2026-12-28T14:01:10Z",  # +10s late
                "evidence": "Late estimate.",
            },
        ],
    )

    result = score(load_ground_truth(events), load_agent_report(report)[1])

    assert result["summary"]["mean_start_offset_seconds"] == 0.0
    assert result["summary"]["mean_abs_start_error_seconds"] == 10.0


def test_open_ended_finding_matches_later_fault_start(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:02:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f1",
                    "kind": {"type": "blackout"},
                    "matched_endpoints": ["eval-01"],
                },
            },
            {
                "ts": "2026-12-28T14:04:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "cleared",
                "detail": {"id": "f1", "kind": {"type": "blackout"}, "reason": "expired"},
            },
        ],
    )
    # Open-ended finding started at 14:00:30Z (90s early) with end_utc=None -> still overlaps!
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "blackout",
                "start_utc": "2026-12-28T14:00:30Z",
                "end_utc": None,
                "evidence": "Ongoing blackout.",
            }
        ],
    )

    result = score(load_ground_truth(events), load_agent_report(report)[1], tolerance_seconds=60.0)

    assert result["summary"]["detected"] == 1
    assert result["detected"][0]["start_offset_seconds"] == -90.0
    assert result["detected"][0]["abs_start_error_seconds"] == 90.0


def test_wrong_fault_type_tracked_without_double_counting(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:30Z",
                "run_id": "r1",
                "seed": 1002,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "eval-blackout",
                    "kind": {"type": "blackout"},
                    "matched_endpoints": ["eval-01"],
                },
            }
        ],
    )
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "packet_loss",
                "start_utc": "2026-12-28T14:00:45Z",
                "evidence": "Misclassified blackout as packet_loss.",
            }
        ],
    )

    result = score(load_ground_truth(events), load_agent_report(report)[1])

    assert result["summary"]["detected"] == 0
    assert result["summary"]["wrong_fault_type"] == 1
    assert result["summary"]["missed"] == 0
    assert result["summary"]["false_alarms"] == 0
    assert result["summary"]["precision"] == 0.0
    assert result["summary"]["recall"] == 0.0
    assert result["wrong_fault_type"][0]["expected_fault_type"] == "blackout"
    assert result["wrong_fault_type"][0]["reported_fault_type"] == "packet_loss"


def test_unknown_fault_type_rejected(tmp_path: Path) -> None:
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "solar_flare",
                "start_utc": "2026-12-28T14:00:45Z",
                "evidence": "Invalid type.",
            }
        ],
    )

    with pytest.raises(ValueError, match="unknown fault_type"):
        load_agent_report(report)


def test_missed_fault(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:30Z",
                "run_id": "r1",
                "seed": 1002,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "eval-blackout",
                    "kind": {"type": "blackout"},
                    "matched_endpoints": ["eval-01"],
                },
            }
        ],
    )
    report = _write_report(tmp_path / "report.json", [])

    result = score(load_ground_truth(events), load_agent_report(report)[1])

    assert result["summary"]["detected"] == 0
    assert result["summary"]["missed"] == 1
    assert result["summary"]["false_alarms"] == 0
    assert result["summary"]["precision"] == 0.0
    assert result["summary"]["recall"] == 0.0
    assert result["summary"]["mean_start_offset_seconds"] is None
    assert result["summary"]["mean_abs_start_error_seconds"] is None
    assert result["missed"][0]["endpoint"] == "eval-01"


def test_false_alarm_and_clean_baseline(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1001,
                "category": "lifecycle",
                "phase": "applied",
                "detail": {"event": "fleet_started"},
            }
        ],
    )
    clean_report = _write_report(tmp_path / "clean.json", [])
    clean = score(load_ground_truth(events), load_agent_report(clean_report)[1])
    assert clean["summary"]["precision"] == 1.0
    assert clean["summary"]["recall"] == 1.0
    assert clean["summary"]["false_alarms"] == 0

    alarm_report = _write_report(
        tmp_path / "alarm.json",
        [
            {
                "endpoint": "eval-03",
                "fault_type": "sensor_drift",
                "start_utc": "2026-12-28T14:01:00Z",
                "evidence": "Normal sine wave misread as drift.",
            }
        ],
    )
    alarm = score(load_ground_truth(events), load_agent_report(alarm_report)[1])
    assert alarm["summary"]["false_alarms"] == 1
    assert alarm["summary"]["precision"] == 0.0
    assert alarm["summary"]["recall"] == 1.0


def test_partial_cohort_and_dynamic_fw_versions(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1004,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "eval-faulty-fw-spikes",
                    "kind": {"type": "spikes", "path": "3303/0/5700"},
                    "matched_endpoints": [],
                },
            },
            {
                "ts": "2026-12-28T14:01:00Z",
                "run_id": "r1",
                "seed": 1004,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "eval-faulty-fw-spikes",
                    "kind": {"type": "spikes", "path": "3303/0/5700"},
                    "joined": ["eval-04", "eval-05"],
                    "matched_endpoints": ["eval-04", "eval-05"],
                },
            },
            {
                "ts": "2026-12-28T14:01:20Z",
                "run_id": "r1",
                "seed": 1004,
                "endpoint": "eval-04",
                "category": "fault",
                "phase": "observed",
                "detail": {"fault_ids": ["eval-faulty-fw-spikes"], "tick": 3},
            },
            {
                "ts": "2026-12-28T14:02:00Z",
                "run_id": "r1",
                "seed": 1004,
                "category": "fault",
                "phase": "cleared",
                "detail": {
                    "id": "eval-faulty-fw-spikes",
                    "kind": {"type": "spikes", "path": "3303/0/5700"},
                    "left": ["eval-04"],
                    "reason": "selector_mismatch",
                    "matched_endpoints": ["eval-05"],
                },
            },
        ],
    )
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-04",
                "fault_type": "spikes",
                "start_utc": "2026-12-28T14:01:10Z",
                "end_utc": "2026-12-28T14:02:05Z",
                "evidence": "+15C spikes after upgrading to 2.0.0.",
            }
        ],
    )

    result = score(load_ground_truth(events), load_agent_report(report)[1])

    assert result["summary"]["detected"] == 1
    assert result["summary"]["missed"] == 1
    assert result["summary"]["precision"] == 1.0
    assert result["summary"]["recall"] == 0.5
    assert result["detected"][0]["observed_events"] == 1
    assert result["missed"][0]["endpoint"] == "eval-05"


def test_tolerance_boundary_and_cli_json_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f1",
                    "kind": {"type": "blackout"},
                    "matched_endpoints": ["eval-01"],
                },
            },
            {
                "ts": "2026-12-28T14:01:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "cleared",
                "detail": {"id": "f1", "kind": {"type": "blackout"}, "reason": "expired"},
            },
        ],
    )
    # Reported 90s after fault ended -> outside 60s tolerance, inside 120s tolerance.
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "blackout",
                "start_utc": "2026-12-28T14:02:30Z",
                "end_utc": "2026-12-28T14:03:00Z",
                "evidence": "Late detection.",
            }
        ],
    )

    strict = score(load_ground_truth(events), load_agent_report(report)[1], tolerance_seconds=60.0)
    assert strict["summary"]["detected"] == 0
    assert strict["summary"]["missed"] == 1
    assert strict["summary"]["false_alarms"] == 1

    json_out = tmp_path / "score.json"
    rc = main(
        [
            "--events",
            str(events),
            "--report",
            str(report),
            "--tolerance-seconds",
            "120",
            "--json-out",
            str(json_out),
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Mean abs start error" in out
    written = json.loads(json_out.read_text(encoding="utf-8"))
    assert written["summary"]["detected"] == 1
    assert written["summary"]["recall"] == 1.0


def test_run_scenario_helpers(tmp_path: Path) -> None:
    run_id = make_neutral_run_id()
    assert run_id.startswith("run-")
    assert "blackout" not in run_id

    assert default_duration_for("sensor_drift") == "210s"
    assert default_duration_for("blackout") == "150s"

    nested = tmp_path / "a" / "b" / "custom.yaml"
    nested.parent.mkdir(parents=True)
    nested.write_text(
        'log_dir: "../../custom-logs"\ncontrol_addr: 127.0.0.1:9200\n', encoding="utf-8"
    )
    assert resolve_scenario_log_dir(nested) == (tmp_path / "custom-logs").resolve()
    assert resolve_scenario_control_addr(nested) == "127.0.0.1:9200"


def test_unobserved_reactive_firmware_fault_excluded_from_missed_and_recall(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "fw-corrupt-unused",
                    "kind": {"type": "fota_corrupt"},
                    "matched_endpoints": ["eval-01"],
                },
            },
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "fw-coap-triggered",
                    "kind": {"type": "coap_error", "code": 500},
                    "matched_endpoints": ["eval-02"],
                },
            },
            {
                "ts": "2026-12-28T14:00:20Z",
                "run_id": "r1",
                "seed": 1,
                "endpoint": "eval-02",
                "category": "fault",
                "phase": "observed",
                "detail": {
                    "fault_id": "fw-coap-triggered",
                    "action": "coap_error_triggered",
                    "code": 500,
                },
            },
        ],
    )
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-02",
                "fault_type": "coap_error",
                "start_utc": "2026-12-28T14:00:20Z",
                "evidence": "5.00 error on execute.",
            }
        ],
    )

    result = score(load_ground_truth(events), load_agent_report(report)[1])

    assert result["summary"]["ground_truth_count"] == 1
    assert result["summary"]["unobserved"] == 1
    assert result["summary"]["detected"] == 1
    assert result["summary"]["missed"] == 0
    assert result["summary"]["recall"] == 1.0
    assert result["summary"]["precision"] == 1.0
    assert [row["fault_id"] for row in result["unobserved"]] == ["fw-corrupt-unused"]


def test_trigger_fota_scopes_to_simulation_endpoints_and_checks_upload() -> None:
    posted_updates: list[str] = []

    class FakeResponse:
        def __init__(self, status_code: int, body: object = None, text: str = "") -> None:
            self.status_code = status_code
            self._body = body
            self.text = text
            self.ok = 200 <= status_code < 300

        def json(self) -> object:
            return self._body

    class FakeSession:
        def __init__(self, fw_get_status: int, fw_post_status: int) -> None:
            self.fw_get_status = fw_get_status
            self.fw_post_status = fw_post_status

        def get(self, url: str, params=None, timeout=10) -> FakeResponse:
            if "/api/v1/firmware/2.0.0/" in url:
                return FakeResponse(self.fw_get_status)
            if "/api/v1/endpoints/" in url:
                return FakeResponse(
                    200,
                    {
                        "results": [
                            {"name": "eval-01", "registered": True},
                            {"name": "unrelated-prod-device", "registered": True},
                        ],
                        "next": None,
                    },
                )
            return FakeResponse(404)

        def post(self, url: str, data=None, files=None, json=None, timeout=10) -> FakeResponse:
            if url.endswith("/api/v1/firmware/"):
                return FakeResponse(self.fw_post_status, text="bad upload")
            posted_updates.append(url)
            return FakeResponse(202, {"id": 1})

    triggered = _trigger_fota_for_registered(
        "http://127.0.0.1:8000",
        "tok",
        "2.0.0",
        sim_endpoints={"eval-01"},
        session=FakeSession(fw_get_status=404, fw_post_status=201),  # type: ignore[arg-type]
    )
    assert triggered == 1
    assert posted_updates == ["http://127.0.0.1:8000/api/v1/endpoints/eval-01/updates/"]

    with pytest.raises(RuntimeError, match="Failed to upload firmware"):
        _trigger_fota_for_registered(
            "http://127.0.0.1:8000",
            "tok",
            "2.0.0",
            sim_endpoints={"eval-01"},
            session=FakeSession(fw_get_status=404, fw_post_status=400),  # type: ignore[arg-type]
        )
