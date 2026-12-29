"""Read-only, reproducible soak metrics. Run against a consistent SQLite backup."""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter, defaultdict
from math import ceil
from statistics import median
from pathlib import Path


def _cost(events):
    values = [event["estimated_cost_usd"] for event in events]
    return sum(values) if values and None not in values else None


def _planner_calls(audit):
    """Provider calls within one active turn. A second resolution is not a network retry."""
    resolved = False
    for key in ("intent_audit", "outcome_audit"):
        for entry in audit.get(key) or []:
            if not isinstance(entry, dict):
                continue
            phase = entry.get("phase")
            if phase not in ("intent_generation", "ordinary_travel", "outcome", "destination_profiles"):
                continue
            if phase == "outcome":
                if resolved:
                    phase = "outcome_repeat"
                resolved = True
            telemetry = entry.get("telemetry")
            yield phase, telemetry.get("duration_ms") if isinstance(telemetry, dict) else None


def _distribution(measurements):
    values = sorted(v for v in measurements if type(v) in (int, float) and v >= 0)
    return {"n": len(values), "missing": len(measurements) - len(values),
            "p50": median(values) if values else None,
            "p95": values[ceil(.95 * len(values)) - 1] if values else None}


def _performance(turns, usage, jobs):
    paths, initial_paths = Counter(), Counter()
    phases = defaultdict(list)
    previews = Counter()
    planner_calls = defaultdict(list)
    for turn in turns:
        try:
            snapshot = json.loads(turn["context_snapshot"] or "{}")
        except (ValueError, TypeError):
            snapshot = {}
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        if (turn.get("content") or "").strip():
            preview = snapshot.get("server_preview")
            if isinstance(preview, dict):
                status = {True: "preserved", False: "changed", None: "missing"}
                previews[status.get(preview.get("prefix_preserved"), "unmeasured")] += 1
            else:
                previews["unmeasured"] += 1
        planner = snapshot.get("turn_planner") or {}
        audit = planner.get("telemetry") or {}
        for phase, duration in _planner_calls(audit):
            planner_calls[phase].append(duration)
        owner = audit.get("outcome_owner") or "unknown"
        paths[owner] += 1
        initial_paths[audit.get("initial_outcome_owner") or owner] += 1
        for phase, ms in (snapshot.get("stage_timings") or {}).items():
            if isinstance(ms, (int, float)):
                phases[phase].append(ms)
    timings = {
        phase: {"n": len(values), "p50": median(values),
                "p95": sorted(values)[ceil(.95 * len(values)) - 1]}
        for phase, values in phases.items()
    }
    by_role, by_job = defaultdict(list), defaultdict(Counter)
    for event in usage:
        by_role[event["model_role"] or "unknown"].append(event)
    for job in jobs:
        by_job[job["job_type"]][job["status"]] += 1
    roles = {}
    for role, calls in by_role.items():
        requests = sum(call["request_count"] for call in calls)
        roles[role] = {
            "requests": requests, "retries": requests - len(calls),
            "statuses": dict(Counter(call["status"] for call in calls)),
            "estimated_usd": _cost(calls),
            "unpriced_events": sum(call["estimated_cost_usd"] is None for call in calls),
            **{key: sum(call[key] for call in calls) for key in ("input_tokens", "output_tokens")},
            "recorded_duration_ms": sum(call["duration_ms"] or 0 for call in calls),
            "missing_durations": sum(call["duration_ms"] is None for call in calls),
        }
    return {"outcome_paths": dict(paths), "initial_paths": dict(initial_paths),
            "active_planner_calls_ms": {k: _distribution(v) for k, v in planner_calls.items()},
            "server_preview": dict(previews), "timings": timings, "roles": roles, "jobs": dict(by_job)}


