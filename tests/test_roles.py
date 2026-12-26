import hashlib
import io
import json
import subprocess

import pytest
import uvicorn
from test_app import device_headers, local_client

from mile201.app import create_app
from mile201.cli import main
from mile201.roles import (
    INSTALL_SCHEMA,
    MODULE_SCHEMA,
    REPORT_SCHEMA,
    ROLE_FILE_SCHEMA,
    RoleLibrary,
    RoleUnavailable,
    _PinnedGit,
)
from mile201.roles import MODULE_MANIFEST as MANIFEST

LIBRARY = "/api/agenten/library"
PREVIEW = "/api/agent-studio/synthesize-prompt"
MODULE = "doc-fixture"
REPO = "https://github.com/open201miles/doc-fixture"
PROMPT = "Review the explicit fixture and record observations only."


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE).strip()


def _module(workspace, *, reference="prompts/review.md", visibility="public"):
    repo = workspace / "modules" / MODULE
    (repo / "prompts").mkdir(parents=True)
    _git(repo, "init", "--quiet")
    _git(repo, "remote", "add", "origin", REPO + ".git")
    (repo / "prompts" / "review.md").write_text(PROMPT, encoding="utf-8")
    (repo / MANIFEST).write_text(json.dumps({
        "schema": MODULE_SCHEMA,
        "id": MODULE,
        "visibility": visibility,
        "source_of_truth": {"type": "git-repository", "path": ".", "repository": REPO},
        "roles": [{"id": "reviewer", "label": "Documentation reviewer", "prompt": reference,
                   "providers": ["codex"], "starter": "must-never-start"}],
    }), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_one_bounded_reader_per_source_check(tmp_path, monkeypatch):
    repo, commit = _module(tmp_path)
    processes = []
    real = subprocess.Popen

    def observe(*args, **kwargs):
        child = real(*args, **kwargs)
        processes.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", observe)
    library = RoleLibrary(tmp_path, (f"{MODULE}={commit}",))
    assert library.roles[0]["prompt_text"] == PROMPT
    assert len(processes) == 2  # origin and one reader for HEAD, trees and blobs
    assert all(process.poll() == 0 for process in processes)
    processes.clear()
    fresh = library.current(verify=True)
    assert fresh.roles == library.roles and len(processes) == 2
    assert all(process.poll() == 0 for process in processes)
    # The next verification must still see a changed binding.
    _git(repo, "remote", "set-url", "origin", "https://github.com/example/mismatched")
    assert library.current(verify=True).unavailable == {MODULE: "role_origin_mismatch"}


def test_only_the_current_pinned_commit_can_supply_roles(tmp_path):
    repo, commit = _module(tmp_path)
    pins = (f"{MODULE}={commit}",)
    (repo / "prompts" / "review.md").write_text("changed", encoding="utf-8")
    assert RoleLibrary(tmp_path, pins).roles[0]["prompt_text"] == PROMPT
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qam", "New")
    assert _git(repo, "cat-file", "-t", commit) == "commit"
    library = RoleLibrary(tmp_path, pins)
    assert not library.roles and library.unavailable == {MODULE: "role_pin_mismatch"}
    _git(repo, "checkout", "--detach", commit)
    assert library.current(verify=True).roles[0]["prompt_text"] == PROMPT


def test_unborn_head_cannot_supply_a_role(tmp_path):
    repo = tmp_path / "modules" / MODULE
    repo.mkdir(parents=True)
    _git(repo, "init", "--quiet")
    _git(repo, "remote", "add", "origin", REPO)
    (repo / MANIFEST).write_text('{"roles":[{}]}', encoding="utf-8")
    library = RoleLibrary(tmp_path, (f"{MODULE}=" + "a" * 40,))
    assert not library.roles and library.unavailable == {MODULE: "role_git_read_failed"}


@pytest.mark.parametrize(("header", "error"), [
    (b"b" * 40 + b" commit 5\n", "role_pin_mismatch"),
    (b"a" * 40 + b" blob 5\n", "role_git_object_invalid"),
    (b"a" * 40 + b" commit 262145\n", "role_git_object_too_large"),
    (b"a" * 40 + b" commit 5", "role_git_object_invalid"),
    (b"HEAD missing\n", "role_git_read_failed"),
])
def test_bad_head_frame_is_rejected_before_payload(header, error):
    stream = io.BytesIO(header + (b"hello\n" if header.endswith(b"\n") else b""))
    with pytest.raises(RoleUnavailable, match=error):
        _PinnedGit._checked_object(stream, "a" * 40, "commit", 256 * 1024)
    assert stream.tell() == len(header)


def test_commit_frame_must_be_complete_and_match_pin():
    oid = hashlib.sha1(b"commit 5\0hello", usedforsecurity=False).hexdigest()
    header = f"{oid} commit 5\n".encode()
    for payload in (b"hell", b"wrong\n", b"hello!"):
        with pytest.raises(RoleUnavailable, match="role_git_object_invalid"):
            _PinnedGit._checked_object(io.BytesIO(header + payload), oid, "commit", 256 * 1024)


def test_oversized_prompt_does_not_consume_or_hide_the_following_role(tmp_path):
    repo, _ = _module(tmp_path)
    doc = json.loads((repo / MANIFEST).read_text(encoding="utf-8"))
    roles = doc["roles"]
    roles.insert(0, {**roles[0], "id": "large", "prompt": "prompts/large.md"})
    (repo / MANIFEST).write_text(json.dumps(doc), encoding="utf-8")
    (repo / "prompts/large.md").write_bytes(b"a" * (512 * 1024))
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Two roles")
    commit = _git(repo, "rev-parse", "HEAD")
    result = RoleLibrary(tmp_path, (f"{MODULE}={commit}",))
    by_id = {entry["role_id"]: entry for entry in result.roles}
    assert not by_id["large"]["draft_available"]
    assert by_id["reviewer"]["prompt_text"] == PROMPT


@pytest.mark.parametrize("line", [
    b"missing\n",
    b"{oid} commit 5\nhello\n",
    b"{oid} blob -1\n",
    b"{oid} blob 5\nhell",
    b"{oid} blob 5\nhello!",
    b"{oid} blob 5\nwrong\n",
    b"{oid} blob 5" + b"0" * 140,
])
def test_role_object_requires_identity_type_size_complete_bytes_and_separator(line):
    oid = "b6fc4c620b67d95f953a5c1c1230aaab5db5a1b0"  # Git blob for 'hello'
    with pytest.raises(RoleUnavailable, match="role_git_object_invalid"):
        _PinnedGit._checked_object(io.BytesIO(line.replace(b"{oid}", oid.encode())), oid, "blob", 5)


def test_batch_preserves_line_breaks_and_rejects_excess_before_reading_contents():
    oid = "b6fc4c620b67d95f953a5c1c1230aaab5db5a1b0"
    header = f"{oid} blob 5\n".encode()
    stream = io.BytesIO((header + b"hello\n") * 2)
    assert _PinnedGit._checked_object(stream, oid, "blob", 5) == b"hello"
    with pytest.raises(RoleUnavailable, match="role_git_object_too_large"):
        _PinnedGit._checked_object(stream, oid, "blob", 4)
    assert stream.read() == b"hello\n"


def _draft(**changes):
    return {"blueprint": {
        "kind": "role",
        "persona_prompt": PROMPT,
        "module_role_origin": {"schema": "bach.module-role-origin.v1", "source": "module_manifest_role",
                               "module_id": MODULE, "role_id": "reviewer", "source_revision": None},
        **changes,
    }}


def test_native_cli_role_binding_reads_committed_bytes_and_keeps_drafts_inert(tmp_path, monkeypatch):
    repo, commit = _module(tmp_path)
    (repo / "prompts" / "review.md").write_text("Uncommitted text", encoding="utf-8")
    unbound = tmp_path / "modules" / "unbound"
    unbound.mkdir()
    (unbound / MANIFEST).write_text("not a manifest", encoding="utf-8")
    apps = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: apps.append(app))
    assert main(["serve", "--workspace", str(tmp_path), "--control-port", "0",
                 "--role-module", f"{MODULE}={commit}"]) == 0
    with local_client(apps[0]) as client:
        assert client.get(LIBRARY).status_code == 401
        assert client.post(PREVIEW, json=_draft()).status_code == 401
        auth = device_headers(client)
        catalogue = client.get(LIBRARY, headers=auth).json()
        assert len(catalogue["templates"]) == 1
        role = catalogue["templates"][0]
        assert role["prompt_text"] == PROMPT and role["draft_available"]
        assert role["source_revision"] == commit and role["repository"] == REPO
        assert "starter" not in role
        preview = client.post(PREVIEW, headers=auth, json=_draft(persona_prompt="Edited preview"))
        assert preview.json() == {
            "start_prompt": "Edited preview", "draft_only": True, "worker_started": False,
            "runtime_prompt_composed": False,
        }
        assert client.post(PREVIEW, headers=auth, json=_draft(module_role_origin={})).status_code == 422
        assert client.post(PREVIEW, headers=auth, json=_draft(module_role_origin={
            **_draft()["blueprint"]["module_role_origin"], "source_revision": "a" * 40,
        })).status_code == 404
        assert client.post("/api/agent-studio/blueprints", headers=auth, json=_draft()).status_code == 422
        assert client.post("/api/agent-studio/blueprints/1/start", headers=auth, json={}).status_code == 422  # Starting needs a request body.
        assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
        assert client.get(LIBRARY, headers=auth).status_code == 401


