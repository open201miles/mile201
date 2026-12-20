import sqlite3

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app
from mile201.scheduler import MODULE_IDS, PACKAGE

TRIGGERS = "/api/agent-triggers"
STATUS = "/api/scheduler/status"
TRIGGER_ID = "fixture-agent-reminder"
LIBRARY = PACKAGE.replace("-", "_")


def _draft(**changes):
    return {
        "id": TRIGGER_ID,
        "agent_id": "assistant",
        "schedule": {"kind": "interval", "seconds": 900},
        "executor": "noop",
        "payload": {},
        "authorities": [],
        "enabled": True,
        "expected_version": 0,
        **changes,
    }


def test_missing_scheduler_library_is_unavailable_without_creating_state(tmp_path):
    app = create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))
    with local_client(app) as client:
        assert client.get("/health").status_code == 200
        assert client.get(STATUS).status_code == 401
        auth = device_headers(client)
        assert client.get(STATUS, headers=auth).json()["reason_code"] == "scheduler_module_unavailable"
        assert client.get(TRIGGERS, headers=auth).status_code == 503
        assert client.post(TRIGGERS, headers=auth, json=_draft()).status_code == 503
        assert not (tmp_path / "state" / "mile201.scheduler.db").exists()


def test_native_trigger_crud_cas_and_restart_use_public_scheduler_store(tmp_path):
    scheduler = pytest.importorskip(LIBRARY)
    path = tmp_path / "state" / "mile201.scheduler.db"
    app = create_app(db_path=tmp_path / "state" / "mile201.db")
    with local_client(app) as client:
        auth = device_headers(client)
        assert path.exists()
        assert client.get(TRIGGERS, headers=auth).json()["triggers"] == []
        assert client.post(TRIGGERS, json=_draft()).status_code == 401
        state = client.get(STATUS, headers=auth).json()
        assert state["provider"] == PACKAGE and state["version"] == scheduler.__version__
        assert state["state"] == "available" and state["execution_enabled"] is False
        assert state["worker_started"] is False

        created = client.post(TRIGGERS, headers=auth, json=_draft())
        assert created.status_code == 201
        data = created.json()
        assert data["schema"] == "bach.agent-triggers.v1" and data["source"] == "external_scheduler"
        assert data["ack"] == {"configuration_saved": True, "readback_verified": True, "worker_started": False}
        assert data["trigger"]["version"] == 1
        item = TRIGGERS + "/" + TRIGGER_ID
        assert client.get(item, headers=auth).json()["trigger"] == data["trigger"]
        assert client.get(TRIGGERS, headers=auth, params={"agent_id": "other"}).json()["triggers"] == []
        assert client.get(TRIGGERS, headers=auth, params={"agent_id": "assistant"}).json()["triggers"] == [data["trigger"]]
        assert client.post(TRIGGERS, headers=auth, json=_draft()).status_code == 409
        updated = client.put(
            item, headers=auth, json={"expected_version": 1, "changes": {"schedule": {"kind": "interval", "seconds": 60}}},
        )
        assert updated.json()["trigger"]["version"] == 2
        assert client.put(item, headers=auth, json={"expected_version": 1, "changes": {"enabled": False}}).status_code == 409
        assert client.post(item + "/deliver", headers=auth, json={}).status_code in (404, 405)

    with local_client(create_app(db_path=tmp_path / "state" / "mile201.db")) as restarted:
        current = restarted.get(item, headers=auth).json()["trigger"]
        assert current["version"] == 2 and current["schedule"] == {"kind": "interval", "seconds": 60}
        native_store = scheduler.SchedulerStore(path)
        assert {job["executor"] for job in native_store.list_jobs()} == {"noop"}
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        removed = restarted.request("DELETE", item, headers=auth, json={"expected_version": 2})
        assert removed.json()["trigger"]["deleted"] is True
        assert removed.json()["trigger"]["enabled"] is False
        assert restarted.get(item, headers=auth).json()["trigger"]["version"] == 3
        assert restarted.get(TRIGGERS, headers=auth).json()["triggers"] == []
        assert restarted.post("/api/device-auth/logout", headers=auth).status_code == 204
        assert restarted.get(TRIGGERS, headers=auth).status_code == 401


