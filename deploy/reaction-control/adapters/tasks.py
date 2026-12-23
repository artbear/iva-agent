"""Read-only projection of agent/tools/tasks.ts. Do not copy task bodies."""
import json
import sqlite3
from datetime import date

from adapters.telegram import number
from policy import instant


def snapshot(path):
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as stream:
        tasks = json.load(stream)
    if not isinstance(tasks, list):
        raise ValueError("invalid tasks.json")
    rows = []
    for task in tasks:
        if type(task["done"]) is not bool:
            raise ValueError("invalid done flag")
        due = task["due"]
        try:
            if due is not None:
                due = date.fromisoformat(due).isoformat()
        except ValueError:
            # Legacy relative dates require an explicit interpretation by the owner.
            due = "unknown"
        state = "removed" if task.get("removedAt") else "done" if task["done"] else "open"
        rows.append((number(task["id"]), instant(task["createdAt"]), due, state))
    return rows


def completed(path):
    """Only task-proof's confirmed plan/done pairs. Keep the proof in its own store."""
    if not path.exists():
        return {}
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return {tid: instant(at) for tid, at in db.execute("""
            SELECT d.id,d.t FROM events d JOIN events p ON p.id=d.id
            WHERE d.k='done' AND p.k='plan' AND d.ref='' AND p.ref=''
              AND length(trim(p.proof))>0 AND d.proof=p.proof AND d.t>=p.t""")}
    finally:
        db.close()
