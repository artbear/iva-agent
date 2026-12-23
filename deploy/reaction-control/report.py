"""Offline evaluation. A late observation is a candidate, not a human verdict."""
import json
from collections import defaultdict

from registry import one, transaction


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
            "estimated_extra": (mean["shadow"] - mean["baseline"]) * len(cohorts["shadow"])}


def report(path, samples=None):
    with transaction(path) as db:
        questions = [dict(row) for row in db.execute("""
            SELECT id,priority,type,title,detected_at,accepted_at,reaction_status,execution_status,
                   notification_count,next_notification,task_id,task_state,deadline
            FROM incident ORDER BY id""")]
        batches = [dict(row) for row in db.execute("""
            SELECT batch,incident_id,scheduled_at,calculated_at,reasons,
                   CASE WHEN superseded THEN 'superseded'
                        WHEN calculated_at>(SELECT coalesce(through,0) FROM run) THEN 'pending'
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
        return {
            "window": dict(one(db, "SELECT * FROM run")),
            "detected_questions": sum(r["type"] != "task" for r in questions),
            "incidents": questions,
            "shadow_batches": len({d["batch"] for d in batches if d["status"] != "superseded"}),
            "repeats": sum(max(0, r["notification_count"] - 1) for r in questions),
            "deliveries": batches, "reviewed": audits, "late_candidates": late,
            "timer_tokens": 0,
            "tg_half_token_delta": token_delta(path.with_name("usage.jsonl"), samples)
            if samples is not None else None,
        }
