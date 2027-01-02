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


def _prepare(ws, *, module_commit=None):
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
    if module_commit is None:
        _, module_commit = _module(ws)
    commit = module_commit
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


def test_role_sources_have_independent_lifetimes_and_export_together(tmp_path, skill_receipt):
    tx = skill_receipt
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


def test_skill_binding_and_restart_are_device_specific(tmp_path, skill_receipt):
    _write(tmp_path, skill_receipt)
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
def test_bad_skills_do_not_hide_independent_modules(tmp_path, skill_receipt, defect):
    tx = skill_receipt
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

@pytest.mark.parametrize("defect", ["withdrawn", "unknown", "pins", "activation", "duplicate-apply"])
def test_conflicting_receipts_block_an_existing_skill_chat_and_export(tmp_path, skill_receipt, defect):
    from test_gui_chat import local_provider
    from test_role_chat import _chat, _turn

    from mile201.roles import RoleUnavailable

    pytest.importorskip("miles201_chat")
    tx = skill_receipt
    _write(tmp_path, tx)
    library = RoleLibrary(tmp_path, ())
    skill = library.roles[0]
    draft = _draft(skill)
    draft["contractus"] = {"execution": {"backend": "ollama", "model": "test-model"}}
    with local_provider() as (config, calls), local_client(
        create_app(workspace=tmp_path, gui_chat_config=config)
    ) as client:
        auth = device_headers(client)
        saved = client.post(BLUEPRINTS, headers=auth, json=draft)
        assert saved.status_code == 200
        url = f"{BLUEPRINTS}/{saved.json()['id']}"
        chat = _chat(client.get(url, headers=auth).json()["chat_slot_id"])
        assert _turn(client, auth, chat, "First message").status_code == 200
        receipt = tmp_path / "ocean.install.json"
        old = receipt.read_text(encoding="utf-8")
        if defect in {"withdrawn", "unknown"}:
            tx["components"][0]["detail"]["role_binding_status"] = "unavailable" if defect == "withdrawn" else "new"
            _write(tmp_path, tx)
        else:
            marker, denied = {
                "pins": ('"status": "verified"', '"status": "failed"'),
                "activation": ('"action": "activated"', '"action": "planned"'),
                "duplicate-apply": ('"apply": true', '"apply": false'),
            }[defect]
            assert old.count(marker) == 1
            receipt.write_text(old.replace(marker, denied + ", " + marker), encoding="utf-8")
        rejected = _turn(client, auth, chat, "Do not send")
        assert rejected.status_code == 409 and rejected.json()["detail"] == "agent_role_source_unavailable"
        assert len(calls) == 1
        assert client.get(url, headers=auth).status_code == 200
        if defect in {"withdrawn", "unknown"}:
            assert [r["module_id"] for r in library.current(verify=True).roles] == [MODULE]
        with pytest.raises(RoleUnavailable):
            export_roles(library, tmp_path / "stale.json")
        assert not (tmp_path / "stale.json").exists()
        receipt.write_text(old, encoding="utf-8")
        assert _turn(client, auth, chat, "Resumed").status_code == 200
        assert len(calls) == 2


def test_export_rechecks_removed_skill_and_rejects_duplicate_fields(tmp_path, skill_receipt):
    from mile201.roles import RoleUnavailable

    _write(tmp_path, skill_receipt)
    lib = RoleLibrary(tmp_path, ())
    dest = tmp_path / "roles.json"
    export_roles(lib, dest)
    raw = dest.read_bytes()
    (tmp_path / "skills/sample/SKILL.en.md").unlink()
    with pytest.raises(RoleUnavailable):
        export_roles(lib, dest)
    assert dest.read_bytes() == raw
    altered = b'{"roles": [], ' + raw[1:]
    dest.write_bytes(altered)
    with pytest.raises(RoleUnavailable, match="role_file_invalid"):
        read_role_file(dest, hashlib.sha256(altered).hexdigest())

def test_copy_stays_bound_to_the_exact_role_when_a_second_role_reuses_its_prompt(tmp_path, skill_receipt):
    from test_gui_chat import local_provider
    from test_role_chat import _chat, _turn

    pytest.importorskip("miles201_chat")
    tx = skill_receipt
    roles = tx["components"][0]["detail"]["role_binding"]["roles"]
    roles.append({**roles[0], "id": "other"})
    _write(tmp_path, tx)
    draft = _draft(next(r for r in RoleLibrary(tmp_path, ()).roles if r["id"] == "skill:sample:reviewer"))
    draft["contractus"] = {"execution": {"backend": "ollama", "model": "test-model"}}
    with local_provider() as (config, calls), local_client(
        create_app(workspace=tmp_path, gui_chat_config=config)
    ) as client:
        auth = device_headers(client)
        first = client.post(BLUEPRINTS, headers=auth, json=draft).json()["id"]
        original = client.get(f"{BLUEPRINTS}/{first}", headers=auth).json()
        copy = dict(draft, name="second", derived_from={
            "blueprint_id": first, "version": 1, "sha256": original["content_sha256"],
        })
        copy.pop("module_role_origin")
        second = client.post(BLUEPRINTS, headers=auth, json=copy).json()["id"]
        copied = client.get(f"{BLUEPRINTS}/{second}", headers=auth).json()
        assert copied["module_role_origin"] is None
        chat = _chat(copied["chat_slot_id"])
        assert _turn(client, auth, chat, "Before").status_code == 200
        del roles[0]
        _write(tmp_path, tx)
        for slot in (original, copied):
            rejected = _turn(client, auth, _chat(slot["chat_slot_id"]), "After")
            assert rejected.status_code == 409 and rejected.json()["detail"] == "agent_role_source_removed"
        assert len(calls) == 1
        assert copied["verified_module_role_source"]["role_id"] == "reviewer"
