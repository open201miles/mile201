"""Exercise the same route choices with pinned module metadata and the Git-free role export."""
import json

import pytest
from test_roles import MODULE, PROMPT, _git, _module

from mile201.persona_routing import build_map, preview
from mile201.role_composition import bind, compose, preview_choices
from mile201.roles import RoleLibrary, export_roles, read_role_file

SIDE = "semantic-persona-routing.map.v1.json"
ROLE = MODULE + ":reviewer"
SKILL = "skill:check:reader"


def route_map():
    return {
        "schema": "semantic-persona-routing.map.v1",
        "roles": {
            "coordinators": [{"id": "documentation", "name": "Documentation", "description": "Review",
                              "experts": ["reviewer"], "personas": []}],
            "experts": [{"id": "reviewer", "source_ref": ROLE, "name": "Reviewer", "description": "Review",
                         "signals": [["korrekturlesen"], ["texte", "redigieren"]],
                         "parent_roles": ["documentation"], "personas": [], "endpoint_skills": [],
                         "candidate_skills": [{"skill": "check", "resolution": "lexical-candidate"}]}],
        },
        "personas": [], "skills": [{"id": "check", "name": "check"}], "gaps": [], "issues": [],
    }


def module_with_map(tmp_path, doc):
    repo, _ = _module(tmp_path)
    (repo / SIDE).write_text(json.dumps(doc), encoding="utf-8")
    _git(repo, "add", SIDE)
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Map")
    rev = _git(repo, "rev-parse", "HEAD")
    (repo / SIDE).write_text("uncommitted", encoding="utf-8")
    return RoleLibrary(tmp_path, (MODULE + "=" + rev,))


def catalog(tmp_path):
    module = module_with_map(tmp_path, route_map())
    output = tmp_path / "roles.json"
    digest = export_roles(module, output)
    data = read_role_file(output, digest)
    assert data == module.roles
    source = {
        **data[0], "id": SKILL, "role_id": "reader", "module_id": "skill:check",
        "skill_id": "check", "source": "skill_frontmatter_role", "source_revision": "a" * 40,
        "component_id": "tool:text:check", "prompt_text": "private instructions", "label": "Check",
        "skill_sha256": "b" * 64, "repository": "https://github.com/open201miles/skills",
    }
    source.pop("routing", None)
    library = RoleLibrary(None, (), [*data, source])
    bindings = [{"id": r["id"], "source_revision": r["source_revision"], "style": "neutral"}
                for r in library.roles]
    return library, bindings


