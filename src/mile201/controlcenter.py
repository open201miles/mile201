"""Cross-check a preview with the local ControlCenter resolvers. Never authorize a skill."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
from pathlib import Path

from mile201.persona_routing import _JOIN, _terms, _tokens

# ControlCenter MCP 0.7.4 from the public package registry. No npm, package discovery or global fallback.
_FILES = {
    "package.json": "263055706eee71ab4e04e55373d8e149460b7b9969bd22f48a292cae32a8a914",
    "dist/skillFinder.js": "c316329aa83acc3689dc72f2c7efacf49493ad15dae19a5bf59a6386ba3a115d",
    "dist/semanticRouting.js": "d5588a3e19e482d86465917dde291633baa9ea5e869e95195eed395a41bc476b",
}
_SLOTS = threading.BoundedSemaphore(2)


def _local(name):
    value = os.environ.get(name, "")
    path = Path(value)
    if not path.is_absolute() or value.startswith(("//", "\\\\")) or ".." in path.parts:
        raise ValueError
    return path.resolve(strict=True)


def _compare(request):
    if not any(os.environ.get(key) for key in ("MILE201_CONTROLCENTER_NODE", "MILE201_CONTROLCENTER_ROOT")):
        return None
    if not _SLOTS.acquire(blocking=False):
        raise ValueError
    try:
        node = _local("MILE201_CONTROLCENTER_NODE")
        root = _local("MILE201_CONTROLCENTER_ROOT")
        if node.name.lower() not in ("node", "node.exe") or not node.is_file():
            raise ValueError
        for name, digest in _FILES.items():
            path = root / name
            if (path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > 256 * 1024
                    or hashlib.sha256(path.read_bytes()).hexdigest() != digest):
                raise ValueError
        result = subprocess.run(
            [str(node), str(Path(__file__).with_suffix(".mjs")), str(root)],
            input=json.dumps(request).encode(), timeout=3, check=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={k: os.environ[k] for k in ("SystemRoot",) if k in os.environ},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        rows = json.loads(result.stdout)
        if not isinstance(rows, list):
            raise ValueError
        return rows
    finally:
        _SLOTS.release()


def _project(data, parts, text):
    # Only the selected, reverified inventory participates. Keep prompts, display names,
    # request text, revision proofs and operator paths outside the resolver process.
    experts = data["roles"]["experts"]
    links = ("id", "endpoint_skills", "candidate_skills", "parent_roles", "personas")
    projected = [{k: e[k] for k in links} for e in experts]
    inventory = {s["id"]: {k: s[k] for k in ("id", "category")} for s in data["skills"]}
    for skill in inventory.values():
        labels = {e["name"][:100] for e in experts if any(
            ep["skill"] == skill["id"] for ep in e["endpoint_skills"])}
        skill["description"] = " ".join(sorted(labels))
    vocabulary = {word for s in inventory.values() for word in _terms(" ".join(s.values()))}
    routing = {"schema": data["schema"], "personas": [], "skills": list(inventory.values()),
               "roles": {"coordinators": data["roles"]["coordinators"], "experts": projected}}
    clauses = [p for p in _JOIN.split(text.strip()) if p.strip()] if len(parts) > 1 else [text]
    queries = []
    hints = []
    for part, fragment in zip(parts, clauses, strict=True):
        expert = next((e for e in projected if e["id"] == part["expert_id"]), None)
        groups = expert["parent_roles"] if expert else []
        terms = _tokens(fragment).intersection(vocabulary)
        queries.append({"intent": " ".join(sorted(terms)), "expert": part["expert_id"],
                        "parent": groups[0] if len(groups) == 1 else None})
        hints.append([c["skill"] for c in expert["candidate_skills"]] if expert else [])
    return {"map": routing, "queries": queries}, hints, set(inventory)


def _checked(row, part, inventory):
    direct = part["skill_id"]
    expected = "resolved" if direct else "gap" if part["expert_id"] else "semantic-selection-required"
    if (not isinstance(row, dict) or row["authority"] != "none" or row["expert"] != part["expert_id"]
            or row["status"] != expected or row["verified"] != ([direct] if direct else [])):
        raise ValueError
    found = row["found"]
    # Both functions share one lexical algorithm. Agreement is not independent evidence.
    if (not isinstance(found, list) or len(found) > 5 or found != row["matched"]
            or len(set(found)) != len(found) or not set(found) <= inventory):
        raise ValueError
    state = {"resolved": "verified", "gap": "no_endpoint", "semantic-selection-required": "selection_required"}
    return state[expected], found


def review(parts, data, text):
    """Attach suggestions only to the non-executing preview, without changing any choice."""
    request, hints, inventory = _project(data, parts, text)
    states = [("no_inventory" if not inventory else "not_configured", [])] * len(parts)
    if inventory:
        try:
            rows = _compare(request)
            if rows is not None:
                if not isinstance(rows, list) or len(rows) != len(parts):
                    raise ValueError
                states = [_checked(row, part, inventory) for row, part in zip(rows, parts)]
        except (OSError, TypeError, KeyError, ValueError, RecursionError, subprocess.SubprocessError):
            states = [("unavailable", [])] * len(parts)
    for part, suggestions, (state, found) in zip(parts, hints, states):
        choices = [name for name in dict.fromkeys(suggestions + found) if name != part["skill_id"]]
        part["skill_review"] = {"state": state, "candidates": choices, "authority": "none"}
