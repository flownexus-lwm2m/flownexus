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
    export_flownexus_snapshot,
    make_neutral_run_id,
    resolve_scenario_control_addr,
    resolve_scenario_log_dir,
    scenario_expects_faults,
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
                "ts": "2026-12-28T14:01:35Z",
                "run_id": "r1",
                "seed": 1004,
                "endpoint": "eval-05",
                "category": "fault",
                "phase": "observed",
                "detail": {"fault_ids": ["eval-faulty-fw-spikes"], "tick": 4},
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


def test_zero_impact_intervals_classified_as_unobserved_across_fault_types(tmp_path: Path) -> None:
    events = _write_jsonl(
        tmp_path / "events.jsonl",
        [
            # Probabilistic spikes: eval-01 fires once, eval-02 never fires -> eval-02 unobserved
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-spikes",
                    "kind": {"type": "spikes", "path": "3303/0/5700"},
                    "matched_endpoints": ["eval-01", "eval-02"],
                },
            },
            {
                "ts": "2026-12-28T14:00:15Z",
                "run_id": "r1",
                "seed": 1,
                "endpoint": "eval-01",
                "category": "fault",
                "phase": "observed",
                "detail": {"fault_ids": ["f-spikes"], "tick": 1},
            },
            # sensor_drift, stuck_value, missed_wakeup, source_port_change with 0 observed events
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-drift",
                    "kind": {"type": "sensor_drift"},
                    "matched_endpoints": ["eval-03"],
                },
            },
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-stuck",
                    "kind": {"type": "stuck_value"},
                    "matched_endpoints": ["eval-04"],
                },
            },
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-wakeup",
                    "kind": {"type": "missed_wakeup"},
                    "matched_endpoints": ["eval-05"],
                },
            },
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-port",
                    "kind": {"type": "source_port_change"},
                    "matched_endpoints": ["eval-06"],
                },
            },
            # crash_loop: eval-07 gets an injected crash observed event, eval-08 does not
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-crash",
                    "kind": {"type": "crash_loop"},
                    "matched_endpoints": ["eval-07", "eval-08"],
                },
            },
            {
                "ts": "2026-12-28T14:00:25Z",
                "run_id": "r1",
                "seed": 1,
                "endpoint": "eval-07",
                "category": "crash",
                "phase": "observed",
                "detail": {"injected": True, "fault_id": "f-crash", "total_crashes": 1},
            },
            # packet_loss & latency: cleared with 0 drops/delays on eval-09, >0 on eval-10
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-loss",
                    "kind": {"type": "packet_loss"},
                    "matched_endpoints": ["eval-09", "eval-10"],
                },
            },
            {
                "ts": "2026-12-28T14:01:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "cleared",
                "detail": {
                    "id": "f-loss",
                    "kind": {"type": "packet_loss"},
                    "reason": "expired",
                    "dropped_packets": {"eval-10": 4},
                },
            },
            {
                "ts": "2026-12-28T14:00:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "applied",
                "detail": {
                    "id": "f-lat",
                    "kind": {"type": "latency"},
                    "matched_endpoints": ["eval-09"],
                },
            },
            {
                "ts": "2026-12-28T14:01:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "cleared",
                "detail": {
                    "id": "f-lat",
                    "kind": {"type": "latency"},
                    "reason": "expired",
                },
            },
        ],
    )
    report = _write_report(
        tmp_path / "report.json",
        [
            {
                "endpoint": "eval-01",
                "fault_type": "spikes",
                "start_utc": "2026-12-28T14:00:15Z",
                "evidence": "Spike observed.",
            },
            {
                "endpoint": "eval-07",
                "fault_type": "crash_loop",
                "start_utc": "2026-12-28T14:00:25Z",
                "evidence": "Repeated re-registrations.",
            },
            {
                "endpoint": "eval-10",
                "fault_type": "packet_loss",
                "start_utc": "2026-12-28T14:00:10Z",
                "evidence": "Missing telemetry ticks.",
            },
        ],
    )

    result = score(load_ground_truth(events), load_agent_report(report)[1])

    assert result["summary"]["ground_truth_count"] == 3
    assert result["summary"]["detected"] == 3
    assert result["summary"]["missed"] == 0
    assert result["summary"]["unobserved"] == 8
    assert result["summary"]["precision"] == 1.0
    assert result["summary"]["recall"] == 1.0
    unobserved_pairs = {(row["fault_id"], row["endpoint"]) for row in result["unobserved"]}
    assert unobserved_pairs == {
        ("f-spikes", "eval-02"),
        ("f-drift", "eval-03"),
        ("f-stuck", "eval-04"),
        ("f-wakeup", "eval-05"),
        ("f-port", "eval-06"),
        ("f-crash", "eval-08"),
        ("f-loss", "eval-09"),
        ("f-lat", "eval-09"),
    }


