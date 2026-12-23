"""Projection of get_history results supplied by tg-half. No Telegram client."""
from policy import instant


def number(value):
    if type(value) is not int or value <= 0:
        raise ValueError("positive integer id required")
    return value


def history(chats, through):
    messages = {}
    for chat in chats:
        cid = chat["chat_id"]
        if type(cid) is not int or not cid:
            raise ValueError("numeric chat_id required")
        for raw in chat["results"]:
            key = cid, number(raw["id"])
            at = instant(raw["date"])
            if at > through or key in messages:
                raise ValueError("duplicate or future message")
            messages[key] = dict(
                at=at, out=raw.get("out"), topic=number(raw["topic_id"]) if raw.get("topic_id") is not None else None,
                attachment=bool(raw.get("media") or raw.get("has_media")),
            )
    return messages
