"""Neutral matching hints owned by the same revision as the module's roles."""

from __future__ import annotations

import re

from mile201.persona_routing import MAP_SCHEMA

MAP_FILE = "semantic-persona-routing.map.v1.json"
_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def _require(value):
    if not value:
        raise ValueError("invalid module routing hints")


def _ids(rows):
    _require(isinstance(rows, list) and len(rows) <= 64)
    keys = set()
    for row in rows:
        _require(isinstance(row, dict))
        key = row.get("id")
        _require(isinstance(key, str) and len(key) <= 80 and _ID.fullmatch(key) and key not in keys)
        keys.add(key)
    return keys


def _links(items, known):
    _require(isinstance(items, list) and len(items) <= 64)
    _require(all(isinstance(key, str) and key in known for key in items) and len(set(items)) == len(items))
    return sorted(items)


def _signals(phrases):
    _require(isinstance(phrases, list) and len(phrases) <= 32)
    for words in phrases:
        _require(isinstance(words, list) and 1 <= len(words) <= 8)
        _require(all(isinstance(w, str) and 1 <= len(w) <= 64 and w.isalnum() for w in words))
    return phrases


def module_hints(mapping: dict, module: str, declared: set[str]) -> dict[str, dict]:
    """A module may describe its own experts. Only installed skills supply endpoints."""
    _require(mapping.get("schema") == MAP_SCHEMA and mapping.get("personas") == [])
    roles = mapping["roles"]
    coordinators, experts = roles["coordinators"], roles["experts"]
    groups, known, skills = _ids(coordinators), _ids(experts), _ids(mapping["skills"])
    _require(known <= declared)
    edges = {}
    for group in coordinators:
        _require(group["personas"] == [])
        edges[group["id"]] = _links(group["experts"], known)
    hints = {}
    for row in experts:
        key = row["id"]
        _require(row.get("source_ref") == f"{module}:{key}" and row["personas"] == [] and row["endpoint_skills"] == [])
        parents = _links(row["parent_roles"], groups)
        _require(parents == sorted(group for group, links in edges.items() if key in links))
        claims = row["candidate_skills"]
        _require(isinstance(claims, list) and len(claims) <= 16)
        _require(all(isinstance(c, dict) and c.get("resolution") == "lexical-candidate" for c in claims))
        hints[key] = {"signals": _signals(row.get("signals", [])), "coordinators": parents,
                      "candidates": _links([c["skill"] for c in claims], skills)}
    return hints
