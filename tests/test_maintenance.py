from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.agent_memory import AgentMemory
from mile201.app import create_app
from mile201.maintenance import BACKUP_MISSING, Maintenance, build_maintenance_router

MEMORY_PATH = "/api/memory/cognitive-state"
DAEMON_PATH = "/api/daemon/status"
WARTUNG_PATH = "/api/wartung/status"


def _caps_entry(client, path):
    caps = client.get("/api/gui/capabilities").json()
    page = next(item for item in caps["pages"] if item["id"] == "maintenance")
    endpoint = next(item for item in caps["endpoints"] if item["path"] == path)
    return page, endpoint


def test_maintenance_endpoints_require_auth(tmp_path):
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        for path in (MEMORY_PATH, DAEMON_PATH, WARTUNG_PATH):
            assert client.get(path).status_code == 401


def test_wartung_honestly_reports_missing_backup_provider(tmp_path):
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        client.headers.update(device_headers(client))
        resp = client.get(WARTUNG_PATH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["schema"] == "mile201.wartung-status.v1"
        assert body["availability"] == "unavailable"
        assert body["error"] == BACKUP_MISSING
        assert body["backup"] is None

        page, endpoint = _caps_entry(client, WARTUNG_PATH)
        assert endpoint["available"] is False
        assert endpoint["reason_code"] == BACKUP_MISSING
        assert BACKUP_MISSING in page["missing"]


def _backup_receipt(root, db, ago=0):
    root.mkdir(exist_ok=True)
    time = (datetime.now(timezone.utc) - timedelta(hours=ago)).replace(microsecond=0)
    snapshot = root / (db.stem + time.strftime(".%Y%m%dT%H%M%SZ.db"))
    snapshot.write_bytes(b"synthetic copy")
    receipt = root / (db.stem + ".heartbeat.json")
    receipt.write_text(json.dumps({
        "db": str(db), "name": db.stem, "integrity": "ok", "utc": time.isoformat(),
        "snapshot": snapshot.name, "bytes": snapshot.stat().st_size,
    }), encoding="utf-8")
    return receipt, snapshot


def test_backup_status_from_bound_heartbeats_not_database_contents(tmp_path, monkeypatch):
    folder = tmp_path / "snapshots"
    monkeypatch.setenv("MILE201_BACKUP_DIR", str(folder))
    monkeypatch.setenv("MILE201_BACKUP_DATABASES", "mile201.db,mile201.scheduler.db")
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        assert client.get(WARTUNG_PATH).status_code == 401
        client.headers.update(device_headers(client))
        db = client.app.state.db.path
        _backup_receipt(folder, db)
        assert client.get(WARTUNG_PATH).json()["error"] == "backup_receipt_missing"
        second, archive = _backup_receipt(folder, db.with_name("mile201.scheduler.db"), ago=2)
        _backup_receipt(folder, db.with_name("unrelated.db"))
        before = {p.name: p.read_bytes() for p in folder.iterdir()}
        body = client.get(WARTUNG_PATH).json()
        assert body["availability"] == "available" and body["error"] is None
        report = body["backup"]
        assert report["source"] == "snapshot_heartbeat" and report["backup_count"] == 2
        assert report["oldest_backup"] == json.loads(second.read_text(encoding="utf-8"))["utc"]
        assert report["oldest_backup"] < report["last_backup"]
        assert "mile201.db" not in json.dumps(body) and "snapshots" not in json.dumps(body)
        page, endpoint = _caps_entry(client, WARTUNG_PATH)
        assert endpoint["available"] and endpoint["reason_code"] is None
        assert page["status"] == "configured" and BACKUP_MISSING not in page["missing"]
        assert {p.name: p.read_bytes() for p in folder.iterdir()} == before
        archive.unlink()
        assert client.get(WARTUNG_PATH).json()["error"] == "backup_receipt_missing"
        archive.write_bytes(b"wrong size")
        assert client.get(WARTUNG_PATH).json()["error"] == "backup_receipt_invalid"


@pytest.mark.parametrize("defect", [
    "relative", "redirect", "symlink", "foreign", "bad-integrity", "extra", "name", "duplicate", "not-json",
    "bad-size", "naive", "future", "out-of-date", "path-in-name", "unbound", "unknown-db", "oversize", "stale",
])
def test_unconfirmed_backup_is_never_counted(tmp_path, monkeypatch, defect):
    folder = tmp_path / "snapshots"
    monkeypatch.setenv("MILE201_BACKUP_DIR", str(folder))
    monkeypatch.delenv("MILE201_BACKUP_DATABASES", raising=False)
    reason = "backup_receipt_invalid"
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        client.headers.update(device_headers(client))
        db = client.app.state.db.path
        receipt, archive = _backup_receipt(folder, db, ago=49 if defect == "stale" else -2 if defect == "future" else 0)
        data = json.loads(receipt.read_text(encoding="utf-8"))
        if defect == "stale":
            reason = "backup_receipt_stale"
        if defect in {"relative", "unbound", "unknown-db"}:
            reason = "backup_configuration_invalid"
            if defect == "relative":
                monkeypatch.setenv("MILE201_BACKUP_DIR", "snapshots")
            else:
                monkeypatch.setenv("MILE201_BACKUP_DATABASES",
                                   "other.db" if defect == "unbound" else "mile201.db,../private.db")
        if defect in {"redirect", "symlink"}:
            original = receipt if defect == "redirect" else archive
            target = tmp_path / "not-in-the-archive"
            original.rename(target)
            try:
                original.symlink_to(target)
            except OSError:
                pytest.skip("Symlink creation unavailable")
        elif defect == "duplicate":
            receipt.write_text('{"db":"hidden",' + json.dumps(data)[1:], encoding="utf-8")
        elif defect in {"not-json", "oversize"}:
            receipt.write_bytes(b"{" if defect == "not-json" else b" " * 16384 + json.dumps(data).encode())
        else:
            changes = {
                "foreign": {"db": str(tmp_path / db.name)}, "bad-integrity": {"integrity": "failed"},
                "extra": {"secret": "private text"}, "name": {"name": "other"}, "bad-size": {"bytes": True},
                "naive": {"utc": data["utc"][:19]}, "out-of-date": {"utc": "2032-01-01T00:00:00+00:00"},
                "path-in-name": {"snapshot": "../" + archive.name},
            }
            receipt.write_text(json.dumps({**data, **changes.get(defect, {})}), encoding="utf-8")
        response = client.get(WARTUNG_PATH)
        assert response.status_code == 200 and response.json()["error"] == reason
        assert response.json()["backup"] is None and response.json()["availability"] == "unavailable"
        assert not any(word in response.text for word in ("snapshot", "mile201.db", "private text", "hidden"))
        page, endpoint = _caps_entry(client, WARTUNG_PATH)
        assert not endpoint["available"] and endpoint["reason_code"] == reason and reason in page["missing"]


def test_memory_without_provider_reports_unavailable_without_fake_zeros(tmp_path):
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        client.headers.update(device_headers(client))
        resp = client.get(MEMORY_PATH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["availability"] == "unavailable"
        assert body["error"] == "memory_provider_not_configured"
        assert body["langzeit_gedaechtnis"] is None

        page, endpoint = _caps_entry(client, MEMORY_PATH)
        assert endpoint["available"] is False
        assert endpoint["reason_code"] == "memory_provider_not_configured"
        assert "memory_provider_not_configured" in page["missing"]


def test_memory_missing_store_is_not_created(tmp_path):
    pytest.importorskip("usmc")
    workspace = tmp_path / "ws"
    with local_client(create_app(workspace=workspace, adapters=AdapterRegistry(profile="marker"))) as client:
        client.headers.update(device_headers(client))
        db_path = client.app.state.db.path
        mem_file = db_path.with_name(db_path.name + ".memory.db")
        assert not mem_file.exists()

        resp = client.get(MEMORY_PATH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["availability"] == "unavailable"
        assert body["error"] == "memory_store_not_initialized"
        assert body["langzeit_gedaechtnis"] is None
        assert not mem_file.exists()


def test_memory_returns_only_integer_counts_and_hides_paths(tmp_path):
    usmc = pytest.importorskip("usmc")
    workspace = tmp_path / "ws"
    with local_client(create_app(workspace=workspace, adapters=AdapterRegistry(profile="marker"))) as client:
        client.headers.update(device_headers(client))
        db_path = client.app.state.db.path
        mem_file = db_path.with_name(db_path.name + ".memory.db")
        seed = usmc.USMCClient(db_path=mem_file, agent_id="secret-agent-id")
        seed.add_fact("system", "secret_key", "SECRET_VALUE", confidence=0.9)
        seed.add_working("SECRET_WORKING")
        seed.add_lesson("secret", "SECRET_LESSON", "title")

        resp = client.get(MEMORY_PATH)
        assert resp.status_code == 200
        text = resp.text
        assert str(mem_file) not in text
        assert "db_path" not in text
        assert "secret-agent-id" not in text
        assert "SECRET_" not in text

        body = resp.json()
        assert body["schema"] == "mile201.cognitive-state.v1"
        assert body["availability"] == "available"
        assert body["source"] == "usmc"
        assert body["scope"] == "workspace_totals"
        assert body["error"] is None
        lzg = body["langzeit_gedaechtnis"]
        assert lzg["facts"]["count"] == 1
        assert lzg["working"]["count"] == 1
        assert lzg["lessons"]["count"] == 1
        assert lzg["sessions"]["count"] == 0

        page, endpoint = _caps_entry(client, MEMORY_PATH)
        assert endpoint["available"] is True
        assert endpoint["reason_code"] is None
        assert page["status"] == "configured"


def test_memory_corrupt_or_invalid_payload_fails_honestly(tmp_path):
    pytest.importorskip("usmc")
    workspace = tmp_path / "ws"
    with local_client(create_app(workspace=workspace, adapters=AdapterRegistry(profile="marker"))) as client:
        client.headers.update(device_headers(client))
        db_path = client.app.state.db.path
        mem_file = db_path.with_name(db_path.name + ".memory.db")
        mem_file.write_bytes(b"not-a-sqlite-database")

        resp = client.get(MEMORY_PATH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["availability"] == "unavailable"
        assert body["error"] == "memory_status_unavailable"
        assert str(mem_file) not in resp.text

    # Invalid count types must be rejected as memory_status_invalid.
    db_file = tmp_path / "valid.memory.db"
    db_file.write_bytes(b"placeholder")

    class BadClient:
        def __init__(self, db_path, agent_id):
            pass

        def get_status(self):
            return {
                "facts_count": True,
                "lessons_count": -1,
                "working_count": "2",
                "sessions_count": 0,
            }

    fake_memory = SimpleNamespace(path=db_file, client=BadClient)
    fake_scheduler = SimpleNamespace(status=lambda: {"state": "unavailable", "reason_code": "scheduler_provider_not_configured"})
    body = Maintenance(fake_memory, fake_scheduler).cognitive_state()
    assert body["availability"] == "unavailable"
    assert body["error"] == "memory_status_invalid"
    assert body["langzeit_gedaechtnis"] is None


def test_memory_symlink_is_rejected(tmp_path):
    target = tmp_path / "real.db"
    target.write_bytes(b"x")
    link = tmp_path / "link.memory.db"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symlinks require elevated privileges on this host")

    class DummyClient:
        def __init__(self, db_path, agent_id):
            raise AssertionError("Must not open symlink")

        def get_status(self):
            return {}

    fake_memory = SimpleNamespace(path=link, client=DummyClient)
    fake_scheduler = SimpleNamespace(status=lambda: {"state": "unavailable", "reason_code": "x"})
    body = Maintenance(fake_memory, fake_scheduler).cognitive_state()
    assert body["availability"] == "unavailable"
    assert body["error"] == "memory_store_unavailable"


def test_daemon_without_scheduler_returns_503_honestly(tmp_path):
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        client.headers.update(device_headers(client))
        resp = client.get(DAEMON_PATH)
        assert resp.status_code == 503
        assert resp.json()["detail"] == "scheduler_module_unavailable"


def test_daemon_reports_sanitized_stats_and_loop_state(tmp_path):
    today = datetime.now(timezone.utc).strftime("%Y-%m-%dT09:00:00+00:00")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE runs (scheduled_for TEXT, attempt INTEGER, status TEXT, output TEXT, error TEXT, job_id TEXT)")
    conn.executemany(
        "INSERT INTO runs (scheduled_for, attempt, status, output, error, job_id) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (today, 2, "succeeded", "SECRET_OUTPUT", "", "secret-device-job-1"),
            (today, 1, "failed", "", "SECRET_TRACEBACK", "secret-device-job-2"),
            ("2025-01-01T00:00:00+00:00", 1, "weird_state", "", "", "secret-device-job-3"),
        ],
    )

    class FakeStore:
        def list_jobs(self):
            return [
                {"id": "secret-1", "enabled": 1, "exhausted": 0, "payload_json": "SECRET_PROMPT"},
                {"id": "secret-2", "enabled": 0, "exhausted": 0, "payload_json": "SECRET_PROMPT"},
                {"id": "secret-3", "enabled": 1, "exhausted": 1, "payload_json": "SECRET_PROMPT"},
            ]

        @contextmanager
        def read_connection(self):
            yield conn

    class FakeScheduler:
        def status(self):
            return {
                "state": "available",
                "reason_code": None,
                "execution_enabled": True,
                "execution_reason_code": None,
            }

        def store(self):
            return FakeStore()

    class FakeEvent:
        def __init__(self, is_set_value: bool):
            self._v = is_set_value

        def is_set(self):
            return self._v

    class FakeThread:
        def __init__(self, alive: bool):
            self._alive = alive

        def is_alive(self):
            return self._alive

    fake_memory = AgentMemory(tmp_path / "runtime.db", AdapterRegistry(specs=()))
    routines_alive = SimpleNamespace(_thread=FakeThread(True), _closed=FakeEvent(False))
    data = Maintenance(fake_memory, FakeScheduler(), routines_alive).daemon_status()
    raw = json.dumps(data)
    assert "SECRET_" not in raw
    assert "secret-device-job" not in raw
    assert "secret-1" not in raw
    assert data["running"] is True
    assert isinstance(data["pid"], int) and data["pid"] > 0
    assert data["identity"] == "verified"
    assert data["stats"] == {"active_jobs": 1, "total_jobs": 3, "runs_today": 2}
    assert [r["result"] for r in data["last_runs"]] == ["succeeded", "failed", "unknown"]
    assert data["last_runs"][0]["name"] == "schedule-1"

    routines_stopped = SimpleNamespace(_thread=FakeThread(False), _closed=FakeEvent(True))
    stopped = Maintenance(fake_memory, FakeScheduler(), routines_stopped).daemon_status()
    assert stopped["running"] is False
    assert stopped["pid"] is None
    assert stopped["identity"] is None

    # Ensure build_maintenance_router wires all three routes cleanly.
    router = build_maintenance_router(Maintenance(fake_memory, FakeScheduler(), routines_alive))
    paths = {route.path for route in router.routes}
    assert paths == {MEMORY_PATH, DAEMON_PATH, WARTUNG_PATH}
    conn.close()
