"""Pure scheduling in Unix seconds. All wall-clock rules use Moscow time."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")
HOUR = 3600
DAY = 24 * HOUR
CLOSED = {"NOT_REQUIRED", "DONE", "CANCELLED"}


def instant(value):
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("timestamp needs a UTC offset")
    return int(dt.timestamp())


def local(at):
    return datetime.fromtimestamp(at, MSK)


def wall(day, hour, minute=0):
    return int(datetime.combine(day, time(hour, minute), MSK).timestamp())


def daylight(at, priority):
    dt = local(at)
    if priority == "P0" or 8 <= dt.hour < 23:
        return at
    return wall(dt.date(), 8) + (DAY if dt.hour >= 23 else 0)


def brief_after(at, morning_only=False):
    day = local(at).date()
    if at < wall(day, 8):
        return wall(day, 8)
    if not morning_only and at < wall(day, 18, 30):
        return wall(day, 18, 30)
    return wall(day, 8) + DAY


def deadline_slots(value, priority):
    if len(value) == 10:
        start = wall(date.fromisoformat(value), 8)
        return start - DAY, start, start + DAY
    due = instant(value)
    early = due - HOUR
    if priority != "P0" and daylight(due, priority) != due:
        early = wall(local(due).date(), 18, 30) - (DAY if local(due).hour < 8 else 0)
    return early, due, due + 1800


def waiting(row):
    return row["reaction_status"] == "WAITING" or (
        row["reaction_status"] == "ACKNOWLEDGED" and row["accepted_at"] is None
    )


def needs_review(row):
    return row["task_state"] in {"done", "removed"} and row["execution_status"] not in CLOSED


def follow_execution(row):
    if row["execution_status"] in CLOSED:
        return False
    return row["priority"] == "P0" or not needs_review(row)


def reaction_slots(row, after):
    """Fold individual P1 repeats into a nearby Brief. Never delay first detection."""
    first = daylight(row["detected_at"], row["priority"])
    morning = brief_after(first, morning_only=True)
    if row["priority"] == "P2":
        return [brief_after(after, morning_only=True)]
    brief = brief_after(after, morning_only=after >= morning)
    if first < brief <= first + 1800:
        brief = brief_after(brief, morning_only=brief >= morning)
    slots = [first, brief]
    for offset in (2 * HOUR, 4 * HOUR):
        repeat = first + offset
        if daylight(repeat, "P1") != repeat:
            continue
        brief = brief_after(repeat - 1801)
        slots.append(brief if abs(brief - repeat) <= 1800 else repeat)
    return slots


def next_slot(row, after):
    """First slot strictly after a watermark. Never replay a backlog in a loop."""
    status = row["reaction_status"]
    priority = row["priority"]
    if status == "DISMISSED":
        return None
    if status == "SNOOZED":
        if priority == "P2":
            return brief_after(max(after, row["snooze_until"] - 1), morning_only=True)
        return daylight(row["snooze_until"], priority)
    detected = row["detected_at"]
    after = max(after, detected - 1)
    executing = follow_execution(row)
    if priority == "P0":
        if waiting(row):
            for offset in (0, 900, 1800):
                if detected + offset > after:
                    return detected + offset
            anchor = detected
        elif executing:
            anchor = row["accepted_at"] or detected
        else:
            return None
        return anchor + max(1, (after - anchor) // HOUR + 1) * HOUR
    slots = reaction_slots(row, after) if waiting(row) else []
    if executing:
        if not row["deadline"]:
            slots.append(brief_after(after))
        elif row["deadline"] != "unknown":
            early, due, overdue = deadline_slots(row["deadline"], priority)
            if priority != "P2" and len(row["deadline"]) > 10:
                slots.extend(daylight(t, priority) for t in (early, due, overdue) if t >= detected)
            slots.append(brief_after(max(after, early - 1)))
    return min((s for s in slots if s > after), default=None)


def reasons(row, at):
    labels = []
    if waiting(row):
        labels.append("reaction")
        if row["priority"] == "P0":
            return labels
    if follow_execution(row):
        if row["priority"] == "P0":
            labels.append("execution")
        elif not row["deadline"]:
            if brief_after(at - 1) == at or not labels:
                labels.append("execution")
        elif row["deadline"] != "unknown":
            early, due, overdue = deadline_slots(row["deadline"], row["priority"])
            if at >= early:
                labels.append("overdue" if at >= overdue else "due" if at >= due else "advance")
    return labels
