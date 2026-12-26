"""Meaning comes from tg-half. Only linked, confident owner evidence changes state."""
from policy import CLOSED, deadline_slots

ACTIONS = {"ack", "accepted", "answer", "promise", "partial", "proof", "delegated", "external"}
OBSERVATIONS = ACTIONS | {"read", "unrelated", "uncertain"}


def classify(source, message, event):
    kind = event["kind"]
    if kind not in OBSERVATIONS:
        raise ValueError("unknown decision")
    if message["out"] is not True:
        return "not_owner"
    if message["at"] < source["created_at"]:
        return "before_question"
    if source["topic"] is not None and message["topic"] != source["topic"]:
        return "wrong_topic"
    if kind not in ACTIONS:
        return kind
    if event.get("related") is not True:
        return "uncertain"
    if event.get("via_attachment") is True and not message["attachment"]:
        return "missing_attachment"
    if kind == "proof" and event.get("full_result") is not True:
        return "unproven"
    return kind


def transition(row, kind, event):
    """Return a partial update. A promise and partial work can never prove completion."""
    changes = {}
    reaction = row["resume_status"] or row["reaction_status"]
    if reaction == "DISMISSED" or kind not in ACTIONS:
        return changes
    execution = row["execution_status"]
    if execution not in {"DONE", "CANCELLED"}:
        if kind == "accepted":
            changes["execution_status"] = "IN_PROGRESS"
        elif kind == "promise" and execution == "NOT_REQUIRED":
            changes["execution_status"] = "OPEN"
        elif kind in {"partial", "delegated", "external"}:
            changes["execution_status"] = {
                "partial": "IN_PROGRESS", "delegated": "DELEGATED", "external": "WAITING_EXTERNAL"
            }[kind]
        elif kind == "proof" and execution not in CLOSED:
            changes["execution_status"] = "DONE"
        if kind == "promise" and event.get("deadline") and not row["task_due"]:
            deadline_slots(event["deadline"], row["priority"])
            changes["deadline"] = event["deadline"]
    if kind == "answer" or (kind == "proof" and event.get("answers_question") is True
                            and reaction != "ANSWERED"):
        changes.update(reaction_status="ANSWERED", snooze_until=None, resume_status=None)
    elif reaction == "WAITING" and kind != "proof":
        key = "resume_status" if row["snooze_until"] else "reaction_status"
        changes[key] = "ACKNOWLEDGED"
    return changes