def metrics(path: Path, campaign_id: str | None = None) -> dict:
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        campaigns = [row[0] for row in conn.execute("SELECT id FROM campaigns")]
        if campaign_id is None:
            if len(campaigns) != 1:
                raise ValueError("Specify --campaign when the database does not contain exactly one campaign")
            campaign_id = campaigns[0]

        def rows(sql):
            return [dict(row) for row in conn.execute(sql, (campaign_id,))]

        turns = rows("SELECT id,content,context_snapshot,created_at FROM turns WHERE campaign_id=? AND role='assistant' "
                     "AND status='active' ORDER BY created_at,id")
        runs = rows("SELECT id,status,error,created_at FROM generation_runs WHERE campaign_id=? ORDER BY created_at,id")
        jobs = rows("SELECT job_type,status FROM post_turn_jobs WHERE campaign_id=?")
        usage = rows("SELECT * FROM llm_usage_events WHERE campaign_id=? ORDER BY created_at,id")
        facts = rows("SELECT f.*,p.subject_entity_id FROM facts f LEFT JOIN fact_memory_profiles p ON p.fact_id=f.id "
                     "WHERE f.campaign_id=? AND f.is_current=1")
        beliefs = rows("SELECT b.* FROM beliefs b JOIN entities e ON e.id=b.character_id WHERE e.campaign_id=?")
        scenes = rows("SELECT s.id,l.location_id FROM scenes s LEFT JOIN scene_location_links l ON l.scene_id=s.id "
                      "WHERE s.campaign_id=?")
        characters = rows("SELECT id,canonical_name FROM entities WHERE campaign_id=? AND entity_type='character'")
        validations = rows("SELECT status FROM narration_validation_runs WHERE campaign_id=?")
        blocks = []
        for start in range(0, len(turns), 50):
            group = turns[start:start + 50]
            begin = turns[start - 1]["created_at"] if start else ""
            end = group[-1]["created_at"]
            group_runs = [run for run in runs if begin < run["created_at"] <= end]
            # Include calls finishing after the assistant timestamp through run identity.
            ids = {run["id"] for run in group_runs}
            assistants = {turn["id"] for turn in group}
            events = [event for event in usage if event["generation_run_id"] in ids
                      or (not event["generation_run_id"] and event["assistant_turn_id"] in assistants)]
            cost = _cost(events)
            blocks.append({"gm_from": start + 1, "gm_to": start + len(group), "runs": len(group_runs),
                "input_per_run": round(sum(event["input_tokens"] or 0 for event in events) / max(1,len(group_runs))),
                "usd_per_run": round(cost / len(group_runs), 8) if cost is not None and group_runs else None,
                "avg_gm_chars": round(sum(len(turn["content"]) for turn in group) / len(group))})
        return {"database": str(path), "campaign_id": campaign_id, "gm": len(turns),
            "runs": dict(Counter(run["status"] for run in runs)),
            "input_tokens": sum(event["input_tokens"] or 0 for event in usage),
            "output_tokens": sum(event["output_tokens"] or 0 for event in usage),
            "estimated_usd": _cost(usage),
            **_performance(turns, usage, jobs),
            "current_facts": len(facts), "unbound_current_facts": sum(not fact["subject_entity_id"] for fact in facts),
            "physical_position_facts": sum(fact["predicate"] in {"holder","location"} for fact in facts),
            "beliefs": len(beliefs), "current_beliefs": sum(bool(belief["is_current"]) for belief in beliefs),
            "superseded_beliefs": sum(bool(belief["superseded_by"]) for belief in beliefs),
            "scenes": len(scenes), "scenes_by_location": dict(Counter(scene["location_id"] for scene in scenes)),
            "characters": characters, "validation_statuses": dict(Counter(v["status"] for v in validations)),
            "blocks": blocks,
            "caveat": "Scene count includes intentional visits. Character count alone cannot prove duplicate identity."}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--campaign")
    args = parser.parse_args()
    print(json.dumps(metrics(args.database,args.campaign),ensure_ascii=False,indent=2))
