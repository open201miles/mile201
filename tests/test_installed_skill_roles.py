"""The installer receipt and installed bytes together authorize a template, never a tool."""
from __future__ import annotations

import hashlib
import json

import pytest
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_roles import LIBRARY, MANIFEST, MODULE, REPO, _module

from mile201.app import create_app
from mile201.blueprints import _role_source
from mile201.roles import INSTALL_SCHEMA, ORIGIN_SCHEMA, REPORT_SCHEMA, RoleLibrary, export_roles, read_role_file
from mile201.skill_registry import SKILL_REPOSITORY, SKILL_SOURCE

COMMIT = "e" * 40
NAME = "sample"
PATH = "skills/general/sample/SKILL.md"
FILE = "skills/general/sample/SKILL.en.md"
HEADER = b"---\nname: sample\n---\n"
PROMPT = "Check your sources.\n"


def _write(ws, tx):
    (ws / "ocean.install.json").write_text(json.dumps({
        "schema": INSTALL_SCHEMA, "workspace": str(ws), "plan": {"transaction": tx},
    }), encoding="utf-8")


def _prepare(ws):
    path = ws / "skills" / NAME
    path.mkdir(parents=True)
    (path / "SKILL.md").write_bytes(HEADER)
    (path / "SKILL.en.md").write_bytes(PROMPT.replace("\n", "\r\n").encode())
    identity = "protocol:general:sample"
    proof = {
        "schema": "mile201.installed-skill-roles.v1", "repository": SKILL_REPOSITORY,
        "commit": COMMIT, "path": PATH, "component_id": identity, "sha256": hashlib.sha256(HEADER).hexdigest(),
        "roles": [{"id": "reviewer", "label": "Documentation reviewer", "prompt": FILE,
                   "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
                   "request": "Use the instructions.", "modes": ["Read"], "providers": ["local"],
                   "starter": "must-not-be-exported"}],
    }
    skill = {"kind": "skill", "status": "resolved", "ref": "skill:sample", "detail": {
        "path": PATH, "registry_id": identity, "category": "general", "role_binding": proof, "status": "active",
    }}
    _, commit = _module(ws)
    module = {"ref": f"module:{MODULE}", "kind": "module", "status": "resolved", "detail": {"binding": {
        "catalog_id": MODULE, "placement_id": MODULE, "commit": commit, "repository": REPO,
        "provider_manifest": MANIFEST, "provider_verified": True,
        "verification": {"provider_id": MODULE, "head": commit, "repository": REPO},
    }}}
    return {
        "schema": REPORT_SCHEMA, "apply": True, "verify": {"all_ok": True}, "skills_dir": str(ws / "skills"),
        "source_pins": {"status": "verified", "skills_registry": {
            "uri": f"repo://open201miles/skills@{COMMIT}/registry/components.json", "sha256": "a" * 64,
        }}, "activate": [{"ref": "skill:sample", "action": "activated"}], "components": [skill, module],
    }


def _draft(role):
    return _payload(persona_prompt=role["prompt_text"], module_role_origin={
        "schema": ORIGIN_SCHEMA, **{k: role[k] for k in ("module_id", "role_id", "source", "source_revision")},
    })


def test_role_sources_have_independent_lifetimes_and_export_together(tmp_path):
    tx = _prepare(tmp_path)
    both = tx["components"]
    for components, sources in [
        ([], []), (both[1:], [MODULE]), (both[:1], ["skill:sample"]), (both, ["skill:sample", MODULE]),
    ]:
        tx["components"] = components
        _write(tmp_path, tx)
        library = RoleLibrary(tmp_path, ())
        assert [r["module_id"] for r in library.roles] == sources
    skill, module = library.roles
    assert skill["role_id"] == module["role_id"] and skill["id"] != module["id"]
    assert skill["source"] == SKILL_SOURCE and skill["prompt_text"] == PROMPT and "starter" not in skill
    assert skill["modes"] == ["Read"] and skill["request"] == "Use the instructions."
    sources = [_role_source(library, _draft(r)) for r in (skill, module)]
    dest = tmp_path / "roles.json"
    digest = export_roles(library, dest)
    exported = RoleLibrary(None, (), read_role_file(dest, digest))
    assert exported.roles == library.roles
    tx["components"] = both[1:]
    _write(tmp_path, tx)
    assert library.source_reason(sources[0], verify=True) == "agent_role_source_removed"
    assert library.source_reason(sources[1], verify=True) is None
    assert exported.source_reason(sources[0], verify=True) is None
    assert exported.source_reason(dict(sources[0], module_role_origin=None), verify=True) is None


def test_skill_binding_and_restart_are_device_specific(tmp_path):
    _write(tmp_path, _prepare(tmp_path))
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get(LIBRARY).status_code == 401
        auth = device_headers(client)
        selected = next(r for r in client.get(LIBRARY, headers=auth).json()["templates"] if "skill_id" in r)
        for override in [{"source_revision": None}, {"source_revision": "a" * 40}, {"source": "module_manifest_role"}]:
            bad = _draft(selected)
            bad["module_role_origin"].update(override)
            assert client.post(BLUEPRINTS, headers=auth, json=bad).status_code in {404, 422}
        created = client.post(BLUEPRINTS, headers=auth, json=_draft(selected))
        assert created.status_code == 200
        url = f"{BLUEPRINTS}/{created.json()['id']}"
    with local_client(create_app(workspace=tmp_path)) as client:
        row = client.get(url, headers=auth).json()
        assert row["verified_module_role_source"]["component_id"] == "protocol:general:sample"
        assert row["module_role_origin"] == _draft(selected)["module_role_origin"]
        assert client.get(url, headers=device_headers(client)).status_code == 404


@pytest.mark.parametrize("defect", [
    "unverified", "digest", "missing", "ambiguous", "duplicate-action", "dry-run", "external",
    "wrong-id", "escaping", "edited", "wrong-commit", "duplicate-role", "malformed", "activation-only",
])
def test_bad_skills_do_not_hide_independent_modules(tmp_path, defect):
    tx = _prepare(tmp_path)
    skill = tx["components"][0]
    proof = skill["detail"]["role_binding"]
    if defect == "unverified":
        tx["source_pins"]["status"] = "pending"
    elif defect == "digest":
        proof["sha256"] = "0" * 64
    elif defect == "missing":
        (tmp_path / "skills/sample/SKILL.md").unlink()
    elif defect == "ambiguous":
        tx["components"].append(skill)
    elif defect == "duplicate-action":
        tx["activate"] *= 2
    elif defect == "dry-run":
        tx["activate"][0]["action"] = "planned"
    elif defect == "external":
        tx["skills_dir"] = str(tmp_path.parent)
    elif defect == "wrong-id":
        proof["component_id"] = "protocol:general:other"
    elif defect == "escaping":
        proof["roles"][0]["prompt"] = "skills/general/sample/../sample/SKILL.en.md"
    elif defect == "edited":
        (tmp_path / "skills/sample/SKILL.en.md").write_text("replaced", encoding="utf-8")
    elif defect == "wrong-commit":
        proof["commit"] = "0" * 40
    elif defect == "duplicate-role":
        proof["roles"] *= 2
    elif defect == "malformed":
        proof["roles"] = [None]
    else:
        skill["detail"].pop("role_binding")
    _write(tmp_path, tx)
    library = RoleLibrary(tmp_path, ())
    assert [r["module_id"] for r in library.roles] == [MODULE]
    if defect != "activation-only":
        assert "skill:sample" in library.unavailable