def test_trigger_fota_waits_for_all_sim_endpoints_and_falls_back_on_timeout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class FakeResponse:
        def __init__(self, status_code: int, body: object = None, text: str = "") -> None:
            self.status_code = status_code
            self._body = body
            self.text = text
            self.ok = 200 <= status_code < 300

        def json(self) -> object:
            return self._body

    class ProgressiveSession:
        def __init__(self, responses: list[list[dict]]) -> None:
            self._responses = responses
            self.polls = 0
            self.posted: list[str] = []

        def get(self, url: str, params=None, timeout=10) -> FakeResponse:
            if "/api/v1/firmware/2.0.0/" in url:
                return FakeResponse(200)
            if "/api/v1/endpoints/" in url:
                idx = min(self.polls, len(self._responses) - 1)
                self.polls += 1
                return FakeResponse(200, {"results": self._responses[idx], "next": None})
            return FakeResponse(404)

        def post(self, url: str, data=None, files=None, json=None, timeout=10) -> FakeResponse:
            self.posted.append(url)
            return FakeResponse(202, {"id": len(self.posted)})

    # Case 1: Waits across polls until ALL sim_endpoints are registered.
    session = ProgressiveSession(
        [
            [{"name": "eval-01", "registered": True}],
            [
                {"name": "eval-01", "registered": True},
                {"name": "eval-02", "registered": True},
            ],
        ]
    )
    triggered = _trigger_fota_for_registered(
        "http://127.0.0.1:8000",
        "tok",
        "2.0.0",
        sim_endpoints={"eval-01", "eval-02"},
        wait_timeout=2.0,
        poll_interval=0.01,
        session=session,  # type: ignore[arg-type]
    )
    assert triggered == 2
    assert session.polls == 2
    assert session.posted == [
        "http://127.0.0.1:8000/api/v1/endpoints/eval-01/updates/",
        "http://127.0.0.1:8000/api/v1/endpoints/eval-02/updates/",
    ]

    # Case 2: On timeout, warns and triggers on the registered subset.
    partial_session = ProgressiveSession([[{"name": "eval-01", "registered": True}]])
    triggered = _trigger_fota_for_registered(
        "http://127.0.0.1:8000",
        "tok",
        "2.0.0",
        sim_endpoints={"eval-01", "eval-02"},
        wait_timeout=0.02,
        poll_interval=0.01,
        session=partial_session,  # type: ignore[arg-type]
    )
    assert triggered == 1
    assert partial_session.posted == ["http://127.0.0.1:8000/api/v1/endpoints/eval-01/updates/"]
    assert "missing: eval-02" in capsys.readouterr().err


def test_scenario_expects_faults_and_snapshot_includes_firmware_and_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    no_faults = tmp_path / "clean_custom.yaml"
    no_faults.write_text("seed: 1\n", encoding="utf-8")
    assert scenario_expects_faults(no_faults) is False

    empty_faults = tmp_path / "empty_faults.yaml"
    empty_faults.write_text("seed: 1\nfaults: []\n", encoding="utf-8")
    assert scenario_expects_faults(empty_faults) is False

    with_faults = tmp_path / "with_faults.yaml"
    with_faults.write_text("seed: 1\nfaults:\n  - id: f1\n    type: blackout\n", encoding="utf-8")
    assert scenario_expects_faults(with_faults) is True

    class FakeResponse:
        def __init__(self, body: object) -> None:
            self.status_code = 200
            self.ok = True
            self._body = body
            self.text = json.dumps(body)

        def json(self) -> object:
            return self._body

    class FakeSession:
        def __init__(self) -> None:
            self.headers: dict[str, str] = {}
            self.urls: list[str] = []

        def get(self, url: str, params=None, timeout=10) -> FakeResponse:
            self.urls.append(url)
            if url.endswith("/api/v1/firmware/"):
                assert params is None, "/api/v1/firmware/ does not accept pagination query params"
                return FakeResponse([{"version": "2.0.0"}])
            if url.endswith("/api/v1/endpoints/"):
                return FakeResponse({"results": [{"name": "eval-01"}], "next": None})
            if url.endswith("/observations/"):
                return FakeResponse({"results": [{"id": 1, "path": "/3303/0/5700"}], "next": None})
            if url.endswith("/values/"):
                return FakeResponse([])
            return FakeResponse({"results": [], "next": None})

    fake = FakeSession()
    monkeypatch.setattr("devtools.fleet_eval.run_scenario.requests.Session", lambda: fake)
    snapshot = export_flownexus_snapshot("http://127.0.0.1:8000", "tok")

    assert snapshot["firmware"] == [{"version": "2.0.0"}]
    assert snapshot["endpoints"]["eval-01"]["observations"] == [{"id": 1, "path": "/3303/0/5700"}]
    assert "http://127.0.0.1:8000/api/v1/firmware/" in fake.urls
    assert "http://127.0.0.1:8000/api/v1/endpoints/eval-01/observations/" in fake.urls


def test_cleared_packet_counters_attribute_to_endpoints_that_left_earlier(tmp_path: Path) -> None:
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
                    "id": "f-loss-dyn",
                    "kind": {"type": "packet_loss"},
                    "matched_endpoints": ["eval-01", "eval-02"],
                },
            },
            {
                "ts": "2026-12-28T14:00:30Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "cleared",
                "detail": {
                    "id": "f-loss-dyn",
                    "kind": {"type": "packet_loss"},
                    "left": ["eval-01"],
                    "reason": "selector_mismatch",
                    "matched_endpoints": ["eval-02"],
                },
            },
            {
                "ts": "2026-12-28T14:01:00Z",
                "run_id": "r1",
                "seed": 1,
                "category": "fault",
                "phase": "cleared",
                "detail": {
                    "id": "f-loss-dyn",
                    "kind": {"type": "packet_loss"},
                    "reason": "expired",
                    "dropped_packets": {"eval-01": 3, "eval-02": 5},
                },
            },
        ],
    )

    gt = load_ground_truth(events)
    by_ep = {item.endpoint: item for item in gt}
    assert by_ep["eval-01"].observed_events == 3
    assert by_ep["eval-02"].observed_events == 5
    result = score(gt, [])
    assert result["summary"]["ground_truth_count"] == 2
    assert result["summary"]["missed"] == 2
    assert result["summary"]["unobserved"] == 0
