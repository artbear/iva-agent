"""Shadow journal only. One logical envelope per priority and minute."""
import json

from policy import CLOSED, daylight, local, next_slot, reasons, waiting


def tick(db, now):
    due = db.execute(
        "SELECT * FROM incident WHERE next_notification <= ? ORDER BY id", (now,)
    ).fetchall()
    for record in due:
        row = dict(record)
        if daylight(now, row["priority"]) != now:
            continue
        wake = row["reaction_status"] == "SNOOZED"
        if wake:
            row.update(reaction_status=row["resume_status"], resume_status=None, snooze_until=None)
        brief = (local(now).hour, local(now).minute) in {(8, 0), (18, 30)}
        if row["priority"] == "P2" and not brief:
            # Missed digest: P2 must never cause a standalone notification.
            db.execute("UPDATE incident SET next_notification=?,version=version+1 WHERE id=?",
                       (next_slot(record, now), row["id"]))
            continue
        labels = reasons(row, now // 60 * 60 if brief else now)
        if wake:
            labels.append("resume")
        if brief:
            labels.append("brief")
        batch = f"{now // 60}:{row['priority']}"
        inserted = db.execute(
            """INSERT INTO delivery(incident_id, batch, scheduled_at, calculated_at, reasons)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
            (row["id"], batch, row["next_notification"], now, json.dumps(labels)),
        )
        db.execute(
            """UPDATE incident SET notification_count=notification_count+?, last_notification=?,
               next_notification=?, reaction_status=?, resume_status=?, snooze_until=?,
               version=version+1 WHERE id=?""",
            (inserted.rowcount, now, next_slot(row, now), row["reaction_status"], row["resume_status"],
             row["snooze_until"], row["id"]),
        )


def reconcile(db, row, at):
    """Retroactively invalidate tentative ticks between get_history snapshots."""
    if waiting(row):
        return
    changed = False
    for item in db.execute("""SELECT batch,reasons FROM delivery
                            WHERE incident_id=? AND calculated_at>=? AND superseded=0""",
                           (row["id"], at)).fetchall():
        labels = json.loads(item["reasons"])
        if row["execution_status"] not in CLOSED:
            if "reaction" not in labels:
                continue
            # A late answer cancels only the response reminder in a combined digest.
            if "brief" in labels and set(labels) & {"execution", "advance", "due", "overdue"}:
                labels.remove("reaction")
                db.execute("UPDATE delivery SET reasons=? WHERE incident_id=? AND batch=?",
                           (json.dumps(labels), row["id"], item["batch"]))
                continue
        db.execute("UPDATE delivery SET superseded=1 WHERE incident_id=? AND batch=?",
                   (row["id"], item["batch"]))
        changed = True
    if changed:
        db.execute("""UPDATE incident SET (notification_count,last_notification)=(
                       SELECT count(*),max(calculated_at) FROM delivery
                       WHERE incident_id=? AND superseded=0) WHERE id=?""",
                   (row["id"], row["id"]))
