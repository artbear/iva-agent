"""One short SQLite write transaction per command, including all shadow deliveries."""
import os
import sqlite3
from contextlib import contextmanager

from adapters import tasks, telegram
from evidence import ACTIONS, classify, transition
from policy import CLOSED, DAY, HOUR, daylight, deadline_slots, follow_execution, instant, next_slot, waiting
import delivery

SCHEMA = """
CREATE TABLE IF NOT EXISTS run(
    id INTEGER PRIMARY KEY CHECK(id=1), started INTEGER NOT NULL,
    ends INTEGER NOT NULL, through INTEGER
);
CREATE TABLE scan(
    slot INTEGER PRIMARY KEY, queued INTEGER NOT NULL, cutoff INTEGER, imported INTEGER,
    reason TEXT, tracked INTEGER, checked INTEGER
);
CREATE TABLE IF NOT EXISTS incident(
    id INTEGER PRIMARY KEY, priority TEXT NOT NULL CHECK(priority IN ('P0','P1','P2')),
    type TEXT NOT NULL, title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 80),
    created_at INTEGER NOT NULL, detected_at INTEGER NOT NULL,
    reaction_status TEXT CHECK(reaction_status IN
      ('WAITING','ACKNOWLEDGED','ANSWERED','SNOOZED','DISMISSED')),
    execution_status TEXT NOT NULL CHECK(execution_status IN
      ('NOT_REQUIRED','OPEN','IN_PROGRESS','DELEGATED','WAITING_EXTERNAL','DONE','CANCELLED')),
    notification_count INTEGER NOT NULL DEFAULT 0, last_notification INTEGER,
    next_notification INTEGER, reaction_at INTEGER, accepted_at INTEGER, reaction_evidence INTEGER REFERENCES evidence,
    snooze_until INTEGER, resume_status TEXT, task_id INTEGER UNIQUE, task_state TEXT, task_due TEXT,
    deadline TEXT, execution_at INTEGER, version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS pending ON incident(next_notification);
CREATE TABLE IF NOT EXISTS source(
    source TEXT NOT NULL, chat INTEGER NOT NULL, message_id INTEGER NOT NULL,
    incident_id INTEGER NOT NULL REFERENCES incident, created_at INTEGER NOT NULL,
    topic INTEGER, part INTEGER NOT NULL, checked_through INTEGER,
    PRIMARY KEY(source,chat,message_id,part)
);
CREATE TABLE IF NOT EXISTS evidence(
    id INTEGER PRIMARY KEY, incident_id INTEGER NOT NULL REFERENCES incident,
    chat INTEGER NOT NULL, message_id INTEGER NOT NULL, at INTEGER NOT NULL,
    recorded_at INTEGER NOT NULL, kind TEXT NOT NULL, decision TEXT NOT NULL,
    attachment INTEGER NOT NULL, UNIQUE(incident_id,chat,message_id,kind,decision)
);
CREATE TABLE IF NOT EXISTS delivery(
    incident_id INTEGER NOT NULL REFERENCES incident, batch TEXT NOT NULL,
    scheduled_at INTEGER NOT NULL, calculated_at INTEGER NOT NULL, reasons TEXT NOT NULL,
    superseded INTEGER NOT NULL DEFAULT 0, verified_at INTEGER, PRIMARY KEY(incident_id,batch)
);
"""


def start(path, now, days):
    if days not in (2, 3):
        raise ValueError("shadow duration must be 2 or 3 days")
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    db = sqlite3.connect(path)
    try:
        db.executescript(SCHEMA)
        with db:
            db.execute("INSERT INTO run VALUES (1, ?, ?, NULL)", (now, now + days * DAY))
    finally:
        db.close()


