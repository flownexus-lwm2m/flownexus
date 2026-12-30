# Copyright (c) 2026 Jonas Remmert
#
# SPDX-License-Identifier: Apache-2.0

"""Deterministic scorer comparing fn_fleetsim ground truth against Agent-B reports."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).resolve().parent / "report_schema.json"


def _load_allowed_fault_types() -> frozenset[str]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    enum_values = schema["properties"]["findings"]["items"]["properties"]["fault_type"]["enum"]
    return frozenset(enum_values)


ALLOWED_FAULT_TYPES: frozenset[str] = _load_allowed_fault_types()
REACTIVE_FIRMWARE_FAULTS: frozenset[str] = frozenset(
    {"fota_stall", "fota_corrupt", "fota_rollback", "coap_error"}
)
OBSERVED_EVENT_FAULTS: frozenset[str] = (
    frozenset(
        {
            "sensor_drift",
            "stuck_value",
            "spikes",
            "missed_wakeup",
            "crash_loop",
            "source_port_change",
        }
    )
    | REACTIVE_FIRMWARE_FAULTS
)
PACKET_COUNTER_FAULTS: frozenset[str] = frozenset({"packet_loss", "latency"})


def parse_utc(value: str) -> datetime:
    """Parse an RFC 3339 / ISO-8601 UTC timestamp into an aware datetime."""
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def format_utc(dt: datetime | None) -> str | None:
    """Format an aware UTC datetime as RFC 3339 with trailing Z."""
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass
class GroundTruthFault:
    """One active fault interval on a single endpoint extracted from events.jsonl."""

    fault_id: str
    endpoint: str
    fault_type: str
    start_utc: datetime
    end_utc: datetime | None = None
    observed_events: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "fault_id": self.fault_id,
            "endpoint": self.endpoint,
            "fault_type": self.fault_type,
            "start_utc": format_utc(self.start_utc),
            "end_utc": format_utc(self.end_utc),
            "observed_events": self.observed_events,
        }


@dataclass(frozen=True)
class AgentFinding:
    """One fault finding reported by Agent-B."""

    endpoint: str
    fault_type: str
    start_utc: datetime
    end_utc: datetime | None
    evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "fault_type": self.fault_type,
            "start_utc": format_utc(self.start_utc),
            "end_utc": format_utc(self.end_utc),
            "evidence": self.evidence,
        }


def _extract_fault_type(detail: dict[str, Any]) -> str:
    kind = detail.get("kind")
    if isinstance(kind, dict):
        fault_type = kind.get("type")
        if isinstance(fault_type, str) and fault_type:
            return fault_type
    if isinstance(kind, str) and kind:
        return kind
    fault_type = detail.get("fault_type")
    if isinstance(fault_type, str) and fault_type:
        return fault_type
    raise ValueError(f"Unable to determine fault type from event detail: {detail!r}")


def load_ground_truth(events_path: Path) -> list[GroundTruthFault]:
    """Parse ``events.jsonl`` into per-(fault_id, endpoint) ground-truth intervals."""
    intervals: list[GroundTruthFault] = []
    open_by_key: dict[tuple[str, str], GroundTruthFault] = {}
    latest_by_key: dict[tuple[str, str], GroundTruthFault] = {}

    for line_no, raw in enumerate(events_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{events_path}:{line_no}: invalid JSON: {exc}") from exc

        category = event.get("category")
        phase = event.get("phase")
        detail = event.get("detail") or {}
        if not isinstance(detail, dict):
            continue

        if category == "crash":
            if (
                phase == "observed"
                and detail.get("injected") is True
                and event.get("endpoint")
                and detail.get("fault_id")
            ):
                key = (str(detail["fault_id"]), str(event["endpoint"]))
                gt = open_by_key.get(key) or latest_by_key.get(key)
                if gt is not None:
                    gt.observed_events += 1
            continue

        if category != "fault":
            continue

        ts = parse_utc(event["ts"])

        if phase == "applied":
            fault_id = str(detail["id"])
            fault_type = _extract_fault_type(detail)
            if "joined" in detail and isinstance(detail["joined"], list):
                endpoints = [str(ep) for ep in detail["joined"]]
            elif isinstance(detail.get("matched_endpoints"), list):
                endpoints = [str(ep) for ep in detail["matched_endpoints"]]
            elif event.get("endpoint"):
                endpoints = [str(event["endpoint"])]
            else:
                endpoints = []

            for ep in endpoints:
                key = (fault_id, ep)
                if key not in open_by_key:
                    gt = GroundTruthFault(
                        fault_id=fault_id,
                        endpoint=ep,
                        fault_type=fault_type,
                        start_utc=ts,
                    )
                    intervals.append(gt)
                    open_by_key[key] = gt
                    latest_by_key[key] = gt

        elif phase == "cleared":
            fault_id = str(detail["id"])
            if "left" in detail and isinstance(detail["left"], list):
                for ep in detail["left"]:
                    key = (fault_id, str(ep))
                    gt = open_by_key.pop(key, None)
                    if gt is not None:
                        gt.end_utc = ts
            else:
                dropped = detail.get("dropped_packets") or {}
                delayed = detail.get("delayed_packets") or {}
                closing_keys = [key for key in open_by_key if key[0] == fault_id]
                attributed_eps: set[str] = set()
                for key in closing_keys:
                    gt = open_by_key.pop(key)
                    gt.end_utc = ts
                    ep = key[1]
                    attributed_eps.add(ep)
                    if isinstance(dropped, dict) and isinstance(dropped.get(ep), int):
                        gt.observed_events += dropped[ep]
                    if isinstance(delayed, dict) and isinstance(delayed.get(ep), int):
                        gt.observed_events += delayed[ep]
                # Also attribute final packet counters to endpoints that left earlier via "left".
                for counter_map in (dropped, delayed):
                    if not isinstance(counter_map, dict):
                        continue
                    for ep, count in counter_map.items():
                        ep_str = str(ep)
                        if ep_str in attributed_eps or not isinstance(count, int):
                            continue
                        gt = latest_by_key.get((fault_id, ep_str))
                        if gt is not None:
                            gt.observed_events += count

        elif phase == "observed":
            ep = event.get("endpoint")
            if not ep:
                continue
            ep_str = str(ep)
            fault_ids: list[str] = []
            if isinstance(detail.get("fault_ids"), list):
                fault_ids = [str(fid) for fid in detail["fault_ids"]]
            elif detail.get("fault_id"):
                fault_ids = [str(detail["fault_id"])]
            for fid in fault_ids:
                key = (fid, ep_str)
                gt = open_by_key.get(key) or latest_by_key.get(key)
                if gt is not None:
                    gt.observed_events += 1

    intervals.sort(key=lambda item: (item.start_utc, item.fault_id, item.endpoint))
    return intervals


def load_agent_report(report_path: Path) -> tuple[dict[str, Any], list[AgentFinding]]:
    """Load and validate an Agent-B JSON report against required fields and fault_type enum."""
    raw = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Agent-B report root must be a JSON object")
    for field in ("run_id", "agent_id", "generated_at", "findings"):
        if field not in raw:
            raise ValueError(f"Agent-B report missing required field: {field!r}")
    if not isinstance(raw["findings"], list):
        raise ValueError("Agent-B report 'findings' must be a list")

    findings: list[AgentFinding] = []
    for idx, item in enumerate(raw["findings"]):
        if not isinstance(item, dict):
            raise ValueError(f"Finding #{idx} must be a JSON object")
        for field in ("endpoint", "fault_type", "start_utc", "evidence"):
            if field not in item or not isinstance(item[field], str) or not item[field].strip():
                raise ValueError(f"Finding #{idx} missing or invalid required string: {field!r}")
        fault_type = item["fault_type"].strip()
        if fault_type not in ALLOWED_FAULT_TYPES:
            allowed = ", ".join(sorted(ALLOWED_FAULT_TYPES))
            raise ValueError(
                f"Finding #{idx} has unknown fault_type {fault_type!r}; allowed: {allowed}"
            )
        end_raw = item.get("end_utc")
        end_utc = parse_utc(end_raw) if isinstance(end_raw, str) and end_raw.strip() else None
        findings.append(
            AgentFinding(
                endpoint=item["endpoint"].strip(),
                fault_type=fault_type,
                start_utc=parse_utc(item["start_utc"]),
                end_utc=end_utc,
                evidence=item["evidence"].strip(),
            )
        )
    return raw, findings


def _time_overlaps(gt: GroundTruthFault, finding: AgentFinding, tolerance_seconds: float) -> bool:
    """Return True if [finding.start_utc, finding.end_utc or +inf) overlaps gt within tolerance."""
    tol = timedelta(seconds=tolerance_seconds)
    f_start = finding.start_utc
    f_end = finding.end_utc
    if f_end is not None and f_end < f_start:
        f_start, f_end = f_end, f_start

    if f_end is not None and f_end < gt.start_utc - tol:
        return False
    if gt.end_utc is not None and f_start > gt.end_utc + tol:
        return False
    return True


def _is_unobserved(gt: GroundTruthFault) -> bool:
    """Return True when a fault interval had zero observable impact in events.jsonl.

    Fault types in ``OBSERVED_EVENT_FAULTS`` emit per-occurrence ``observed`` events
    whenever they modify telemetry, skip a wakeup, inject a crash, rebind a source port,
    or trigger a firmware fault; zero observed events means zero effect.
    ``PACKET_COUNTER_FAULTS`` (``packet_loss``, ``latency``) report dropped/delayed packet
    counts on ``cleared``; a closed interval with zero affected packets had zero effect.
    ``blackout`` remains scorable even without packet counters.
    """
    if gt.observed_events > 0:
        return False
    if gt.fault_type in OBSERVED_EVENT_FAULTS:
        return True
    return gt.fault_type in PACKET_COUNTER_FAULTS and gt.end_utc is not None


def score(
    ground_truth: list[GroundTruthFault],
    findings: list[AgentFinding],
    *,
    tolerance_seconds: float = 60.0,
) -> dict[str, Any]:
    """Deterministically score Agent-B findings against ground-truth fault intervals.

    Matching runs in two passes:
    1. Exact matches (same endpoint, same fault_type, overlapping window within tolerance).
    2. Wrong-fault-type matches (same endpoint, overlapping window, different fault_type),
       tracked separately in ``wrong_fault_type`` so they are not double-counted in both
       ``missed`` and ``false_alarms``.

    Precision/recall edge cases:
    - Zero-impact intervals (``observed_events == 0`` for fault types that emit
      ``observed`` events, or closed ``packet_loss``/``latency`` intervals with 0
      dropped/delayed packets) are reported under ``unobserved`` and excluded from
      ``missed`` and the ``recall`` denominator.
    - Baseline with 0 scorable ground-truth faults and 0 findings: precision=1.0, recall=1.0.
    - Baseline with 0 scorable ground-truth faults and >=1 false alarms: precision=0.0, recall=1.0.
    - Non-empty scorable ground truth with 0 findings: precision=0.0, recall=0.0.
    """
    scorable_gt: list[GroundTruthFault] = []
    unobserved: list[dict[str, Any]] = []
    for gt in ground_truth:
        if _is_unobserved(gt):
            unobserved.append(gt.to_dict())
        else:
            scorable_gt.append(gt)

    exact_candidates: list[tuple[float, str, str, int, int]] = []
    for gt_idx, gt in enumerate(scorable_gt):
        for f_idx, finding in enumerate(findings):
            if (
                gt.endpoint == finding.endpoint
                and gt.fault_type == finding.fault_type
                and _time_overlaps(gt, finding, tolerance_seconds)
            ):
                delta = abs((finding.start_utc - gt.start_utc).total_seconds())
                exact_candidates.append((delta, gt.fault_id, gt.endpoint, gt_idx, f_idx))

    exact_candidates.sort()
    matched_gt: set[int] = set()
    matched_findings: set[int] = set()
    detected: list[dict[str, Any]] = []

    for _, _, _, gt_idx, f_idx in exact_candidates:
        if gt_idx in matched_gt or f_idx in matched_findings:
            continue
        matched_gt.add(gt_idx)
        matched_findings.add(f_idx)
        gt = scorable_gt[gt_idx]
        finding = findings[f_idx]
        start_offset = round((finding.start_utc - gt.start_utc).total_seconds(), 3)
        detected.append(
            {
                "fault_id": gt.fault_id,
                "endpoint": gt.endpoint,
                "fault_type": gt.fault_type,
                "gt_start_utc": format_utc(gt.start_utc),
                "gt_end_utc": format_utc(gt.end_utc),
                "reported_start_utc": format_utc(finding.start_utc),
                "reported_end_utc": format_utc(finding.end_utc),
                "start_offset_seconds": start_offset,
                "abs_start_error_seconds": round(abs(start_offset), 3),
                "observed_events": gt.observed_events,
                "evidence": finding.evidence,
            }
        )

    wrong_type_candidates: list[tuple[float, str, str, int, int]] = []
    for gt_idx, gt in enumerate(scorable_gt):
        if gt_idx in matched_gt:
            continue
        for f_idx, finding in enumerate(findings):
            if f_idx in matched_findings:
                continue
            if gt.endpoint == finding.endpoint and _time_overlaps(gt, finding, tolerance_seconds):
                delta = abs((finding.start_utc - gt.start_utc).total_seconds())
                wrong_type_candidates.append((delta, gt.fault_id, gt.endpoint, gt_idx, f_idx))

    wrong_type_candidates.sort()
    wrong_fault_type: list[dict[str, Any]] = []
    for _, _, _, gt_idx, f_idx in wrong_type_candidates:
        if gt_idx in matched_gt or f_idx in matched_findings:
            continue
        matched_gt.add(gt_idx)
        matched_findings.add(f_idx)
        gt = scorable_gt[gt_idx]
        finding = findings[f_idx]
        start_offset = round((finding.start_utc - gt.start_utc).total_seconds(), 3)
        wrong_fault_type.append(
            {
                "fault_id": gt.fault_id,
                "endpoint": gt.endpoint,
                "expected_fault_type": gt.fault_type,
                "reported_fault_type": finding.fault_type,
                "gt_start_utc": format_utc(gt.start_utc),
                "gt_end_utc": format_utc(gt.end_utc),
                "reported_start_utc": format_utc(finding.start_utc),
                "reported_end_utc": format_utc(finding.end_utc),
                "start_offset_seconds": start_offset,
                "abs_start_error_seconds": round(abs(start_offset), 3),
                "evidence": finding.evidence,
            }
        )

    detected.sort(key=lambda row: (row["gt_start_utc"], row["fault_id"], row["endpoint"]))
    wrong_fault_type.sort(key=lambda row: (row["gt_start_utc"], row["fault_id"], row["endpoint"]))
    missed = [gt.to_dict() for idx, gt in enumerate(scorable_gt) if idx not in matched_gt]
    false_alarms = [
        finding.to_dict() for idx, finding in enumerate(findings) if idx not in matched_findings
    ]

    tp = len(detected)
    wft = len(wrong_fault_type)
    fn = len(missed)
    fp = len(false_alarms)

    if tp + fp + wft == 0:
        precision = 1.0 if fn == 0 else 0.0
    else:
        precision = round(tp / (tp + fp + wft), 4)

    if tp + fn + wft == 0:
        recall = 1.0
    else:
        recall = round(tp / (tp + fn + wft), 4)

    mean_start_offset: float | None = (
        round(sum(row["start_offset_seconds"] for row in detected) / tp, 3) if tp > 0 else None
    )
    mean_abs_start_error: float | None = (
        round(sum(row["abs_start_error_seconds"] for row in detected) / tp, 3) if tp > 0 else None
    )

    return {
        "tolerance_seconds": tolerance_seconds,
        "summary": {
            "ground_truth_count": len(scorable_gt),
            "unobserved": len(unobserved),
            "reported_count": len(findings),
            "detected": tp,
            "wrong_fault_type": wft,
            "missed": fn,
            "false_alarms": fp,
            "precision": precision,
            "recall": recall,
            "mean_start_offset_seconds": mean_start_offset,
            "mean_abs_start_error_seconds": mean_abs_start_error,
        },
        "detected": detected,
        "wrong_fault_type": wrong_fault_type,
        "missed": missed,
        "unobserved": unobserved,
        "false_alarms": false_alarms,
    }


def format_table(result: dict[str, Any], *, run_id: str = "", agent_id: str = "") -> str:
    """Render a concise human-readable scoring table."""
    summary = result["summary"]
    offset = (
        f"{summary['mean_start_offset_seconds']:+.1f}s"
        if summary["mean_start_offset_seconds"] is not None
        else "n/a"
    )
    abs_err = (
        f"{summary['mean_abs_start_error_seconds']:.1f}s"
        if summary["mean_abs_start_error_seconds"] is not None
        else "n/a"
    )
    lines = [
        f"Run: {run_id or 'n/a'} | Agent: {agent_id or 'n/a'} "
        f"| Tolerance: {result['tolerance_seconds']}s",
        "-" * 72,
        f"{'Metric':<30} {'Value':>12}",
        "-" * 72,
        f"{'Ground-truth faults':<30} {summary['ground_truth_count']:>12}",
        f"{'Unobserved (zero impact)':<30} {summary['unobserved']:>12}",
        f"{'Reported findings':<30} {summary['reported_count']:>12}",
        f"{'Detected (TP)':<30} {summary['detected']:>12}",
        f"{'Wrong fault type':<30} {summary['wrong_fault_type']:>12}",
        f"{'Missed (FN)':<30} {summary['missed']:>12}",
        f"{'False alarms (FP)':<30} {summary['false_alarms']:>12}",
        f"{'Precision':<30} {summary['precision']:>12.4f}",
        f"{'Recall':<30} {summary['recall']:>12.4f}",
        f"{'Mean start offset (signed)':<30} {offset:>12}",
        f"{'Mean abs start error':<30} {abs_err:>12}",
        "-" * 72,
    ]
    if result["detected"]:
        lines.append("Detected:")
        for row in result["detected"]:
            lines.append(
                f"  - {row['endpoint']} [{row['fault_type']}] ({row['fault_id']}): "
                f"offset={row['start_offset_seconds']:+}s, "
                f"abs_err={row['abs_start_error_seconds']}s"
            )
    if result["wrong_fault_type"]:
        lines.append("Wrong fault type:")
        for row in result["wrong_fault_type"]:
            lines.append(
                f"  - {row['endpoint']} ({row['fault_id']}): "
                f"expected={row['expected_fault_type']}, reported={row['reported_fault_type']}"
            )
    if result["missed"]:
        lines.append("Missed:")
        for row in result["missed"]:
            lines.append(
                f"  - {row['endpoint']} [{row['fault_type']}] ({row['fault_id']}): "
                f"{row['start_utc']} .. {row['end_utc'] or 'open'}"
            )
    if result["unobserved"]:
        lines.append("Unobserved (zero-impact intervals):")
        for row in result["unobserved"]:
            lines.append(
                f"  - {row['endpoint']} [{row['fault_type']}] ({row['fault_id']}): "
                f"{row['start_utc']} .. {row['end_utc'] or 'open'}"
            )
    if result["false_alarms"]:
        lines.append("False alarms:")
        for row in result["false_alarms"]:
            lines.append(f"  - {row['endpoint']} [{row['fault_type']}]: {row['start_utc']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Score an Agent-B fault report against fn_fleetsim events.jsonl."
    )
    parser.add_argument("--events", required=True, type=Path, help="Path to events.jsonl")
    parser.add_argument("--report", required=True, type=Path, help="Path to agent_b_report.json")
    parser.add_argument(
        "--tolerance-seconds",
        type=float,
        default=60.0,
        help="Time-overlap tolerance in seconds (default: 60).",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write full JSON scoring output.",
    )
    parser.add_argument(
        "--format",
        choices=("table", "json", "both"),
        default="table",
        help="Stdout output format (default: table).",
    )
    args = parser.parse_args(argv)

    ground_truth = load_ground_truth(args.events)
    raw_report, findings = load_agent_report(args.report)
    result = score(ground_truth, findings, tolerance_seconds=args.tolerance_seconds)
    result["run_id"] = raw_report["run_id"]
    result["agent_id"] = raw_report["agent_id"]

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    if args.format in ("table", "both"):
        print(
            format_table(
                result,
                run_id=raw_report["run_id"],
                agent_id=raw_report["agent_id"],
            )
        )
    if args.format in ("json", "both"):
        print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
