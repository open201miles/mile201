"""Portable routing over verified templates. There is deliberately no command runner here.

Keep the identity of a source separate from display names, memory, styling and authorization.
An installed role can be a prompt without an installed skill. Only a verified skill carrier
contributes an explicit skill endpoint. Lexical candidates never become endpoints.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

MAP_SCHEMA = "semantic-persona-routing.map.v1"
ROUTE_SCHEMA = "mile201.route-preview.v1"

# Complete, discriminating signals for the task bundle. Extend via source-scoped
# signals at the boundary, not by inspecting names of agents or their instructions.
_TASKS = ("aufgabe", "aufgaben", "ticket", "tickets", "task", "tasks", "issue")
_ACTIONS = {
    "taskwriter": ("schreib", "schreibe", "schreiben", "erstelle", "erstellen", "anlegen", "create", "write", "draft"),
    "tasksolver": ("loese", "loesen", "bearbeite", "bearbeiten", "erledige", "erledigen", "solve", "resolve"),
    "operator": ("verteile", "verteilen", "zuteilen", "dispatch", "assign"),
}
_NEGATION = re.compile(r"\b(?:kein(?:e|en|em|er|es)?|nicht|ohne|not|no|never|without|don't)\b", re.I)
_SENTENCES = re.compile(r"[.!?;\n]+|\b(?:sondern|instead|but|stattdessen)\b", re.I)
# Repeated connectives and new sentences may introduce another explicit choice.
# Split only at a word boundary. Email addresses and punctuation inside IDs stay intact.
_JOIN = re.compile(r"(?<!\S)(?:(?:und|and|danach|anschlie(?:ss|ß)end|then)\s+)+|[.;!?,:]\s*(?=[$@])|\s(?=[$@])", re.I)
_MARKER = re.compile(r"^([@$])(\S*)")


def _fold(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value).casefold()
    return normalized.replace("ü", "ue").replace("ä", "ae").replace("ö", "oe")


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", _fold(text)))


def _identifier(ref: str) -> str:
    # Stable when another package adds a colliding label or a lookalike role ID.
    slug = re.sub("[^a-z0-9]+", "-", _fold(ref)).strip("-")[:64].rstrip("-")
    return f"{slug}-{hashlib.sha256(ref.encode()).hexdigest()[:16]}"


def build_map(templates, *, coordinators=None, styles=None, signals=None) -> dict:
    """Build a reproducible view for ControlCenter. Relations are owner-supplied, never request fields.

    Use the original reference in storage. The derived expert slug is for interoperability.
    It cannot be used to bind a template, choose a provider or construct a file path.
    """
    experts, skills, groups, personas, gaps = {}, {}, [], [], []
    parents = {key: list(refs) for key, refs in (coordinators or {}).items()}
    candidates = {}
    for item in sorted(templates, key=lambda x: x["id"]):
        if not item["draft_available"]:
            continue
        ref = item["id"]
        if ref in experts:
            raise ValueError("duplicate verified role")
        hints = item.get("routing", {}) if item.get("source") == "module_manifest_role" else {}
        for group in hints.get("coordinators", []):
            parents.setdefault(group, []).append(ref)
        candidates[ref] = hints.get("candidates", [])
        role = {
            "id": _identifier(ref), "source_ref": ref, "source_revision": item["source_revision"],
            "name": item["label"], "description": (item.get("request") or "").strip() or item["label"], "role_id": item["role_id"],
            "endpoint_skills": [], "candidate_skills": [], "parent_roles": [], "personas": [],
            "signals": (signals or {}).get(ref, hints.get("signals", [])),
        }
        skill = item.get("skill_id")
        # Never coerce an incompatible endpoint into a different installed skill ID.
        if (item.get("source") == "skill_frontmatter_role" and skill
                and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", skill)):
            role["endpoint_skills"].append({"skill": skill, "resolution": "explicit"})
            skills[skill] = {"id": skill, "name": skill, "source_ref": item["component_id"], "description": "",
                             "category": item["component_id"].split(":")[1], "tags": [], "provenance": {}}
        else:
            gaps.append({"expert": role["id"], "reason": "no-verified-endpoint"})
        experts[ref] = role

    def links(index, target, key, relation):
        for owner, refs in sorted((index or {}).items()):
            linked = [experts[ref] for ref in sorted(set(refs)) if ref in experts]
            if not linked:
                continue
            for expert in linked:
                expert[relation].append(owner)
            target.append({"id": owner, "name": owner, "description": owner, "source_ref": owner,
                           key: sorted(expert["id"] for expert in linked), **(
                               {"skills": [], "display_name": owner} if key == "roles" else {"personas": []})})

    # A relationship is a suggestion, never a new endpoint or a reason to run.
    for ref, names in candidates.items():
        experts[ref]["candidate_skills"] = [
            {"skill": name, "resolution": "lexical-candidate"} for name in sorted(set(names)) if name in skills
        ]
    links(parents, groups, "experts", "parent_roles")
    links(styles, personas, "roles", "personas")
    return {"schema": MAP_SCHEMA, "roles": {"coordinators": groups, "experts": list(experts.values())},
            "personas": personas, "skills": list(skills.values()), "gaps": gaps, "issues": []}


def _outcome(status, reason, expert=None, candidates=()):
    endpoints = expert["endpoint_skills"] if expert else []
    skill = endpoints[0]["skill"] if endpoints else None
    return {"status": status, "reason": reason, "authority": "none",
            "source_ref": expert["source_ref"] if expert else None,
            "source_revision": expert["source_revision"] if expert else None,
            "expert_id": expert["id"] if expert else None,
            "skill_id": skill, "skill_state": "installed" if skill else "no_endpoint" if expert else "unverified",
            "candidates": sorted(candidates)[:20]}


def _tokens(text):
    # A negated phrase supplies no positive evidence. An explicit new clause can still qualify.
    result = set()
    for clause in _SENTENCES.split(text):
        if not _NEGATION.search(clause):
            result.update(_terms(clause))
    return result


def _match(text, experts):
    marker = _MARKER.match(text.strip())
    if marker:
        kind, token = marker.groups()
        # A misspelled explicit choice must not become an implicit keyword or a fixed appointment.
        # Only the user's shorthand is case-insensitive. Stored identifiers stay opaque.
        key = token.rstrip(",;!?")
        if not key.isascii():
            return set(), "explicit"
        if kind == "$":
            name = key.rstrip(".:").lower()
            keys = {ref for ref, e in experts.items() if any(x["skill"] == name for x in e["endpoint_skills"])}
        elif ":" in key.rstrip(":"):
            keys = {key} if key in experts else set()
        else:
            name = key.rstrip(":").lower()
            keys = {ref for ref, e in experts.items() if e["role_id"].lower() == name}
        return keys, "explicit"

    terms = _tokens(text)
    intents = {role for role, verbs in _ACTIONS.items() if terms.intersection(verbs) and terms.intersection(_TASKS)}
    if "pingpong" in terms:
        intents.add("pingpong")
    matches = set()
    for ref, expert in experts.items():
        key = _fold(expert["role_id"])
        if key in intents or key in terms:
            matches.add(ref)
        elif any(words and all(_fold(word) in terms for word in words) for words in expert["signals"]):
            matches.add(ref)
    return matches, "intent" if intents or matches else "insufficient_evidence"


def preview(text: str, data: dict, *, selected=None, coordinator=None, style=None) -> dict:
    """Describe a choice. Only explicit role references or complete, source-scoped signals qualify."""
    experts = {e["source_ref"]: e for e in data["roles"]["experts"]}
    if coordinator is not None:
        experts = {ref: e for ref, e in experts.items() if coordinator in e["parent_roles"]}

    def choose(matches, reason):
        if coordinator is not None and (not experts or (selected and selected not in experts)):
            return _outcome("invalid", "coordinator_not_connected")
        if not matches or not matches.issubset(experts):
            if reason == "insufficient_evidence":
                return _outcome("clarify", reason)
            return _outcome("missing", "no_installed_role")
        if len(matches) > 1:
            return _outcome("clarify", "multiple_roles", candidates=matches)
        expert = experts[next(iter(matches))]
        if style is not None and style not in expert["personas"]:
            return _outcome("invalid", "style_not_connected")
        return _outcome("resolved", reason, expert)

    if selected is not None:
        parts = [choose({selected}, "explicit")]
    else:
        fragments = [piece.strip() for piece in _JOIN.split(text.strip()) if piece.strip()]
        # A leading connective ("Then $name ...") may leave the first real clause
        # directed. Use the same boundaries for the first choice and later choices.
        first_directed = bool(fragments and _MARKER.match(fragments[0]))
        explicit_next = any(_MARKER.match(fragment) for fragment in fragments[1:])
        parts = [choose(*_match(fragments[0] if first_directed else text, experts))]
        # Bound the response without hiding a late explicit role behind a truncated split.
        # A fixed-role fallback must never turn this ambiguity into permission to run.
        if len(fragments) > 9 and explicit_next:
            parts = [_outcome("clarify", "multiple_roles")]
        elif 1 < len(fragments) <= 9 and (not first_directed or explicit_next):
            split = [choose(*_match(fragment, experts)) for fragment in fragments]
            # Do not silently drop a weak clause. A compound object (read and write a ticket)
            # is not by itself evidence that two experts are needed.
            # A second explicit choice always needs review, even beside a weak clause.
            supported = all(p["reason"] != "insufficient_evidence" for p in split)
            different = len({(p["source_ref"], p["status"]) for p in split}) > 1
            if explicit_next or (supported and different):
                parts = split
    return {"schema": ROUTE_SCHEMA, "status": "split" if len(parts) > 1 else parts[0]["status"],
            "authority": "none", "parts": parts}
