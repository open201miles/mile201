import json
import sys
from types import SimpleNamespace

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app
from mile201.governance import Locks

INSTALLED = SimpleNamespace(get_loaded_module=lambda _: object())


@pytest.fixture
def folders(tmp_path, monkeypatch):
    path = tmp_path / "lock_roots.json"
    monkeypatch.setenv("MILE201_LOCK_ROOTS", str(path))

    def write(*paths):
        path.write_text(json.dumps({"roots": [{"path": str(item)} for item in paths]}), encoding="utf-8")

    return write


@pytest.fixture
def scanner(monkeypatch):
    """Stands in for the scan of lock-master, which the test environment may not have."""
    def kind(word):
        return lambda path: path.name.startswith(f"LOCK.{word}")

    def collect_locks(config):
        fake.calls += 1
        return fake.found

    fake = SimpleNamespace(
        found=[], calls=0, collect_locks=collect_locks,
        load_config=lambda path: json.loads(path.read_text(encoding="utf-8")),
        lock_utils=SimpleNamespace(
            is_user_lock=kind("user"), is_condition_lock=kind("condition"), is_until_lock=kind("until")),
    )
    monkeypatch.setitem(sys.modules, "lock_scan", fake)
    return fake


def _unknown(answer, error):
    return (answer["availability"], answer["error"], answer["count"], answer["locks"]) == ("unavailable", error, None, [])


def test_an_unknown_state_is_never_zero_locks(folders, scanner, tmp_path, monkeypatch):
    assert _unknown(Locks(SimpleNamespace(get_loaded_module=lambda _: None)).read(), "lock_module_not_configured")
    assert _unknown(Locks(INSTALLED).read(), "lock_folders_not_configured")
    folders()
    assert _unknown(Locks(INSTALLED).read(), "lock_folders_not_configured")
    folders(tmp_path / "gone")
    assert _unknown(Locks(INSTALLED).read(), "lock_folders_missing")
    assert scanner.calls == 0
    folders(tmp_path)
    assert Locks(INSTALLED).read()["count"] == 0
    scanner.collect_locks = lambda config: 1 / 0
    assert _unknown(Locks(INSTALLED).read(), "lock_scan_failed")
    monkeypatch.setitem(sys.modules, "lock_scan", None)  # The package is installed, its scan is not.
    locks = Locks(INSTALLED)
    assert _unknown(locks.read(), "lock_module_unavailable") and locks.reason_code == "lock_module_unavailable"


def test_locks_show_name_area_and_kind_only(folders, scanner, tmp_path):
    folders(tmp_path, tmp_path / "gone")
    scanner.found = [{"path": f"/SECRET/{name}", "scope": scope, "owner": "SECRET", "release_condition": "SECRET"}
                     for name, scope in (("LOCK.txt", ""), ("LOCK.user.demo.txt", "demo"), ("LOCK.until.x.txt", "x"))]
    locks = Locks(INSTALLED)
    answer = locks.read()
    assert [(item["name"], item["scope"], item["type"]) for item in answer["locks"]] == [
        ("LOCK.txt", None, "project"), ("LOCK.user.demo.txt", "demo", "user"), ("LOCK.until.x.txt", "x", "until")]
    assert (answer["availability"], answer["error"], answer["count"]) == ("partial", "lock_folder_missing", 3)
    assert "SECRET" not in json.dumps(answer) and tmp_path.name not in json.dumps(answer)
    locks.read()
    assert scanner.calls == 1


def test_the_page_needs_a_paired_device_and_reads_real_locks(folders, tmp_path):
    pytest.importorskip("lock_scan", exc_type=ImportError)
    project = tmp_path / "project"
    project.mkdir()
    held = project / "LOCK.user.demo.txt"
    held.write_text("owner: SECRET\npurpose: SECRET\n", encoding="utf-8")
    folders(project)
    app = create_app(workspace=tmp_path / "ws", adapters=AdapterRegistry(profile="marker"))
    with local_client(app) as client:
        assert client.get("/api/governance/locks").status_code == 401
        client.headers.update(device_headers(client))
        answer = client.get("/api/governance/locks")
        assert "SECRET" not in answer.text and tmp_path.name not in answer.text
        assert [(item["name"], item["type"]) for item in answer.json()["locks"]] == [("LOCK.user.demo.txt", "user")]
        status = client.get("/api/governance/status").json()
        assert (status["availability"], status["lock_count"]) == ("available", 1)
        page = next(item for item in client.get("/api/gui/capabilities").json()["pages"] if item["id"] == "locks")
        assert page == {"id": "locks", "path": "/governance/sperren", "status": "configured", "missing": []}
    assert held.read_text(encoding="utf-8").startswith("owner")