def test_pinned_signals_survive_export_and_dispatch_without_skill_rights(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_CONTROLCENTER_ROOT", raising=False)
    monkeypatch.delenv("MILE201_CONTROLCENTER_NODE", raising=False)
    library, bindings = catalog(tmp_path)
    data = build_map(library.roles)
    assert data["roles"]["coordinators"][0]["id"] == "documentation"
    match = preview("Texte redigieren", data, coordinator="documentation")
    assert match["parts"][0]["source_ref"] == ROLE
    assert preview("Bitte nicht korrekturlesen", data)["status"] == "clarify"
    req = {"role_bindings": bindings, "text": "Bitte korrekturlesen"}
    part, = preview_choices(library, req)["parts"]
    assert part["source_ref"] == ROLE and part["skill_id"] is None
    assert part["skill_review"]["state"] == "not_configured"
    assert part["skill_review"]["candidates"] == ["check"]
    assert part["skill_review"]["authority"] == "none"
    instructions, dispatch = compose(library, {**bind(library, bindings), "persona_prompt": ""}, req["text"])
    assert dispatch["source_ref"] == ROLE and dispatch["authority"] == "none" and instructions == PROMPT
    alone, = preview_choices(library, {**req, "role_bindings": bindings[:1]})["parts"]
    assert not alone["skill_review"]["candidates"]
    assert "private instructions" not in json.dumps(part)


@pytest.mark.parametrize("change", [
    {"source_ref": "unrelated:reviewer"},
    {"signals": [[]]}, {"signals": [["too many words"]]}, {"signals": [["*"]]},
    {"signals": [["word"]] * 33}, {"signals": ["word"]},
    {"parent_roles": ["elsewhere"]},
    {"endpoint_skills": [{"skill": "check", "resolution": "explicit"}]},
    {"candidate_skills": [{"skill": "hidden", "resolution": "lexical-candidate"}]},
    {"candidate_skills": [{"skill": "check", "resolution": "explicit"}]},
])
def test_bad_map_cannot_redirect_a_binding(tmp_path, change):
    data = route_map()
    data["roles"]["experts"][0].update(change)
    lib = module_with_map(tmp_path, data)
    assert lib.roles == []
    assert lib.unavailable[MODULE] == "role_routing_invalid"


def test_preview_never_invents_inventory_or_falls_back_to_other_roots(tmp_path, monkeypatch):
    library, bindings = catalog(tmp_path)
    monkeypatch.setenv("MILE201_CONTROLCENTER_ROOT", str(tmp_path / "absent"))
    monkeypatch.setenv("MILE201_CONTROLCENTER_NODE", "node")
    result = preview_choices(library, {"role_bindings": bindings, "text": "$check read"})
    part, = result["parts"]
    assert part["status"] == "resolved" and part["skill_id"] == "check"
    assert part["skill_review"] == {"state": "unavailable", "candidates": [], "authority": "none"}
    assert str(tmp_path) not in str(result) and "private instructions" not in str(result)

def test_configured_review_follows_parts_and_never_grants(tmp_path, monkeypatch):
    from mile201 import controlcenter as cc
    library, bindings = catalog(tmp_path)
    calls = []

    def compare(request):
        calls.append(request)
        assert set(request) == {"map", "queries"}
        assert "private" not in json.dumps(request).lower()
        assert "432100" not in json.dumps(request)
        rows = []
        for q in request["queries"]:
            direct = q["expert"] == next(e["id"] for e in request["map"]["roles"]["experts"] if e["endpoint_skills"])
            skills = ["check"] if direct else []
            rows.append({"expert": q["expert"], "authority": "none", "status": "resolved" if direct else "gap",
                         "verified": skills, "found": skills, "matched": skills})
        return rows

    monkeypatch.setattr(cc, "_compare", compare)
    result = preview_choices(library, {"role_bindings": bindings, "text": "Korrekturlesen und $check private 432100"})
    assert result["status"] == "split" and len(calls) == 1
    assert [q["intent"] for q in calls[0]["queries"]] == ["", "check"]
    first, second = result["parts"]
    assert first["skill_review"] == {"state": "no_endpoint", "candidates": ["check"], "authority": "none"}
    assert second["skill_review"] == {"state": "verified", "candidates": [], "authority": "none"}
    assert first["skill_id"] is None and second["skill_id"] == "check"
    assert first["authority"] == second["authority"] == "none"
    compose(library, {**bind(library, bindings), "persona_prompt": ""}, "$check")
    assert len(calls) == 1


@pytest.mark.parametrize("change", [
    {"expert": "other"}, {"authority": "run"}, {"status": "gap"}, {"verified": ["unknown"]},
    {"verified": []}, {"verified": ["check", "check"]}, {"matched": []}, {"found": ["extra"]},
    {"matched": ["other"], "found": ["other"]}, {"verified": "check"}, {"expert": []},
])
def test_unconfirmed_comparison_has_no_authority(tmp_path, monkeypatch, change):
    from mile201 import controlcenter as cc
    library, bindings = catalog(tmp_path)

    def wrong(request):
        return [{"expert": request["queries"][0]["expert"], "authority": "none", "status": "resolved",
                 "verified": ["check"], "matched": ["check"], "found": ["check"], **change}]

    monkeypatch.setattr(cc, "_compare", wrong)
    result = preview_choices(library, {"role_bindings": bindings, "text": "$check read"})
    part, = result["parts"]
    assert part["status"] == "resolved" and part["skill_id"] == "check"
    assert part["skill_review"] == {"state": "unavailable", "candidates": [], "authority": "none"}


def test_empty_inventory_and_unverified_lexical_match(tmp_path, monkeypatch):
    from mile201 import controlcenter as cc
    library, bindings = catalog(tmp_path)
    req = {"role_bindings": bindings[:1], "text": "Korrekturlesen"}
    monkeypatch.setattr(cc, "_compare", lambda _: pytest.fail("no installed skills"))
    assert preview_choices(library, req)["parts"][0]["skill_review"]["state"] == "no_inventory"
    req.update(role_bindings=bindings, text="read check 432100")

    def only_lexical(request):
        query, = request["queries"]
        assert query["expert"] is None and query["intent"] == "check"
        return [{"expert": None, "authority": "none", "status": "semantic-selection-required",
                 "verified": [], "matched": ["check"], "found": ["check"]}]

    monkeypatch.setattr(cc, "_compare", only_lexical)
    part, = preview_choices(library, req)["parts"]
    assert part["skill_review"] == {"state": "selection_required", "candidates": ["check"], "authority": "none"}
    assert part["source_ref"] is None and part["skill_id"] is None

@pytest.mark.parametrize("failure", ["timeout", "wrong_hash", "bad_reply", "wrong_node", "ok"])
def test_operator_package_is_pinned_and_environment_stays_local(tmp_path, monkeypatch, failure):
    import hashlib
    import subprocess
    from types import SimpleNamespace

    from mile201 import controlcenter as cc
    library, bindings = catalog(tmp_path)
    root = tmp_path / "cc"
    (root / "dist").mkdir(parents=True)
    node = root / ("unknown" if failure == "wrong_node" else "node")
    node.write_bytes(b"fixture")
    for name in cc._FILES:
        (root / name).write_bytes(name.encode())
        monkeypatch.setitem(cc._FILES, name, hashlib.sha256(name.encode()).hexdigest())
    if failure == "wrong_hash":
        (root / "dist/skillFinder.js").write_bytes(b"changed")
    monkeypatch.setenv("MILE201_CONTROLCENTER_ROOT", str(root))
    monkeypatch.setenv("MILE201_CONTROLCENTER_NODE", str(node))
    monkeypatch.setenv("NODE_OPTIONS", "fixture")
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert not kwargs.get("shell") and kwargs["check"] and 0 < kwargs["timeout"] <= 3
        assert set(kwargs["env"]) <= {"SystemRoot"}
        assert argv[0] == str(node.resolve()) and argv[2] == str(root.resolve())
        assert argv[1].endswith("controlcenter.mjs") and len(argv) == 3
        assert b"private" not in kwargs["input"] and b"567812" not in kwargs["input"]
        query, = json.loads(kwargs["input"])["queries"]
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 3)
        if failure == "bad_reply":
            return SimpleNamespace(stdout=b"null")
        return SimpleNamespace(stdout=json.dumps([{
            "authority": "none", "expert": query["expert"], "status": "resolved",
            "found": ["check"], "matched": ["check"], "verified": ["check"],
        }]).encode())

    monkeypatch.setattr(cc.subprocess, "run", run)
    part, = preview_choices(library, {"role_bindings": bindings, "text": "$check private 567812"})["parts"]
    assert part["skill_review"]["state"] == ("verified" if failure == "ok" else "unavailable")
    assert len(calls) == (0 if failure in ("wrong_hash", "wrong_node") else 1)
    assert part["authority"] == "none"