@contextmanager
def transaction(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def one(db, sql, *args):
    return db.execute(sql, args).fetchone()


def incident(db, iid):
    row = one(db, "SELECT * FROM incident WHERE id=?", iid)
    if not row:
        raise ValueError("unknown incident")
    return row


def update(db, iid, now, **fields):
    # All field names here are internal constants, never keys from the input.
    before = incident(db, iid)
    row = dict(before)
    row.update(fields)
    fields["next_notification"] = next_slot(row, max(now - 1, row["last_notification"] or 0))
    if (row["priority"] == "P1" and row["deadline"] != before["deadline"]
            and len(row["deadline"] or "") > 10 and follow_execution(row)
            and row["reaction_status"] not in {"SNOOZED", "DISMISSED"}):
        early, due, _ = deadline_slots(row["deadline"], "P1")
        if early < now < due and daylight(due, "P1") != due and daylight(now, "P1") == now:
            fields["next_notification"] = now
    if (row["priority"] == "P0" and not before["accepted_at"] and row["accepted_at"]
            and not waiting(row) and row["reaction_status"] != "SNOOZED"
            and row["execution_status"] not in CLOSED):
        fields["next_notification"] = row["accepted_at"] + HOUR
    # A progress update must not erase a due check on recovery.
    if (before["next_notification"] and before["next_notification"] <= now
            and row["priority"] == before["priority"]
            and row["reaction_status"] not in {"SNOOZED", "DISMISSED"}
            and (waiting(before) and waiting(row)
                 or row["priority"] == "P0" and before["accepted_at"]
                 and row["execution_status"] not in CLOSED)):
        fields["next_notification"] = before["next_notification"]
    sets = ", ".join(f"{key}=?" for key in fields)
    db.execute(f"UPDATE incident SET {sets}, version=version+1 WHERE id=?", (*fields.values(), iid))


def record(db, iid, now, kind, decision, at, chat, mid, attachment=False):
    return one(db, """INSERT INTO evidence
        (incident_id,recorded_at,kind,decision,at,chat,message_id,attachment)
        VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING RETURNING id""",
        iid, now, kind, decision, at, chat, mid, int(attachment))


def sync_tasks(db, path, now):
    completed = tasks.completed(path.with_name("task-proof.sqlite3"))
    for tid, created, due, state in tasks.snapshot(path):
        row = one(db, "SELECT * FROM incident WHERE task_id=?", tid)
        if not row:
            if state != "open":
                continue
            iid = db.execute("""INSERT INTO incident
                (priority,type,title,created_at,detected_at,execution_status,task_id)
                VALUES ('P2','task',?,?,?,'OPEN',?)""",
                (f"Tasks #{tid}", created, now, tid)).lastrowid
        else:
            iid = row["id"]
            at = completed.get(tid)
            if (state == "done" and at and max(row["detected_at"], row["execution_at"] or 0) <= at <= now
                    and row["execution_status"] not in CLOSED):
                record(db, iid, now, "task-proof", "done", at, 0, tid)
                update(db, iid, now, execution_status="DONE", execution_at=at,
                       task_state=state, task_due=due)
                delivery.reconcile(db, incident(db, iid), at)
                continue
            if row["task_state"] == state and row["task_due"] == due:
                continue
        # A done flag alone cannot satisfy task-proof.
        changes = {"deadline": due} if not row or row["task_due"] != due else {}
        update(db, iid, now, task_state=state, task_due=due, **changes)
        record(db, iid, now, "task", state, now, 0, incident(db, iid)["version"])


def source(db, chat, mid, part):
    return one(db, "SELECT * FROM source WHERE source='telegram' AND chat=? AND message_id=? AND part=?",
               chat, mid, telegram.number(part))


def register(db, q, messages, now):
    cid, mid = q["chat_id"], q["id"]
    msg = messages[cid, mid]
    if msg["out"] is not False or q["type"] not in {"question", "approval", "request", "incident"}:
        raise ValueError("expected an incoming question/request/incident")
    part = q.get("part", 1)
    old = source(db, cid, mid, part)
    tid = telegram.number(q["task_id"]) if "task_id" in q else None
    task = one(db, "SELECT * FROM incident WHERE task_id=?", tid)
    if tid and not task:
        raise ValueError("unknown open task")
    target = telegram.number(q["same_as"]) if "same_as" in q else None
    if old:
        if target and target != old["incident_id"]:
            raise ValueError("conflicting sources")
        target = old["incident_id"]
    if task and target and task["id"] != target:
        # A task created after detection has its own temporary projection. Keep its audit trail.
        row = incident(db, target)
        if (task["type"] != "task" or task["execution_status"] != "OPEN"
                or row["task_id"] or row["type"] == "task"
                or row["reaction_status"] == "DISMISSED"
                or row["execution_status"] in {"DONE", "CANCELLED"}):
            raise ValueError("conflicting task links")
        update(db, task["id"], now, task_id=None, task_state="linked", execution_status="NOT_REQUIRED")
        record(db, task["id"], now, "linked_to", "incident", now, 0, target)
        update(db, target, now, task_id=tid, task_state=task["task_state"], task_due=task["task_due"],
               deadline=task["deadline"] or row["deadline"],
               execution_status="OPEN" if row["execution_status"] == "NOT_REQUIRED" else row["execution_status"])
        record(db, target, now, "linked_task", "task", now, 0, tid)
    if old:
        row = incident(db, old["incident_id"])
        if q["priority"] == "P0" and row["priority"] != "P0" and row["reaction_status"] == "WAITING":
            update(db, row["id"], now, priority="P0", detected_at=now,
                   execution_status="OPEN" if row["execution_status"] == "NOT_REQUIRED" else row["execution_status"])
            record(db, row["id"], now, "priority", "P0", now, cid, mid)
        return
    linked = target is not None or task is not None
    if linked:
        iid = target or task["id"]
        row = incident(db, iid)
        if row["type"] == "task":
            if row["task_state"] != "open" or row["execution_status"] != "OPEN":
                raise ValueError("inactive task")
            update(db, iid, now, priority=q["priority"], title=q["title"], type=q["type"],
                   created_at=msg["at"], detected_at=now, reaction_status="WAITING")
    else:
        status = "OPEN" if q["type"] in {"incident", "request"} or q["priority"] == "P0" else "NOT_REQUIRED"
        iid = db.execute("""INSERT INTO incident
            (priority,type,title,created_at,detected_at,reaction_status,execution_status)
            VALUES(?,?,?,?,?,'WAITING',?)""",
            (q["priority"], q["type"], q["title"], msg["at"], now, status)).lastrowid
        update(db, iid, now)
    db.execute("INSERT INTO source VALUES ('telegram',?,?,?,?,?,?,NULL)",
               (cid, mid, iid, msg["at"], msg["topic"], part))
    record(db, iid, now, "source", "linked" if linked else "registered", msg["at"], cid, mid)


def apply_event(db, e, messages, now):
    chat, mid = e["chat_id"], e["id"]
    if "part" not in e and one(db, """SELECT 1 FROM source WHERE chat=? AND message_id=?
                                     AND part<>1""", chat, e["question_id"]):
        raise ValueError("specify which part the evidence addresses")
    src = source(db, chat, e["question_id"], e.get("part", 1))
    if not src or mid == src["message_id"]:
        raise ValueError("missing question or invalid evidence")
    row = incident(db, src["incident_id"])
    iid = row["id"]
    msg = messages[chat, mid]
    decision = classify(src, msg, e)
    if one(db, """SELECT 1 FROM evidence WHERE incident_id=? AND chat=? AND message_id=?
                  AND kind=? AND decision=?""", iid, chat, mid, e["kind"], decision):
        return
    if decision in {"accepted", "partial", "delegated", "external", "proof", "promise"}:
        if row["execution_at"] and msg["at"] < row["execution_at"]:
            # task-proof may have recorded completion after this Telegram reply.
            decision = "answer" if decision == "proof" and e.get("answers_question") is True else "stale"
    if row["reaction_at"] and msg["at"] < row["reaction_at"]:
        # A later acknowledgement does not invalidate a substantive reply.
        if decision == "ack" or (decision == "answer" and row["reaction_status"] == "ANSWERED"):
            decision = "stale"
    proof = record(db, iid, now, e["kind"], decision, msg["at"], chat, mid, msg["attachment"])
    if not proof or decision not in ACTIONS:
        return
    changes = transition(row, decision, e)
    if (row["reaction_status"] != "DISMISSED" and row["accepted_at"] is None
            and decision not in {"ack", "proof"}):
        changes["accepted_at"] = msg["at"]
    if changes:
        if "execution_status" in changes or "deadline" in changes:
            changes["execution_at"] = msg["at"]
        if "reaction_status" in changes or "resume_status" in changes:
            changes.update(reaction_at=msg["at"], reaction_evidence=proof["id"])
        update(db, iid, now, **changes)
        delivery.reconcile(db, incident(db, iid), msg["at"],
                           answered=decision != "proof" or e.get("answers_question") is True,
                           completed=decision == "proof" and "execution_status" in changes)


def observe(db, packet, now):
    cutoff = packet["through"]
    through = cutoff // 1000 if type(cutoff) is int else instant(cutoff)
    if type(cutoff) is int and len(str(cutoff)) != 13:
        raise ValueError("expected Unix milliseconds")
    if through > now:
        raise ValueError("future observation")
    messages = telegram.history(packet["chats"], through)
    for q in packet["questions"]:
        register(db, q, messages, now)
    tracked = {r["chat"] for r in active_sources(db)}
    for e in sorted(packet["events"], key=lambda e: (messages[e["chat_id"], e["id"]]["at"], e["id"])):
        apply_event(db, e, messages, now)
    complete = packet.get("complete") is True
    checked = set(packet.get("checked", []))
    if any(type(cid) is not int or not cid for cid in checked):
        raise ValueError("invalid checked chat")
    reason = "complete" if complete else packet.get("reason", "partial")
    if not complete and reason not in {"partial", "scope", "limit", "error", "flood", "timeout"}:
        raise ValueError("unknown scan reason")
    if complete:
        db.execute("UPDATE run SET through=max(coalesce(through,0),?)", (through,))
    db.executemany("""UPDATE source SET checked_through=max(coalesce(checked_through,0),?)
                      WHERE chat=? AND created_at<=?""", [(through, cid, through) for cid in checked])
    db.execute("""UPDATE scan SET cutoff=?,imported=?,reason=?,tracked=?,checked=?
                  WHERE slot=(SELECT max(slot) FROM scan WHERE queued<=?)
                  AND (cutoff IS NULL OR cutoff<?)""",
               (through, now, reason, len(tracked), len(checked & tracked), through, through))


def active_sources(db):
    for row in db.execute("""SELECT i.*,s.chat,s.message_id,s.topic,s.part,s.checked_through,
                                    s.created_at AS sent,
                                    EXISTS(SELECT 1 FROM delivery d WHERE d.incident_id=i.id
                                       AND d.superseded=0 AND d.verified_at IS NULL
                                       AND d.calculated_at>coalesce(s.checked_through,0)) AS unchecked
                             FROM incident i JOIN source s ON s.incident_id=i.id
                             WHERE reaction_status!='DISMISSED'"""):
        if row["unchecked"] or waiting(row) or row["reaction_status"] == "SNOOZED" or follow_execution(row):
            yield row


def queue(db, run, now):
    slot = now // 1800
    db.execute("INSERT OR IGNORE INTO scan(slot,queued) VALUES (?,?)", (slot, now))
    previous = one(db, "SELECT * FROM scan WHERE slot<? ORDER BY slot DESC LIMIT 1", slot)
    # Discovery uses tg-half's native per-chat cursors. Only replay missed imports.
    result = {"active": True, "through": run["through"] or run["started"] - 1800}
    if previous and previous["imported"] is None:
        last = one(db, "SELECT max(cutoff) FROM scan WHERE slot<?", slot)[0]
        result["retry_since"] = last or result["through"]
    items = []
    for row in active_sources(db):
        item = {key: row[key] for key in ("id", "title", "chat", "message_id", "topic", "part",
                                          "reaction_status", "execution_status", "task_id", "deadline")
                if row[key] is not None}
        item["since"] = max(row["sent"] - 1, (row["checked_through"] or 0) - 60)
        items.append(item)
    # Tasks and task-proof already supply descriptions in the same tg-half turn.
    items.extend(dict(r) for r in db.execute(
        "SELECT task_id FROM incident WHERE type='task' AND task_state='open' AND execution_status='OPEN'"))
    result["items"] = items
    return result


def owner(db, command, now):
    iid = telegram.number(command["incident"])
    row = incident(db, iid)
    action = command["action"]
    key = telegram.number(command["owner_message_id"])
    ref = record(db, iid, now, "owner", action, now, 0, key)
    if not ref:
        return
    if action in {"false_wait", "missed_reaction", "correct"}:
        return
    if action == "snooze":
        until = instant(command["until"])
        if until <= now or row["reaction_status"] in (None, "DISMISSED"):
            raise ValueError("need active question and future snooze")
        update(db, iid, now, reaction_status="SNOOZED", snooze_until=until,
               resume_status=row["resume_status"] or row["reaction_status"])
    elif action == "dismiss":
        update(db, iid, now, reaction_status="DISMISSED", snooze_until=None, resume_status=None,
               reaction_at=now, reaction_evidence=ref["id"],
               execution_status="CANCELLED" if row["execution_status"] not in CLOSED else row["execution_status"])
    elif action in {"confirm", "cancel"} and row["execution_status"] not in CLOSED:
        update(db, iid, now, execution_status="DONE" if action == "confirm" else "CANCELLED")
    else:
        raise ValueError("invalid owner decision")


def process(path, command, now, payload=None):
    with transaction(path) as db:
        run = one(db, "SELECT * FROM run")
        if not run["started"] <= now < run["ends"]:
            return {"active": False}
        if command in {"queue", "observe"}:
            sync_tasks(db, path.with_name("tasks.json"), now)
        if command == "observe":
            observe(db, payload, now)
        elif command == "owner":
            owner(db, payload, now)
        elif command not in {"tick", "queue"}:
            raise ValueError("invalid command")
        if command == "queue":
            return queue(db, run, now)
        delivery.tick(db, now)
        if command == "observe":
            delivery.verify(db, now)
        return {"active": True}
