"""An installed offer stays inert until chosen. All appointments are synthetic, with a manual clock."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from test_app import device_headers, local_client
from test_roles import INSTALL_SCHEMA, MANIFEST, REPORT_SCHEMA, _git
from test_scheduler import LIBRARY, STATUS, TRIGGERS, _draft

from mile201 import routines
from mile201.app import create_app

pytest.importorskip(LIBRARY)

ORIGIN = "https://github.com/open201miles/mile201"
ITEM = TRIGGERS + "/backup-check"


def _bind(root, revision):
    binding = {
        "catalog_id": "mile201", "provider_verified": True, "placement_id": "mile201",
        "provider_manifest": MANIFEST, "commit": revision, "repository": ORIGIN,
        "verification": {"provider_id": "mile201", "head": revision, "repository": ORIGIN},
    }
    tx = {
        "schema": REPORT_SCHEMA, "apply": True, "verify": {"all_ok": True},
        "components": [{"ref": "module:mile201", "kind": "module", "status": "resolved", "detail": {"binding": binding}}],
    }
    path = root / "ocean.install.json"
    path.write_text(json.dumps({"schema": INSTALL_SCHEMA, "workspace": str(root), "plan": {"transaction": tx}}),
                    encoding="utf-8")
    return path


def _commit(repo):
    _git(repo, "add", MANIFEST)
    _git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "module")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    repo = tmp_path_factory.mktemp("care") / "mile201"
    repo.mkdir()
    _git(repo, "init", "--quiet")
    _git(repo, "remote", "add", "origin", ORIGIN + ".git")
    (repo / MANIFEST).write_bytes((Path(__file__).parents[1] / MANIFEST).read_bytes())
    return repo, _commit(repo)


@pytest.fixture
def installed(tmp_path, monkeypatch, template):
    import shutil

    monkeypatch.setattr(routines.Routines, "open", lambda _: None)
    root = tmp_path.resolve()
    repo = root / "modules" / "mile201"
    source, revision = template
    shutil.copytree(source, repo)
    receipt = _bind(root, revision)
    snapshots = root / "snapshots"
    snapshots.mkdir()
    monkeypatch.setenv("MILE201_BACKUP_DIR", str(snapshots))
    monkeypatch.delenv("MILE201_BACKUP_DATABASES", raising=False)
    return root, repo, revision, receipt


def _request(revision, **fields):
    body = _draft(id="backup-check", agent_id="module:mile201", executor="maintenance", payload={
        "module_id": "mile201", "action": "backup-receipts", "source_version": "0.1.0",
        "source_revision": revision, "confirm": True,
    })
    return {**body, **fields}


def _tick(client, minutes=16):
    client.app.state.routines.tick(datetime.now(timezone.utc) + timedelta(minutes=minutes))


def _schedule(client, revision):
    result = client.post(TRIGGERS, json=_request(revision))
    assert result.status_code == 201, result.text
    value = result.json()
    assert value["ack"] == {"configuration_saved": True, "readback_verified": True, "worker_started": False}
    return value["trigger"]


def test_catalog_is_inert_and_uses_the_installed_host_binding(installed):
    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        assert client.get(STATUS).status_code == 401
        client.headers.update(device_headers(client))
        status = client.get(STATUS).json()
        assert "maintenance" in status["supported_executors"]
        [offer] = status["maintenance"]
        assert (offer["class"], offer["id"], offer["module_id"]) == ("job", "backup-receipts", "mile201")
        assert offer["source_revision"] == revision and offer["source_version"] == "0.1.0"
        assert offer["requires_model"] is False and offer["interval_ref"] == "routine:daily"
        assert str(root) not in json.dumps(offer) and "entrypoint" not in offer
        _tick(client)
        assert not client.get(TRIGGERS).json()["triggers"]
        assert not client.get("/api/tasks").json()["tasks"]


def test_no_source_or_backup_configuration_never_grants_a_job(installed, monkeypatch):
    root, _, revision, receipt = installed
    monkeypatch.delenv("MILE201_BACKUP_DIR")
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        [offer] = client.get(STATUS).json()["maintenance"]
        assert offer["reason_code"] == "backup_provider_not_configured"
        assert client.post(TRIGGERS, json=_request(revision)).status_code == 409
        receipt.rename(root / "detached.json")
        assert not client.get(STATUS).json().get("maintenance")
        assert client.post(TRIGGERS, json=_request(revision)).status_code == 409
        assert not client.get(TRIGGERS).json()["triggers"]


def test_only_the_declared_action_can_be_confirmed_and_saved(installed):
    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        body = _request(revision)
        assert client.post(TRIGGERS, json=body).status_code == 401
        client.headers.update(device_headers(client))
        for change in ({"action": "other"}, {"argv": ["unused"]}, {"entrypoint": "unused"},
                       {"source_version": "wrong"}, {"module_id": "other"}, {"confirm": 1},
                       {"confirm": False}, {"source_revision": "a" * 40}):
            reply = client.post(TRIGGERS, json={**body, "payload": {**body["payload"], **change}})
            assert reply.status_code in (409, 422), change
        for change in ({"agent_id": "system-blueprint-1"}, {"executor": "command"}, {"authorities": ["anything"]},
                       {"schedule": {"kind": "interval", "seconds": 1}},
                       {"schedule": {"kind": "cron", "expression": "* * * * *"}}):
            assert client.post(TRIGGERS, json={**body, **change}).status_code == 422
        assert not client.get(TRIGGERS).json()["triggers"]


def test_missing_receipt_is_visible_and_manual_pause_survives_restart(installed):
    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        saved = _schedule(client, revision)
        assert saved == client.get(ITEM).json()["trigger"]
        _tick(client)
        last = client.get(STATUS).json()["appointments"][saved["id"]]["last"]
        assert last["task_id"] is None and last["reason_code"] == "backup_receipt_missing"
        assert not client.get("/api/tasks").json()["tasks"]
        paused = client.put(ITEM, json={"expected_version": 1, "changes": {"enabled": False}})
        assert paused.status_code == 200 and not paused.json()["trigger"]["enabled"]
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(owner)
        _tick(client, 44)
        assert not client.get(ITEM).json()["trigger"]["enabled"]
        assert client.get(STATUS).json()["appointments"][saved["id"]]["last"] == last
        assert client.put(ITEM, json={"expected_version": 1, "changes": {"enabled": True}}).status_code == 409
        assert client.put(ITEM, json={"expected_version": 2, "changes": {"enabled": True}}).status_code == 200


@pytest.mark.parametrize("change", ["removed", "new-pin", "manifest", "origin", "old-head", "unverified"])
def test_origin_change_pauses_and_keeps_settings(installed, change):
    root, repo, revision, receipt = installed
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        before = _schedule(client, revision)
        if change == "removed":
            repo.rename(repo.with_name("inactive"))
        elif change == "new-pin":
            _bind(root, "b" * 40)
        elif change == "origin":
            _git(repo, "remote", "set-url", "origin", "https://example.invalid/fixture")
        elif change == "unverified":
            raw = json.loads(receipt.read_text(encoding="utf-8"))
            raw["plan"]["transaction"]["verify"]["all_ok"] = False
            receipt.write_text(json.dumps(raw), encoding="utf-8")
        else:
            (repo / MANIFEST).write_text("{}\n", encoding="utf-8")
            if change == "old-head":
                _commit(repo)
                (repo / MANIFEST).write_text(_git(repo, "show", f"{revision}:{MANIFEST}") + "\n", encoding="utf-8")
        _tick(client)
        current = client.get(ITEM).json()["trigger"]
        assert current == {**before, "enabled": False, "version": before["version"] + 1}
        status = client.get(STATUS).json()
        assert status["state"] == "available" and not status.get("maintenance")
        assert status["appointments"][before["id"]]["last"] is None
        assert client.put(ITEM, json={"changes": {"enabled": True}, "expected_version": 2}).status_code == 409
        _tick(client, 44)
        assert client.get(ITEM).json()["trigger"] == current
        # The independent scheduler contract is still usable.
        assert client.post(TRIGGERS, json=_draft()).status_code == 201


def _receipt(root, hours=0):
    stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).replace(microsecond=0)
    folder = root / "snapshots"
    snapshot = folder / f"mile201.{stamp:%Y%m%dT%H%M%SZ}.db"
    snapshot.write_bytes(b"synthetic")
    proof = {
        "name": "mile201", "db": str(root / "state" / "mile201.db"), "integrity": "ok",
        "utc": stamp.isoformat(), "snapshot": snapshot.name, "bytes": snapshot.stat().st_size,
    }
    (folder / "mile201.heartbeat.json").write_text(json.dumps(proof), encoding="utf-8")
    return snapshot


def test_a_successful_check_and_a_stale_receipt_are_distinguishable(installed):
    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        job = _schedule(client, revision)
        snapshot = _receipt(root)
        _tick(client)
        first = client.get(STATUS).json()["appointments"][job["id"]]["last"]
        assert first["due_at"] and first["reason_code"] is None and first["task_id"] is None
        assert first["checked"] is True
        _receipt(root, 49)
        _tick(client, 31)
        stale = client.get(STATUS).json()["appointments"][job["id"]]["last"]
        assert stale["checked"] is False
        assert stale["due_at"] > first["due_at"] and stale["reason_code"] == "backup_receipt_stale"
        assert not client.get("/api/tasks").json()["tasks"]
        assert snapshot.read_bytes() == b"synthetic"
        assert client.get(ITEM).json()["trigger"] == job
        assert str(root) not in json.dumps(stale)


def test_absent_or_invalid_configuration_pauses_and_requires_a_new_decision(installed, monkeypatch):
    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        job = _schedule(client, revision)
        monkeypatch.setenv("MILE201_BACKUP_DIR", "../not-a-backup")
        _tick(client)
        [offer] = client.get(STATUS).json()["maintenance"]
        assert offer["reason_code"] == "backup_configuration_invalid"
        paused = {**job, "enabled": False, "version": 2}
        assert client.get(ITEM).json()["trigger"] == paused
        monkeypatch.setenv("MILE201_BACKUP_DIR", str(root / "snapshots"))
        _tick(client, 31)
        assert client.get(ITEM).json()["trigger"] == paused
        assert client.get(STATUS).json()["appointments"][job["id"]]["last"] is None


def test_withdrawal_between_scheduler_claim_and_dispatch_never_reads_receipts(installed, monkeypatch):
    from mile201 import scheduled_maintenance

    root, _, revision, receipt = installed
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        job = _schedule(client, revision)
        cls = client.app.state.routines.scheduler.module.SchedulerStore
        original = cls.start_run_context
        calls = []

        def withdraw(*args, **kwargs):
            context = original(*args, **kwargs)
            receipt.rename(root / "inactive.json")
            calls.append("withdrawn")
            return context

        def observe(*_):
            calls.append("read")
            return None, None

        monkeypatch.setattr(cls, "start_run_context", withdraw)
        monkeypatch.setattr(scheduled_maintenance, "snapshot_status", observe)
        _tick(client)
        assert calls == ["withdrawn"]
        assert client.get(ITEM).json()["trigger"] == {**job, "enabled": False, "version": 2}
        last = client.get(STATUS).json()["appointments"][job["id"]]["last"]
        assert last["reason_code"] == "maintenance_source_unavailable" and not last["task_id"]


def test_rebinding_after_restart_needs_current_proof_and_preserves_the_schedule(installed):
    root, repo, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        saved = _schedule(client, revision)
        data = json.loads((repo / MANIFEST).read_text(encoding="utf-8"))
        data["version"] = "0.1.1"
        (repo / MANIFEST).write_text(json.dumps(data), encoding="utf-8")
        new_revision = _commit(repo)
        _bind(root, new_revision)
        _tick(client)
        assert not client.get(STATUS).json()["maintenance"]
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(owner)
        [offer] = client.get(STATUS).json()["maintenance"]
        assert (offer["source_version"], offer["source_revision"]) == ("0.1.1", new_revision)
        assert client.get(ITEM).json()["trigger"] == {**saved, "enabled": False, "version": 2}
        enable = {"expected_version": 2, "changes": {"enabled": True}}
        assert client.put(ITEM, json=enable).status_code == 409
        order = {**saved["payload"], "source_revision": new_revision, "source_version": "0.1.1"}
        enable["changes"]["payload"] = {**order, "confirm": False}
        assert client.put(ITEM, json=enable).status_code == 422
        enable["changes"]["payload"] = order
        result = client.put(ITEM, json=enable)
        assert result.status_code == 200 and result.json()["trigger"]["schedule"] == saved["schedule"]
        assert client.get(ITEM).json()["trigger"]["payload"] == order


def test_edit_cannot_repurpose_an_existing_agent_or_maintenance_trigger(installed):
    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        saved = _schedule(client, revision)
        swap = {"executor": "noop", "payload": {}, "agent_id": "assistant", "enabled": False}
        assert client.put(ITEM, json={"changes": swap, "expected_version": 1}).status_code == 422
        assert client.get(ITEM).json()["trigger"] == saved
        prior = client.post(TRIGGERS, json=_draft()).json()["trigger"]
        swap = {key: saved[key] for key in ("executor", "agent_id", "payload")}
        result = client.put(TRIGGERS + "/" + prior["id"], json={"changes": swap, "expected_version": 1})
        assert result.status_code == 422


def test_only_the_schedulers_own_materialized_appointment_belongs_to_the_confirmation(installed, monkeypatch):
    from mile201 import scheduled_maintenance

    root, _, revision, _ = installed
    with local_client(create_app(workspace=root)) as client:
        client.headers.update(device_headers(client))
        job = _schedule(client, revision)
        store = client.app.state.routines.scheduler.store()
        [actual] = store.list_jobs()
        store.add_job("separate-job", job["schedule"], "maintenance", json.loads(actual["payload_json"]))
        checked = []

        def observe(database):
            checked.append(database)
            return {"backup_count": 1}, None

        monkeypatch.setattr(scheduled_maintenance, "snapshot_status", observe)
        _tick(client)
        assert len(checked) == 1
        assert set(store.latest_runs_by_job()) == {actual["id"]}
        assert client.get(STATUS).json()["appointments"][job["id"]]["last"]["checked"] is True