def test_exported_roles_work_without_git_and_module_checkouts(tmp_path, monkeypatch, capsys):
    _repo, commit = _module(tmp_path)
    exported, package = tmp_path / "roles.json", tmp_path / "package"
    export = ["export-roles", "--workspace", str(tmp_path), "--output", str(exported), "--role-module"]
    assert main([*export, f"{MODULE}=" + "a" * 40]) == 1 and not exported.exists()
    assert main([*export, f"{MODULE}={commit}"]) == 0
    digest = capsys.readouterr().out.strip()
    expected = RoleLibrary(tmp_path, (f"{MODULE}={commit}",)).roles

    monkeypatch.setattr("mile201.roles.shutil.which", lambda _name: None)
    apps = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: apps.append(app))
    serve = ["serve", "--workspace", str(package), "--control-port", "0", "--role-library", str(exported)]
    assert main([*serve, "--role-library-sha256", digest]) == 0
    with local_client(apps[0]) as client:
        auth = device_headers(client)
        assert client.get(LIBRARY, headers=auth).json()["templates"] == expected
        assert client.post(PREVIEW, headers=auth, json=_draft()).status_code == 200

    assert main(serve) == 1
    assert main([*serve, "--role-library-sha256", digest, "--role-module", f"{MODULE}={commit}"]) == 1
    exported.write_bytes(exported.read_bytes() + b" ")
    assert main([*serve, "--role-library-sha256", digest]) == 1
    assert "role_file_hash_mismatch" in capsys.readouterr().err
    assert len(apps) == 1