def test_protected_scheduler_refuses_executors_credentials_invalid_schedules_and_store_failure(tmp_path):
    pytest.importorskip(LIBRARY)
    app = create_app(db_path=tmp_path / "state" / "mile201.db")
    with local_client(app) as client:
        auth = device_headers(client)
        credential = auth["Authorization"].split()[-1]
        unsafe = (
            _draft(executor="subprocess"),
            _draft(executor="coma"),
            _draft(payload={"command": "ignored"}),
            _draft(authorities=[{"source": "other"}]),
            _draft(schedule={"kind": "event", "event_type": "task.accepted"}),
            _draft(schedule={"kind": "interval", "seconds": True}),
            _draft(schedule={"kind": "interval", "seconds": 5, "extra": 1}),
            _draft(schedule={"kind": "cron", "expression": "text", "timezone": "UTC"}),
            _draft(schedule={"kind": "daily", "time": "09:00", "timezone": "Invalid/Zone"}),
            _draft(schedule={"kind": "daily", "time": "09:00", "timezone": "Europe"}),
            _draft(schedule={"kind": "once", "at": "2027-01-01T10:00:00"}),
            _draft(agent_id=credential),
        )
        for body in unsafe:
            rejected = client.post(TRIGGERS, headers=auth, json=body)
            assert rejected.status_code in (400, 422)
            assert credential not in rejected.text
        assert client.get(TRIGGERS, headers=auth).json()["triggers"] == []
        with sqlite3.connect(tmp_path / "state" / "mile201.scheduler.db") as conn:
            conn.execute("DROP TABLE agent_trigger_definitions")
        assert client.get(STATUS, headers=auth).json()["reason_code"] == "scheduler_store_unavailable"
        assert client.get(TRIGGERS, headers=auth).status_code == 503
        assert client.post(TRIGGERS, headers=auth, json=_draft()).status_code == 503
        assert client.get("/health").status_code == 200


@pytest.mark.parametrize(("profile", "module_id"), list(zip((None, "marker"), MODULE_IDS)))
def test_both_catalogs_offer_the_scheduler_and_report_its_page(tmp_path, profile, module_id):
    pytest.importorskip(LIBRARY)
    registry = AdapterRegistry(profile=profile)
    assert module_id in registry.module_ids
    with local_client(create_app(workspace=tmp_path, adapters=registry)) as client:
        auth = device_headers(client)
        assert client.post(TRIGGERS, headers=auth, json=_draft()).status_code == 201
        caps = client.get("/api/gui/capabilities", headers=auth).json()
        page = next(item for item in caps["pages"] if item["id"] == "routines")
        assert page == {"id": "routines", "path": "/routinen", "status": "configured", "missing": []}


def test_unusable_scheduler_store_is_reported_and_left_unchanged_while_the_host_runs(tmp_path):
    pytest.importorskip(LIBRARY)
    path = tmp_path / "state" / "mile201.scheduler.db"
    path.parent.mkdir()
    path.write_bytes(b"not a database" * 100)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        assert client.get("/api/tasks", headers=auth).status_code == 200
        assert client.get(TRIGGERS, headers=auth).status_code == 503
        caps = client.get("/api/gui/capabilities", headers=auth).json()
        page = next(item for item in caps["pages"] if item["id"] == "routines")
        assert page["status"] == "unavailable" and page["missing"] == ["scheduler_store_unavailable"]
        path.unlink()
        assert client.get(STATUS, headers=auth).json()["reason_code"] == "scheduler_store_missing"
        assert client.post(TRIGGERS, headers=auth, json=_draft()).status_code == 503
        assert not path.exists()
