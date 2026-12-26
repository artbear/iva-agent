"""Offline evaluation. A late observation is a candidate, not a human verdict."""
import json
from collections import defaultdict

from registry import one, transaction
from policy import instant, local, needs_review


def compare_turns(data, window, reminder_id, baseline_from):
    """Match completed tg-half turns by model and half hour of the day."""
    since = instant(baseline_from)
    start, end = window["started"], window["ends"]
    if since >= start or not reminder_id:
        raise ValueError("need a reminder id and a baseline before the shadow")
    requested, completed = set(), set()
    needle = json.dumps(reminder_id).encode()
    for path in (data / "trace").glob("*.jsonl"):
        if not local(since).date().isoformat() <= path.stem <= local(end).date().isoformat():
            continue
        with path.open("rb") as stream:
            for line in stream:
                if needle not in line and b'turn.completed' not in line:
                    continue
                entry = json.loads(line)
                if entry["source"] != "http":
                    continue
                key = (entry["session"], entry["turn"])
                if entry["name"] == "actions.requested" and needle in line:
                    requested.add(key)
                elif entry["name"] == "turn.completed":
                    completed.add(key)
    turns = requested & completed
    usage = {}
    with (data / "usage.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            step = json.loads(line)
            key = (step["sessionId"], step["turnId"])
            if key not in turns or step["source"] != "reminder":
                continue
            at = instant(step["ts"])
            first, total, models = usage.get(key, (at, 0, set()))
            models.add(step["model"])
            usage[key] = (min(first, at), total + step["total"], models)
    baseline, shadow = defaultdict(list), defaultdict(list)
    for at, total, models in usage.values():
        if since <= at < end and len(models) == 1:
            slot = (next(iter(models)), (at // 1800) % 48)
            (baseline if at < start else shadow)[slot].append(total)
    # Weight the baseline with the actual mix of matched shadow slots.
    common = baseline.keys() & shadow.keys()
    count = sum(len(shadow[k]) for k in common)
    expected = sum(sum(baseline[k]) / len(baseline[k]) * len(shadow[k]) for k in common)
    actual = sum(sum(shadow[k]) for k in common)
    return {"baseline_turns": sum(map(len, baseline.values())),
            "shadow_turns": sum(map(len, shadow.values())),
            "shadow_total": sum(map(sum, shadow.values())), "matched_shadow_turns": count,
            "matched_slots": len(common),
            "extra_per_turn": (actual - expected) / count if count else None,
            "change_percent": round(100 * (actual / expected - 1), 2) if expected else None}


def token_delta(log, samples):
    """Compare matched sets of tg-half turns by (sessionId, turnId)."""
    cohorts = {k: {tuple(pair) for pair in samples[k]} for k in ("baseline", "shadow")}
    wanted = cohorts["baseline"] | cohorts["shadow"]
    if not all(cohorts.values()) or cohorts["baseline"] & cohorts["shadow"]:
        raise ValueError("need disjoint, nonempty turn samples")
    totals = defaultdict(int)
    with log.open(encoding="utf-8") as stream:
        for line in stream:
            step = json.loads(line)
            key = (step["sessionId"], step["turnId"])
            if key in wanted:
                totals[key] += step["total"]
    if wanted != set(totals):
        raise ValueError("missing usage for sampled turns")
    mean = {k: sum(totals[t] for t in turns) / len(turns) for k, turns in cohorts.items()}
    return {"mean": mean, "turns": {k: len(v) for k, v in cohorts.items()},
            "extra_per_turn": mean["shadow"] - mean["baseline"],
            "estimated_extra": (mean["shadow"] - mean["baseline"]) * len(cohorts["shadow"]),
            "change_percent": round(100 * (mean["shadow"] / mean["baseline"] - 1), 2)
            if mean["baseline"] else None}


def report(path, samples=None, compare=None):
    with transaction(path) as db:
        questions = [dict(row) for row in db.execute("""
            SELECT id,priority,type,title,detected_at,accepted_at,reaction_status,execution_status,
                   notification_count,next_notification,task_id,task_state,deadline
            FROM incident ORDER BY id""")]
        batches = [dict(row) for row in db.execute("""
            SELECT batch,incident_id,scheduled_at,calculated_at,reasons,verified_at,
                   CASE WHEN superseded THEN 'superseded'
                        WHEN verified_at IS NULL THEN 'pending'
                        ELSE 'observed' END AS status
            FROM delivery ORDER BY calculated_at,incident_id""")]
        for item in batches:
            item["reasons"] = json.loads(item["reasons"])
        audits = {k: [] for k in ("false_wait", "missed_reaction", "correct")}
        for row in db.execute("""SELECT DISTINCT decision,incident_id FROM evidence
                                  WHERE kind='owner'"""):
            if row["decision"] in audits:
                audits[row["decision"]].append(row["incident_id"])
        late = sorted({d["incident_id"] for d in batches if d["status"] == "superseded"})
        scans = [dict(r) for r in db.execute("SELECT * FROM scan ORDER BY slot")]
        pending = {d["batch"] for d in batches if d["status"] == "pending"}
        active = {d["batch"] for d in batches if d["status"] != "superseded"}
        result = {
            "window": dict(one(db, "SELECT * FROM run")),
            "scans": scans,
            "missing_imports": [s["queued"] for s in scans if s["imported"] is None],
            "task_review": [r["id"] for r in questions if needs_review(r)],
            "pending_checks": sum(d["status"] == "pending" for d in batches),
            "verified_batches": len(active - pending),
            "detected_questions": sum(r["type"] != "task" for r in questions),
            "incidents": questions,
            "shadow_batches": len(active),
            "repeats": sum(max(0, r["notification_count"] - 1) for r in questions),
            "deliveries": batches, "reviewed": audits, "late_candidates": late,
            "timer_tokens": 0,
            "tg_half_token_delta": None,
        }
    if compare:
        result["tg_half_token_delta"] = compare_turns(path.parent, result["window"], *compare)
    elif samples is not None:
        result["tg_half_token_delta"] = token_delta(path.with_name("usage.jsonl"), samples)
    return result
