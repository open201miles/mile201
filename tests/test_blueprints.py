import sqlite3
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

from test_app import device_headers, local_client
from test_roles import MODULE, PREVIEW, PROMPT, REPO, _draft, _module

from mile201.app import create_app
from mile201.blueprints import REVISION_SCHEMA
from mile201.db import Mile201DB

BLUEPRINTS = "/api/agent-studio/blueprints"


def _payload(**changes):
    return {
        **_draft()["blueprint"], "name": "review-documentation", "title": "Review documentation",
        "expected_version": 0, "contractus": {"execution": {"backend": "ollama", "model": ""}}, **changes,
    }


def test_blueprint_history_restore_and_native_copy_are_device_owned(tmp_path):
    _, commit = _module(tmp_path)
    with local_client(create_app(workspace=tmp_path, role_module_pins=(f"{MODULE}={commit}",))) as client:
        owner = device_headers(client)
        peer = device_headers(client)
        assert client.get(BLUEPRINTS).status_code == 401
        payload = _payload(verified_module_role_source={"source_revision": "untrusted"})
        saved = client.post(BLUEPRINTS, headers=owner, json=payload).json()
        assert saved["version"] == 1
        url = f"{BLUEPRINTS}/{saved['id']}"
        revisions = url + "/revisions"
        original = client.get(url, headers=owner).json()
        assert original["module_role_origin"]["source_revision"] is None
        assert original["verified_module_role_source"] == {
            "source_revision": commit, "repository": REPO, "prompt_path": "prompts/review.md",
            "prompt_sha256": sha256(PROMPT.encode()).hexdigest(),
        }
        assert client.get(BLUEPRINTS, headers=peer).json()["blueprints"] == []
        assert client.get(url, headers=peer).status_code == 404
        assert client.get(revisions, headers=peer).status_code == 404
        assert client.get(revisions + "/1", headers=peer).status_code == 404
        assert client.get(revisions + "/diff?from_version=1&to_version=1", headers=peer).status_code == 404
        assert client.delete(url, headers=peer, params={"expected_version": 1}).status_code == 404
        assert client.post(revisions + "/1/restore", headers=peer, json={"expected_version": 1}).status_code == 404

        edit = _payload(expected_version=1, persona_prompt="Revised text")
        edit.pop("module_role_origin")  # v0.2.44 only sends this on initial selection.
        assert client.post(PREVIEW, headers=owner, json={"blueprint": edit}).json()["start_prompt"] == "Revised text"
        assert client.post(BLUEPRINTS, headers=peer, json=edit).status_code == 404
        assert client.post(BLUEPRINTS, headers=owner, json={
            **edit, "module_role_origin": {**original["module_role_origin"], "role_id": "replacement"},
        }).status_code == 409
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = list(pool.map(lambda _: client.post(BLUEPRINTS, headers=owner, json=edit).status_code, range(2)))
        assert sorted(attempts) == [200, 409]
        assert client.delete(url, headers=owner, params={"expected_version": 1}).status_code == 409
        history = client.get(revisions, headers=owner, params={"limit": 1}).json()
        assert history["schema"] == REVISION_SCHEMA and history["current_version"] == 2
        assert history["next_before_version"] == 2
        assert client.get(revisions, headers=owner, params={"before_version": 2}).json()["revisions"][0]["version"] == 1
        first = client.get(revisions + "/1", headers=owner).json()
        assert first["snapshot"]["persona_prompt"] == PROMPT and first["snapshot_sha256"] == saved["snapshot_sha256"]
        comparison = client.get(revisions + "/diff?from_version=1&to_version=2", headers=owner).json()
        assert "persona_prompt" in comparison["changed_fields"] and "Revised text" in comparison["diff"]
        assert comparison["from_sha256"] == first["snapshot_sha256"]
        assert client.post(revisions + "/1/restore", headers=owner, json={"expected_version": 1}).status_code == 409
        restored = client.post(revisions + "/1/restore", headers=owner, json={"expected_version": 2}).json()
        assert restored["version"] == 3 and restored["restored_from_version"] == 1
        current = client.get(url, headers=owner).json()
        assert current["persona_prompt"] == PROMPT and current["verified_module_role_source"] == original["verified_module_role_source"]
        source = {"blueprint_id": saved["id"], "version": 3, "sha256": current["content_sha256"]}
        copy = _payload(name="review-copy", derived_from=source)
        copy.pop("module_role_origin")
        assert client.post(BLUEPRINTS, headers=peer, json=copy).status_code == 404
        assert client.post(BLUEPRINTS, headers=owner, json={
            **copy, "derived_from": {**source, "sha256": "0" * 64},
        }).status_code == 409
        duplicate = client.post(BLUEPRINTS, headers=owner, json=copy).json()
        copied = client.get(f"{BLUEPRINTS}/{duplicate['id']}", headers=owner).json()
        assert copied["derived_from"] == source
        # The GUI confirms a copy only when it carries no origin of its own.
        assert copied["module_role_origin"] is None
        assert copied["verified_module_role_source"] == original["verified_module_role_source"]
        assert client.delete(url, headers=owner, params={"expected_version": 3}).status_code == 200
        assert client.get(url, headers=owner).status_code == 404
        assert client.post(BLUEPRINTS, headers=owner, json=edit).status_code == 404
        again = client.post(BLUEPRINTS, headers=owner, json=_payload()).json()
        assert again["version"] == 1 and again["id"] > saved["id"]  # The name is free again, the history is not reused.
        assert client.post(BLUEPRINTS, headers=owner, json=_payload()).status_code == 409
        assert client.post(BLUEPRINTS, headers=peer, json=_payload()).status_code == 200
        assert client.get(revisions, headers=owner).json()["current_version"] is None
        assert client.get(revisions + "/3", headers=owner).json()["restored_from_version"] == 1
        assert client.post(url + "/materialize", headers=owner, json={}).status_code in (404, 405)
        assert client.post(url + "/start", headers=owner, json={}).status_code in (404, 405)
        assert client.post("/api/device-auth/logout", headers=owner).status_code == 204
        assert client.get(revisions, headers=owner).status_code == 401


