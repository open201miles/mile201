"""Bind installed roles to an existing device blueprint. No duplicate agent registry or new permissions."""

from __future__ import annotations

import hashlib
import json
import re

from fastapi import HTTPException

from mile201.controlcenter import review
from mile201.persona_routing import build_map, preview
from mile201.roles import ORIGIN_SCHEMA, SHA, RoleLibrary

STYLES = {
    "neutral": "",
    "brief": "Keep the answer concise. State the outcome first.",
    "steps": "Use short, numbered steps where helpful.",
    "detailed": "Explain the reasoning and include a concrete example when useful.",
}
DYNAMIC_SLOT = re.compile(r"library-[a-f0-9]{64}")
MAX_ROLES = 16


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def proof(role: dict, revision: str | None) -> dict:
    source = {
        "source_revision": role["source_revision"], "repository": role["repository"],
        "prompt_path": role["prompt"], "prompt_sha256": _digest(role["prompt_text"]),
    }
    if "skill_id" in role:
        source.update({key: role[key] for key in ("skill_id", "component_id", "skill_sha256", "role_id")})
    origin = {
        "schema": ORIGIN_SCHEMA, "source": role.get("source", "module_manifest_role"),
        "module_id": role["module_id"], "role_id": role["role_id"], "source_revision": revision,
    }
    return {"module_role_origin": origin, "verified_module_role_source": source}


def _current(library: RoleLibrary | None) -> RoleLibrary:
    if library is None:
        raise HTTPException(503, "agent_role_source_unavailable")
    current = library.current(verify=True)
    if current.reason:
        raise HTTPException(503, current.reason)
    return current


def _verified(current: RoleLibrary, choices: list) -> list:
    if not isinstance(choices, list) or not 1 <= len(choices) <= MAX_ROLES:
        raise HTTPException(422, "invalid_role_bindings")
    known = {role["id"]: role for role in current.roles}
    seen, bound = set(), []
    for item in choices:
        if (not isinstance(item, dict) or set(item) != {"id", "source_revision", "style"}
                or not isinstance(item["id"], str) or not 1 <= len(item["id"]) <= 255 or item["id"] in seen
                or not isinstance(item["source_revision"], str) or not SHA.fullmatch(item["source_revision"])
                or not isinstance(item["style"], str) or item["style"] not in STYLES):
            raise HTTPException(422, "invalid_role_bindings")
        role = known.get(item["id"])
        if not role or not role["draft_available"]:
            raise HTTPException(409, "agent_role_source_unavailable")
        if item["source_revision"] != role["source_revision"]:
            raise HTTPException(409, "agent_role_source_changed")
        seen.add(item["id"])
        bound.append(role)
    return bound


def bind(library: RoleLibrary | None, choices: list) -> dict:
    roles = _verified(_current(library), choices)
    return {"role_bindings": choices, "verified_role_sources": [proof(r, r["source_revision"]) for r in roles]}


def source_reason(library: RoleLibrary, snapshot: dict, *, verify: bool = False) -> str | None:
    choices = snapshot.get("role_bindings")
    if choices is None:
        return library.source_reason(snapshot, verify=verify)
    current = library.current(verify=verify)
    proofs = snapshot.get("verified_role_sources")
    if not isinstance(proofs, list) or len(proofs) != len(choices):
        return "agent_role_source_unavailable"
    for item in proofs:
        if reason := current.source_reason(item):
            return reason
    try:
        roles = _verified(current, choices)
    except HTTPException:
        return "agent_role_source_unavailable"
    if proofs != [proof(r, r["source_revision"]) for r in roles]:
        return "agent_role_source_changed"
    return None


def _slot(role: dict, style: str) -> str:
    # A new source or style gets its own conversation. Never reinterpret an old slot.
    identity = [role["id"], proof(role, role["source_revision"]), style, STYLES[style]]
    return "library-" + _digest(json.dumps(identity, sort_keys=True, separators=(",", ":")))


def _persona(role: dict, style: str, instruction: str = "") -> str:
    return "\n\n".join(x for x in (instruction, role["prompt_text"], STYLES[style]) if x)


def dynamic_chat(library: RoleLibrary, slot: str) -> dict:
    for role in _current(library).roles:
        if role["draft_available"]:
            for style in STYLES:
                if _slot(role, style) == slot:
                    return {"snapshot": {**proof(role, role["source_revision"]), "contractus": {},
                                         "persona_prompt": _persona(role, style), "title": role["label"],
                                         "direct_source": role["id"]}}
    raise HTTPException(409, "agent_role_source_unavailable")


def preview_choices(library: RoleLibrary | None, request: dict) -> dict:
    query, selected = request.get("text"), request.get("selected")
    if (set(request) - {"role_bindings", "text", "selected"}
            or not isinstance(query, str) or not query.strip() or len(query) > 16000
            or selected is not None and (not isinstance(selected, str) or not 1 <= len(selected) <= 255)):
        raise HTTPException(422, "invalid_role_preview")
    choices = request.get("role_bindings")
    roles = _verified(_current(library), choices)
    data = build_map(roles)
    result = _plan(query, choices, roles, selected=selected, data=data)
    review(result["parts"], data, query)
    index = {r["id"]: r for r in roles}
    for part in result["parts"]:
        if part["status"] == "resolved":
            part["chat_slot_id"] = _slot(index[part["source_ref"]], part["style"])
    return result


def _plan(text: str, choices: list, roles: list, *, selected=None, data=None) -> dict:
    styles = {item["id"]: item["style"] for item in choices}
    if data is None:
        data = build_map(roles)
    result = preview(text, data, selected=selected)
    if (len(choices) == 1 and selected is None and result["status"] == "clarify"
            and result["parts"][0]["reason"] == "insufficient_evidence"):
        # A single fixed role is itself an explicit appointment. Never override a missing reference.
        result = preview(text, data, selected=choices[0]["id"])
        result["parts"][0]["reason"] = "fixed_role"
    for part in result["parts"]:
        if part["source_ref"] is not None:
            part["style"] = styles[part["source_ref"]]
    return result


def compose(library: RoleLibrary | None, snapshot: dict, text: str) -> tuple[str, dict | None]:
    """Only one selected prompt reaches the tool-free local model. Multi-part work needs review."""
    if "role_bindings" not in snapshot:
        return snapshot["persona_prompt"], None
    current = _current(library)
    if reason := source_reason(current, snapshot):
        raise HTTPException(409, reason)
    choices = snapshot["role_bindings"]
    roles = _verified(current, choices)
    result = _plan(text, choices, roles)
    if result["status"] != "resolved":
        reason = {"split": "split", "clarify": "ambiguous"}.get(result["status"], "missing")
        raise HTTPException(409, "agent_route_" + reason)
    part = result["parts"][0]
    selected = next(role for role in roles if role["id"] == part["source_ref"])
    return _persona(selected, part["style"], snapshot["persona_prompt"]), part
