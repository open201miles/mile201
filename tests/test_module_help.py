"""Inventory exposes only the launch receipt and fixed README language codes."""
import json
import subprocess

from test_app import device_headers, local_client

from mile201.adapters import MARKER_ADAPTER_SPECS, AdapterRegistry, _readme_languages
from mile201.app import create_app
from mile201.roles import INSTALL_SCHEMA, MODULE_MANIFEST, REPORT_SCHEMA


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE).strip()


def test_source_and_help_are_bound_at_launch_and_on_refresh(tmp_path, monkeypatch):
    folder = tmp_path / "modules" / "USMC"
    folder.mkdir(parents=True)
    _git(folder, "init", "-q")
    (folder / "README.md").write_text("private-working-copy-content", encoding="utf-8")
    (folder / "README_de.md").write_text("", encoding="utf-8")
    _git(folder, "add", "--", "README.md", "README_de.md")
    _git(folder, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "en")
    revision = _git(folder, "rev-parse", "HEAD")
    (folder / "README_de.md").write_text("Deutsch", encoding="utf-8")
    (folder / "README.md").unlink()
    _git(folder, "add", "--", "README.md", "README_de.md")
    _git(folder, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "de")
    newer = _git(folder, "rev-parse", "HEAD")
    repository = "https://github.com/open201miles/usmc"
    binding = {
        "catalog_id": "USMC", "placement_id": "USMC", "repository": repository, "commit": revision,
        "provider_manifest": MODULE_MANIFEST, "provider_verified": True,
        "verification": {"provider_id": "USMC", "repository": repository, "head": revision},
    }
    receipt = {"schema": INSTALL_SCHEMA, "workspace": str(tmp_path.resolve()), "plan": {"transaction": {
        "schema": REPORT_SCHEMA, "apply": True, "components": [
            {"ref": "module:USMC", "kind": "module", "status": "resolved", "detail": {"binding": binding}}]}}}

    def inventory():
        (tmp_path / "ocean.install.json").write_text(json.dumps(receipt), encoding="utf-8")
        app = create_app(workspace=tmp_path, adapters=AdapterRegistry(profile="marker"))
        with local_client(app) as client:
            client.headers.update(device_headers(client))
            rows = []
            for response in (client.get("/api/modules"), client.post("/api/modules/refresh")):
                assert response.status_code == 200 and str(tmp_path) not in response.text
                assert "private-working-copy-content" not in response.text
                rows.append(next(m for m in response.json()["modules"] if m["id"] == "USMC"))
            assert rows[0]["readme_languages"] == rows[1]["readme_languages"]
            return rows[0]

    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-the-module"))
    row = inventory()
    assert row["source_commit"] == revision and row["installation_kind"] == "git"
    assert row["readme_languages"] == ["en"]
    assert _readme_languages(tmp_path, "USMC", newer) == ("de",)
    (folder / ".git" / "objects" / "info" / "alternates").touch()
    assert _readme_languages(tmp_path, "USMC", newer) == ()
    binding["verification"]["head"] = newer
    row = inventory()
    assert row["installation_kind"] is None and row["source_commit"] is None and row["readme_languages"] == []


def test_catalog_or_custom_registry_never_supplies_installed_help(tmp_path):
    module = next(spec for spec in MARKER_ADAPTER_SPECS if spec.module_id == "mile201")
    stale = {"id": module.module_id, "status": "available", "detail": {"source_commit": module.source_commit}}
    registry = AdapterRegistry(profile="marker")

    def snapshot():
        return registry.module_api_snapshot([stale])[0][0]

    assert snapshot()["source_commit"] is None and not snapshot()["readme_languages"]
    registry.bind_installation({"mile201": "a" * 40}, None, None, workspace=tmp_path)
    assert snapshot()["installation_kind"] == "git" and snapshot()["readme_languages"] == []
    registry.bind_installation({"mile201": "../private"}, None, None, workspace=tmp_path)
    assert snapshot()["installation_kind"] is None and snapshot()["source_commit"] is None
    registry = AdapterRegistry(profile="marker", specs=(module,))
    registry.bind_installation({"mile201": "a" * 40}, None, None, workspace=tmp_path)
    assert "installation_kind" not in snapshot()


def test_marker_profile_modules_require_own_source_evidence_and_never_change_readiness(tmp_path):
    registry = AdapterRegistry(profile="marker")
    tray_id = next(s.module_id for s in registry.specs if s.repo_url.endswith("/201miles-tray"))
    optional = {"agents-heart": "agents-heart", "clutch": "clutch", tray_id: "201miles-tray"}
    candidates = {spec.module_id: spec for spec in registry.specs if spec.module_id in optional}
    rows = [{"id": name, "status": "unavailable", "detail": {"reason": "optional_module_not_installed"}}
            for name in optional]
    assert registry.module_api_snapshot(rows)[0] == []
    commits = {name: str(n) * 40 for n, name in enumerate(optional, 1)}
    registry.bind_installation(commits, None, None, workspace=tmp_path)
    reports, composition = registry.module_api_snapshot(rows)
    assert {row["id"]: row["source_commit"] for row in reports} == commits
    assert all(not row["available"] and not row["required"] and row["installation_kind"] == "git"
               and row["reason"] == "optional_module_not_installed" for row in reports)
    assert not set(composition["missing_required"]) & set(optional)
    assert {k: v.repo_url for k, v in candidates.items()} == {
        name: f"https://github.com/open201miles/{repo}" for name, repo in optional.items()
    }
    registry.bind_installation({"agents-heart": "0" * 40, "clutch": "latest"}, None, None, workspace=tmp_path)
    assert registry.module_api_snapshot(rows)[0] == []
    rows[0].update(status="available", detail={})
    row, = registry.module_api_snapshot(rows)[0]
    assert row["available"] and row["source_commit"] is None and not row["readme_languages"]