def test_export_and_start_name_what_is_wrong(tmp_path, capsys):
    _repo, commit = _module(tmp_path, reference="prompts/missing.md")
    exported = tmp_path / "roles.json"
    export = ["export-roles", "--workspace", str(tmp_path), "--output", str(exported), "--role-module"]
    assert main([*export, f"UPPER={commit}"]) == 1 and "'UPPER'" in capsys.readouterr().err
    # A package must not ship a role without its text.
    assert main([*export, f"{MODULE}={commit}"]) == 1 and not exported.exists()
    assert f"role_prompt_unreadable: {MODULE}:reviewer" in capsys.readouterr().err
    for content in ("no JSON", "[]", json.dumps({"schema": ROLE_FILE_SCHEMA, "roles": "text"}),
                    json.dumps({"schema": ROLE_FILE_SCHEMA, "roles": [{"id": "incomplete"}]})):
        exported.write_text(content, encoding="utf-8")
        assert main(["serve", "--workspace", str(tmp_path / "package"), "--role-library", str(exported),
                     "--role-library-sha256", hashlib.sha256(exported.read_bytes()).hexdigest()]) == 1
        assert "role library rejected (role_file_invalid)" in capsys.readouterr().err


def test_modules_without_roles_start_no_git_process(tmp_path, monkeypatch):
    repo, commit = _module(tmp_path)
    for name, manifest in (("plain", {"schema": MODULE_SCHEMA, "id": "plain"}), ("broken", None)):
        (tmp_path / "modules" / name).mkdir()
        (tmp_path / "modules" / name / MANIFEST).write_text(json.dumps(manifest) if manifest else "{", encoding="utf-8")
    used = []
    run = subprocess.run
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: (used.append(kwargs["cwd"].name), run(*args, **kwargs))[1])
    library = RoleLibrary(tmp_path, (f"{MODULE}={commit}", "plain=" + "a" * 40, "broken=" + "b" * 40))
    assert [role["module_id"] for role in library.roles] == [MODULE]
    assert set(used) == {MODULE}
    assert list(library.unavailable) == ["broken"]  # An unreadable manifest still goes through the full check.

    # Without Git the list is empty for a reason: say so even when other modules declare no roles.
    monkeypatch.setattr("mile201.roles.shutil.which", lambda _name: None)
    library = RoleLibrary(tmp_path, (f"{MODULE}={commit}", "plain=" + "a" * 40))
    assert library.roles == [] and library.reason == "role_sources_unavailable"
    monkeypatch.undo()

    # The checked-out file never supplies a role: an added one is ignored, the committed one is used.
    document = json.loads((repo / MANIFEST).read_text(encoding="utf-8"))
    document["roles"].append({**document["roles"][0], "id": "added"})
    (repo / MANIFEST).write_text(json.dumps(document), encoding="utf-8")
    assert [role["role_id"] for role in RoleLibrary(tmp_path, (f"{MODULE}={commit}",)).roles] == ["reviewer"]


