"""A device role can use the one model the host already authorized, never a new endpoint."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException


def _installed_choice(config: Any, text: str) -> None:
    from clutch import Gang, Getriebe, Kupplung, StreckenAnalyse

    # Private directories disable the user's global provider catalog, preferences and exploration.
    with tempfile.TemporaryDirectory(prefix="mile201-choice-") as directory:
        root = Path(directory)
        gears = Getriebe(config_dir=root, overrides_path=root / "overrides.json")
        gears.registriere_gang(Gang("active", config.backend, config.model, 3, "mittel", 0, 0))
        selector = Kupplung(gears, config_dir=root)
        selector.set_erkundungsrate(0)
        profile = StreckenAnalyse().analysiere(text)
        selector.override(profile.typ.value, {"gang": "active", "gas": 0.1, "muster": "einzelfahrt"})
        choice = selector.einlegen(profile, vertrauenswuerdig=False)
        if (choice.ist_erkundung or choice.alternativen or choice.gang.name != "active"
                or choice.gang.provider != config.backend or choice.gang.model_id != config.model):
            raise ValueError("unapproved_model")


def _role(snapshot: dict, route: dict | None) -> tuple[str, str, str] | None:
    if route is not None:
        if route.get("status") != "resolved" or route.get("authority") != "none":
            raise ValueError("unverified_route")
        ref, rev = route["source_ref"], route["source_revision"]
        if not any(item["id"] == ref and item["source_revision"] == rev for item in snapshot["role_bindings"]):
            raise ValueError("unbound_route")
        return ref, rev, route["reason"]
    if "role_bindings" in snapshot:
        raise ValueError("missing_route")
    origin = snapshot.get("module_role_origin")
    if not origin:
        if snapshot.get("verified_module_role_source") is not None:
            raise ValueError("unresolved_role_copy")
        return None
    proof = snapshot["verified_module_role_source"]
    reference = (f"skill:{proof['skill_id']}:{origin['role_id']}" if "skill_id" in proof
                 else f"{origin['module_id']}:{origin['role_id']}")
    if "direct_source" in snapshot and reference != snapshot["direct_source"]:
        raise ValueError("unbound_source")
    if origin.get("source_revision") not in (None, proof["source_revision"]):
        raise ValueError("source_changed")
    return reference, proof["source_revision"], "explicit" if "direct_source" in snapshot else "fixed_role"


def _valid(data: dict) -> bool:
    return (
        set(data) == {"source_ref", "source_revision", "reason", "backend", "model", "controller", "selector", "id"}
        and all(isinstance(v, str) for v in data.values())
        and re.fullmatch(r"[a-zA-Z0-9._:-]{1,255}", data["source_ref"]) is not None
        and re.fullmatch(r"[a-f0-9]{40}", data["source_revision"]) is not None
        and data["reason"] in {"explicit", "intent", "fixed_role"}
        and data["backend"] in {"ollama", "lmstudio"}
        and 0 < len(data["model"]) <= 200 and data["model"].isprintable()
        and (data["controller"], data["selector"]) in {("host", "host"), ("agents-heart", "clutch")}
        and str(UUID(data["id"])) == data["id"]
    )


def assignment_view(raw: str | None) -> dict | None:
    """A malformed trace must not hide a historical run or disclose unrecognized data."""
    if not isinstance(raw, str) or not raw or len(raw) > 4000:
        return None

    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("ambiguous_assignment")
        return fields

    try:
        data = json.loads(raw, object_pairs_hook=unique)
        return data if isinstance(data, dict) and _valid(data) else None
    except (TypeError, ValueError, RecursionError):
        return None


def receipt(raw: str | None) -> dict:
    data = assignment_view(raw)
    return {"role_assignment": data} if data else {}


@dataclass
class Assignment:
    evidence: dict
    contract: Any = None
    finish: Any = None
    ended: bool = False

    def close(self, status: str) -> None:
        if self.ended:
            return
        self.ended = True
        if self.contract is not None:
            events = []
            try:
                self.finish(assignment=self.contract, status=status, event_recorder=events.append)
                event, = events
                if (event["event"] != "assignment.ended" or event["status"] != status
                        or event["assignment_id"] != self.evidence["id"]):
                    raise ValueError("invalid_receipt")
            except Exception:
                raise HTTPException(503, "agent_role_dispatch_unavailable") from None


def appoint(snapshot: dict, route: dict | None, config: Any, text: str, *,
            agent: str, task: int | str, session: str) -> Assignment | None:
    """Begin an assignment without passing instructions, notes, identifiers or history to a model selector."""
    try:
        source = _role(snapshot, route)
        if source is None:
            return None
        ref, revision, reason = source
        evidence = {"source_ref": ref, "source_revision": revision, "reason": reason, "backend": config.backend,
                    "model": config.model, "controller": "host", "selector": "host", "id": str(uuid4())}
        if not _valid(evidence):
            raise ValueError("invalid_receipt")
        selection = os.environ.get("MILE201_ROLE_DISPATCH", "host")
        if selection == "host":
            return Assignment(evidence)
        if selection != "installed":
            raise ValueError("unknown_dispatch")
        from agents_heart import begin_assignment, finish_assignment

        _installed_choice(config, text)
        events = []
        assignment = begin_assignment(
            role_id="expert_role", mode="safe", agent_instance_id=agent, backend_id=config.backend,
            model_id=config.model, slot_id=ref, task_id=task, session_id=session, event_recorder=events.append,
        )
        event, = events
        evidence.update(id=assignment.assignment_id, controller="agents-heart", selector="clutch")
        if (not _valid(evidence) or event["event"] != "assignment.started" or event["status"] != "started"
                or event["assignment_id"] != evidence["id"] or event["slot_id"] != ref
                or event["role_id"] != "expert_role" or event["agent_instance_id"] != agent
                or event["task_id"] != task or event["session_id"] != session
                or event["backend_id"] != config.backend or event["model_id"] != config.model):
            raise ValueError("invalid_assignment")
        return Assignment(evidence, assignment, finish_assignment)
    except Exception:
        raise HTTPException(503, "agent_role_dispatch_unavailable") from None
