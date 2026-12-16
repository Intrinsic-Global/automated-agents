#!/usr/bin/env python3
"""Generate a compact status.md from Symphony's per-lane logs."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone, timedelta
from pathlib import Path


LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)) "
    r"(?P<level>trace|debug|info|warning|error): (?P<message>.*)$"
)
ISSUE_RE = re.compile(r"\bissue_identifier=(?P<issue>[A-Z][A-Z0-9]+-\d+)\b")
REASONS_RE = re.compile(r"\breasons=(\[[^\]]*\])")
ACTIVE_WINDOW = timedelta(minutes=15)
COORDINATOR_SCHEMA = "symphony.integration-coordinator-cycle.v1"
COORDINATOR_ROOT_ENV = "SYMPHONY_COORDINATOR_ROOT"


def parse_args() -> argparse.Namespace:
    repo_root = Path(__file__).resolve().parents[1]
    default_logs = Path(os.environ.get("SYMPHONY_LOGS_ROOT", "~/Code/.symphony-logs")).expanduser()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs-root", type=Path, default=default_logs)
    parser.add_argument("--output", type=Path, default=repo_root / "status.md")
    parser.add_argument("--json", action="store_true", help="print the status records as JSON")
    return parser.parse_args()


def log_files(lane_dir: Path) -> list[Path]:
    log_dir = lane_dir / "log"
    if not log_dir.is_dir():
        return []
    return sorted(
        (path for path in log_dir.glob("symphony.log*") if path.is_file() and path.suffix not in {".idx", ".siz"}),
        key=lambda path: path.name,
    )


def parse_timestamp(raw: str) -> datetime | None:
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def utc_text(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def collect_events(log_root: Path) -> list[dict[str, str | datetime | None]]:
    events: list[dict[str, str | datetime | None]] = []
    if not log_root.is_dir():
        return events

    for lane_dir in sorted(path for path in log_root.iterdir() if path.is_dir()):
        for path in log_files(lane_dir):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in lines:
                match = LINE_RE.match(line)
                if not match:
                    continue
                message = match.group("message")
                timestamp = parse_timestamp(match.group("timestamp"))
                issue_match = ISSUE_RE.search(message)
                issue = issue_match.group("issue") if issue_match else None
                event_type = None
                detail = ""
                if "Starting agent run for " in message:
                    event_type = "run_started"
                elif "Completed agent run for " in message:
                    event_type = "run_completed"
                elif "Agent run failed for " in message:
                    event_type = "run_failed"
                    detail = message.partition(": ")[2]
                elif "Retrying issue_id=" in message:
                    event_type = "retrying"
                    detail = message.partition(" (attempt ")[0].rsplit(" in ", 1)[-1]
                elif "Skipping ineligible issue " in message:
                    event_type = "ineligible"
                    status_match = re.search(r"\bstatus=([^ ]+)", message)
                    reasons_match = REASONS_RE.search(message)
                    detail = status_match.group(1) if status_match else "ineligible"
                    if reasons_match:
                        detail += ": " + reasons_match.group(1).strip("[]")
                elif "Dispatch skipped " in message:
                    event_type = "dispatch_skipped"
                    reason_match = re.search(r"\breason_code=([^ ]+)", message)
                    detail = reason_match.group(1) if reason_match else "dispatch skipped"
                elif "Dispatching issue to agent:" in message:
                    event_type = "dispatched"
                elif match.group("level") == "error":
                    event_type = "error"
                    detail = message

                if event_type:
                    events.append(
                        {
                            "lane": lane_dir.name,
                            "timestamp": timestamp,
                            "timestamp_text": utc_text(timestamp),
                            "issue": issue,
                            "type": event_type,
                            "detail": detail,
                            "source": str(path),
                        }
                    )
    return events


def age_text(timestamp: datetime | None, now: datetime) -> str:
    if timestamp is None:
        return "unknown"
    seconds = max(0, int((now - timestamp).total_seconds()))
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def summarize_lanes(events: list[dict[str, str | datetime | None]]) -> list[dict[str, str | None]]:
    now = datetime.now(timezone.utc)
    lanes = sorted({str(event["lane"]) for event in events})
    summaries = []
    for lane in lanes:
        lane_events = [event for event in events if event["lane"] == lane]
        lane_events.sort(key=lambda event: event["timestamp"] or datetime.min.replace(tzinfo=timezone.utc))
        starts = [event for event in lane_events if event["type"] == "run_started"]
        latest_start = starts[-1] if starts else None
        if latest_start:
            issue = latest_start["issue"]
            related = [event for event in lane_events if event["timestamp"] >= latest_start["timestamp"] and event["issue"] == issue]
            run_events = [event for event in related if event["type"] in {"run_completed", "run_failed", "retrying"}]
            if run_events:
                terminal = run_events[-1]
                outcome = {"run_completed": "completed", "run_failed": "failed", "retrying": "retrying"}[str(terminal["type"])]
                detail = str(terminal["detail"] or ("agent invocation completed" if terminal["type"] == "run_completed" else "retry scheduled" if terminal["type"] == "retrying" else "agent invocation failed"))
            elif latest_start["timestamp"] and now - latest_start["timestamp"] <= ACTIVE_WINDOW:
                outcome, detail = "no end logged (recent)", "no completion or failure event after start"
            else:
                outcome, detail = "incomplete (stale)", "no completion or failure event; run is older than 15 minutes"
            timestamp = latest_start["timestamp_text"]
        else:
            issue = None
            timestamp = None
            outcome = "no invocation recorded"
            detail = "latest event is shown under dispatch activity"

        latest_observation = lane_events[-1]
        activity = latest_observation["timestamp_text"]
        recent = [event for event in lane_events if event["timestamp"] and now - event["timestamp"] <= ACTIVE_WINDOW]
        recent_dispatch = [event for event in recent if event["type"] in {"dispatched", "dispatch_skipped", "ineligible", "retrying", "run_started"}]
        dispatch_summary = "no dispatch events in last 15m"
        if recent_dispatch:
            counts: dict[str, int] = {}
            issue_examples: dict[str, list[str]] = {}
            for event in recent_dispatch:
                label = str(event["type"])
                if event["type"] in {"dispatch_skipped", "ineligible"} and event["detail"]:
                    label += ": " + str(event["detail"])
                counts[label] = counts.get(label, 0) + 1
                if event["issue"]:
                    issue_list = issue_examples.setdefault(label, [])
                    if str(event["issue"]) not in issue_list:
                        issue_list.append(str(event["issue"]))
            top_reasons = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:3]
            reason_text = []
            for label, count in top_reasons:
                issues = issue_examples.get(label, [])
                sample = ",".join(issues[-4:])
                reason_text.append(f"{label} ×{count}" + (f" [{sample}]" if sample else ""))
            dispatch_summary = f"{len(recent_dispatch)} scan events; " + "; ".join(reason_text)
        freshness = "recent" if recent else "stale"

        summaries.append(
            {
                "agent": lane,
                "last_run": str(timestamp) if timestamp else None,
                "last_run_issue": str(issue) if issue else None,
                "outcome": outcome,
                "detail": detail.replace("\n", " ")[:180],
                "latest_issue": str(latest_observation["issue"]) if latest_observation["issue"] else None,
                "latest_event": str(latest_observation["type"]),
                "latest_detail": str(latest_observation["detail"] or latest_observation["type"]).replace("\n", " ")[:180],
                "last_activity": str(activity),
                "activity_age": age_text(latest_observation["timestamp"], now),
                "freshness": freshness,
                "dispatch_summary": dispatch_summary,
            }
        )
    return summaries


def coordinator_root() -> Path | None:
    """Return the coordinator cycle directory when it is configured and present."""
    raw = os.environ.get(COORDINATOR_ROOT_ENV, "").strip()
    if not raw:
        return None
    root = Path(raw).expanduser()
    return root if root.is_dir() else None


def _string_list(value: object) -> list[str]:
    if isinstance(value, str):
        return [value.replace("\n", " ")] if value.strip() else []
    if not isinstance(value, list):
        return []
    return [str(item).replace("\n", " ") for item in value if str(item).strip()]


def _epoch_datetime(value: object) -> datetime | None:
    if isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    if isinstance(value, str):
        return parse_timestamp(value)
    return None


def _cycle_sort_key(cycle: dict[str, object]) -> tuple[float, str]:
    updated = _epoch_datetime(cycle.get("updated_at"))
    timestamp = updated.timestamp() if updated is not None else 0.0
    return (timestamp, str(cycle.get("cycle_id") or ""))


def collect_coordinator_cycles(root: Path) -> list[dict[str, object]]:
    """Read coordinator cycle state files, ignoring unrelated or unreadable JSON."""
    cycles: list[dict[str, object]] = []
    try:
        paths = sorted(root.glob("*.json"))
    except OSError:
        return cycles
    for path in paths:
        if path.is_symlink() or not path.is_file():
            continue
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(document, dict) and document.get("schema") == COORDINATOR_SCHEMA:
            cycles.append(document)
    return cycles


def integration_throughput(cycles: list[dict[str, object]], now: datetime) -> dict[str, int]:
    """Count recorded promotions and accepted candidates for the current UTC day."""
    promotions = 0
    accepted = 0
    for cycle in cycles:
        if cycle.get("phase") != "recorded":
            continue
        recorded_at = _epoch_datetime(cycle.get("recorded_at") or cycle.get("updated_at"))
        if recorded_at is None or recorded_at.date() != now.date():
            continue
        promotions += 1
        selected = _string_list(cycle.get("selected_candidate_ids"))
        accepted += len(selected) if selected else len(_string_list(cycle.get("candidate_ids")))
    return {
        "promotions_today": promotions,
        "accepted_candidates_today": accepted,
        "daily_target": 12,
    }


def coordinator_status(root: Path) -> dict[str, object] | None:
    """Summarize the newest active integration-coordinator cycle in ``root``."""
    cycles = collect_coordinator_cycles(root)
    if not cycles:
        return None
    active = [cycle for cycle in cycles if cycle.get("phase") != "recorded"]
    current = max(active or cycles, key=_cycle_sort_key)
    now = datetime.now(timezone.utc)
    updated = _epoch_datetime(current.get("updated_at"))
    created = _epoch_datetime(current.get("created_at"))
    review_issue = current.get("review_issue")
    blocked_phase = current.get("blocked_phase")
    return {
        "root": str(root),
        "cycle_id": str(current.get("cycle_id") or "unknown"),
        "phase": str(current.get("phase") or "unknown"),
        "status": str(current.get("status") or "unknown"),
        "blocked_phase": str(blocked_phase) if blocked_phase else None,
        "blockers": _string_list(current.get("blockers")),
        "issues": _string_list(current.get("issues")),
        "review_issue": str(review_issue) if review_issue else None,
        "candidate_ids": _string_list(current.get("candidate_ids")),
        "selected_candidate_ids": _string_list(current.get("selected_candidate_ids")),
        "created_at": utc_text(created),
        "updated_at": utc_text(updated),
        "activity_age": age_text(updated, now),
        "cycle_count": len(cycles),
        "active_cycle_count": len(active),
        "throughput": integration_throughput(cycles, now),
    }


def _compact_values(values: list[str], limit: int) -> str:
    shown = values[:limit]
    suffix = f" +{len(values) - limit}" if len(values) > limit else ""
    return ", ".join(shown) + suffix


def coordinator_markdown(status: dict[str, object]) -> list[str]:
    phase = str(status["phase"])
    if status.get("blocked_phase"):
        phase += f" ({status['blocked_phase']})"
    parts = [
        f"`{status['cycle_id']}`",
        f"phase `{phase}`",
        f"status `{status['status']}`",
    ]
    if status.get("review_issue"):
        parts.append(f"review `{status['review_issue']}`")
    issues = list(status.get("issues") or [])
    if issues:
        parts.append("issues " + _compact_values(issues, 4))
    parts.append(f"updated {status.get('activity_age', 'unknown')}")
    if int(status.get("active_cycle_count") or 0) > 1:
        parts.append(f"{status['active_cycle_count']} active cycles")
    throughput = status.get("throughput") or {}
    if isinstance(throughput, dict):
        parts.append(
            "integrated today "
            f"{int(throughput.get('promotions_today') or 0)}/{int(throughput.get('daily_target') or 12)} promotions"
            f" ({int(throughput.get('accepted_candidates_today') or 0)} candidates)"
        )
    lines = ["", "## Integration coordinator", "", " · ".join(parts)]
    blockers = list(status.get("blockers") or [])
    if blockers:
        lines.extend(["", "Blockers: " + _compact_values(blockers, 2)])
    return lines


def markdown(
    records: list[dict[str, str | None]],
    logs_root: Path,
    coordinator: dict[str, object] | None = None,
) -> str:
    generated = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    lines = [
        "# Symphony agent status",
        "",
        f"Generated: {generated}  ",
        f"Logs: `{logs_root}`",
        "",
        "One row per agent lane. Historical run outcomes are separate from dispatch scans in the last 15 minutes; scans are not agent invocations. Stale log events are not evidence that an agent is currently running.",
        "",
        "| Agent | Last run (UTC) | Run issue | Last run outcome | Dispatch activity (15m) | Last activity (UTC) | Age | Freshness |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    if records:
        for record in records:
            values = [record["agent"], record["last_run"] or "—", record["last_run_issue"] or "—", record["outcome"] + " · " + str(record["detail"]), record["dispatch_summary"], record["last_activity"] or "—", record["activity_age"], record["freshness"]]
            lines.append("| " + " | ".join(str(value).replace("|", "\\|").replace("\n", " ") for value in values) + " |")
    else:
        lines.append("| — | — | — | no logs found | — | — | — | unknown |")
    if coordinator:
        lines.extend(coordinator_markdown(coordinator))
    lines.extend(["", "Refresh with `./scripts/agents-status`.", ""])
    return "\n".join(lines)


def main() -> int:
    args = parse_args()
    logs_root = args.logs_root.expanduser().resolve()
    records = summarize_lanes(collect_events(logs_root))
    root = coordinator_root()
    coordinator = coordinator_status(root) if root is not None else None
    if args.json:
        payload: dict[str, object] = {"logs_root": str(logs_root), "agents": records}
        if coordinator:
            payload["coordinator"] = coordinator
        print(json.dumps(payload, indent=2))
        return 0

    output = args.output.expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    content = markdown(records, logs_root, coordinator)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=output.parent, delete=False) as handle:
            handle.write(content)
            temp_path = Path(handle.name)
        temp_path.replace(output)
    finally:
        if temp_path and temp_path.exists():
            temp_path.unlink()
    print(f"Updated {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