def test_installed_roles_require_native_verified_bindings_and_matching_git_state(tmp_path):
    repo, commit = _module(tmp_path)
    proof = {"provider_id": MODULE, "head": commit, "repository": REPO}
    binding = {
        "catalog_id": MODULE, "placement_id": MODULE, "commit": commit, "repository": REPO,
        "provider_manifest": MANIFEST, "provider_verified": False, "verification": proof,
    }
    receipt = tmp_path / "ocean.install.json"
    contents = {
        "schema": INSTALL_SCHEMA, "workspace": str(tmp_path),
        "plan": {"transaction": {"schema": REPORT_SCHEMA, "apply": True, "components": [
            {"ref": f"module:{MODULE}", "kind": "module", "status": "resolved", "detail": {"binding": binding}},
        ]}},
    }
    receipt.write_text(json.dumps(contents), encoding="utf-8")
    with local_client(create_app(workspace=tmp_path)) as app:
        auth = device_headers(app)
        assert app.get(LIBRARY, headers=auth).status_code == 503
    binding["provider_verified"] = True
    receipt.write_text(json.dumps(contents), encoding="utf-8")
    with local_client(create_app(workspace=tmp_path)) as app:
        http = app.get(LIBRARY, headers=auth)
        assert http.status_code == 200 and http.json()["templates"][0]["prompt_text"] == PROMPT
    _git(repo, "remote", "set-url", "origin", "https://github.com/example/mismatched")
    with local_client(create_app(workspace=tmp_path)) as app:
        assert app.get(LIBRARY, headers=auth).status_code == 503


def test_private_and_outside_manifests_do_not_create_available_roles(tmp_path):
    for folder, options in (("private", {"visibility": "private"}), ("unsafe", {"reference": "../outside.md"})):
        workspace = tmp_path / folder
        _, commit = _module(workspace, **options)
        (workspace / "modules" / "outside.md").write_text("Outside module", encoding="utf-8")
        with local_client(create_app(workspace=workspace, role_module_pins=(f"{MODULE}={commit}",))) as client:
            auth = device_headers(client)
            catalogue = client.get(LIBRARY, headers=auth)
            assert catalogue.status_code == 503 and "Outside module" not in catalogue.text
            assert client.post(PREVIEW, headers=auth, json=_draft()).status_code == 503

def test_verified_copies_and_git_free_exports_keep_the_same_source_proof(tmp_path):
    from mile201.blueprints import _role_source
    from mile201.roles import export_roles, read_role_file

    repo, commit = _module(tmp_path)
    library = RoleLibrary(tmp_path, (f"{MODULE}={commit}",))
    original = _role_source(library, _draft()["blueprint"])
    copied = dict(original, module_role_origin=None)
    export = tmp_path / "roles.json"
    proof = export_roles(library, export)
    exported = RoleLibrary(None, (), read_role_file(export, proof))
    assert exported.source_reason(copied, verify=True) is None
    changed = {**original, "verified_module_role_source": {
        **original["verified_module_role_source"], "prompt_sha256": "0" * 64,
    }}
    assert exported.source_reason(changed) == "agent_role_source_changed"
    _git(repo, "remote", "set-url", "origin", "https://example.invalid/unverified")
    assert library.source_reason(copied, verify=True) == "agent_role_source_unavailable"
    assert exported.source_reason(copied, verify=True) is None
    _git(repo, "remote", "set-url", "origin", REPO)
    assert library.source_reason(copied, verify=True) is None