def test_restart_workspace_scope_and_unverified_snapshot(tmp_path):
    workspace = tmp_path / "work"
    repo, commit = _module(workspace)
    db = Mile201DB(workspace=workspace)
    with local_client(create_app(workspace=workspace, role_module_pins=(f"{MODULE}={commit}",))) as original:
        owner = device_headers(original)
        assert original.get(BLUEPRINTS, headers=owner).json()["blueprints"] == []
        old_origin = _payload()["module_role_origin"]
        assert original.post(BLUEPRINTS, headers=owner, json=_payload(module_role_origin={
            **old_origin, "source_revision": "0" * 40,
        })).status_code == 404
        assert original.post(BLUEPRINTS, headers=owner, json=_payload(expected_version=True)).status_code == 422
        assert original.post(BLUEPRINTS, headers=owner, json=_payload(persona_prompt="x" * (64 * 1024 + 1))).status_code == 422
        assert original.post(BLUEPRINTS, headers=owner, content=b"x" * (400 * 1024 + 1)).status_code == 413
        response = original.post(BLUEPRINTS, headers=owner, json=_payload(module_role_origin={
            **old_origin, "source_revision": commit,
        }))
        assert response.status_code == 200
        url = f"{BLUEPRINTS}/{response.json()['id']}"
    repo.rename(repo.with_name("removed-source"))
    with local_client(create_app(workspace=workspace)) as restarted:
        assert restarted.get(url, headers=owner).json()["verified_module_role_source"]["source_revision"] == commit
        assert restarted.post(BLUEPRINTS, headers=owner, json=_payload(name="unbound")).status_code == 503
        edit = _payload(expected_version=1, persona_prompt="Edited after restart")
        edit.pop("module_role_origin")
        assert restarted.post(BLUEPRINTS, headers=owner, json=edit).status_code == 200
        with sqlite3.connect(db.path) as conn:
            conn.execute("UPDATE device_blueprint_revisions SET snapshot_json='{}' WHERE version=1")
        assert restarted.get(url + "/revisions/1", headers=owner).status_code == 503
        assert restarted.post(url + "/revisions/1/restore", headers=owner, json={"expected_version": 2}).status_code == 503
        assert restarted.get(url, headers=owner).json()["version"] == 2
    with local_client(create_app(workspace=tmp_path / "other")) as other:
        assert other.get(BLUEPRINTS, headers=owner).status_code == 401
