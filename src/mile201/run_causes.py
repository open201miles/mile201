"""A start is a fact of one claim. Never infer it from task text, request IDs or current settings."""
import json
import re
from datetime import datetime, timezone

_PLAIN = frozenset({"manual", "automatic", "chat_handoff"})
_SCHEDULED = {"once": "appointment", "daily": "routine", "interval": "routine", "cron": "routine"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}")


def appointment(schedule: dict, trigger: dict, due: datetime) -> str | None:
    """Capture the original job before the task waits for a slot, an edit or a restart."""
    kind = _SCHEDULED.get(schedule.get("kind"))
    if not kind or due.utcoffset() is None:
        return None
    return json.dumps({"kind": kind, "trigger_id": trigger["id"], "trigger_revision": trigger["revision"],
                       "scheduled_for": due.astimezone(timezone.utc).isoformat()})


def plain(kind: str) -> str:
    if kind not in _PLAIN:
        raise ValueError("unrecognized run cause")
    return json.dumps({"kind": kind})


def _read(raw: str | None) -> dict | None:
    if not isinstance(raw, str) or len(raw) > 512:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("kind"), str):
        return None
    if data["kind"] in _PLAIN:
        return data if len(data) == 1 else None
    if (data["kind"] not in _SCHEDULED.values()
            or data.keys() != {"kind", "trigger_id", "trigger_revision", "scheduled_for"}
            or not isinstance(data["trigger_id"], str) or not _ID.fullmatch(data["trigger_id"])
            or type(data["trigger_revision"]) is not int or data["trigger_revision"] <= 0
            or not isinstance(data["scheduled_for"], str)):
        return None
    try:
        due = datetime.fromisoformat(data["scheduled_for"])
    except ValueError:
        return None
    return data if due.tzinfo == timezone.utc and due.isoformat() == data["scheduled_for"] else None


def scheduled(raw: str | None, trigger_id: str) -> str | None:
    value = _read(raw)
    return raw if value and value.get("trigger_id") == trigger_id else None


def receipt(raw: str | None) -> dict:
    cause = _read(raw)
    return {"start_cause": cause} if cause else {}
