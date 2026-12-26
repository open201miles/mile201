"""An installed role does not grant tools. A native operator can offer one bounded read."""
from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_agent_profiles import CONFIG, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_installed_skill_roles import COMMIT, PROMPT, _prepare, _write
from test_role_composition import choices, payload

from mile201.app import create_app

READ_ID = "3ab20d78-a516-4ea6-9965-331247a54b37"


@pytest.fixture()
def case(tmp_path, monkeypatch):
    tx = _prepare(tmp_path)
    _write(tmp_path, tx)
    events = []

    def begin_assignment(**kw):
        assert kw["role_id"] == "expert_role" and kw["mode"] == "safe"
        assert kw["model_id"] == "no-model" and kw["backend_id"] == "local"
        events.append("started")
        event = {k: v for k, v in kw.items() if k not in ("mode", "event_recorder")}
        event["assignment_id"] = READ_ID
        event["session_id"] = "run"
        event["started_at"] = "2026-01-02T03:04:05+00:00"
        kw["event_recorder"](dict(event, event="assignment.started", status="started"))
        return SimpleNamespace(**event)

    def finish_assignment(**kw):
        assert kw["assignment"].assignment_id == READ_ID
        kw["event_recorder"](dict(vars(kw["assignment"]), event="assignment.ended", status=kw["status"],
                                   result=kw["result"], ended_at="2026-01-02T03:04:06+00:00"))
        events.append(kw["status"])

    monkeypatch.setitem(sys.modules, "agents_heart", SimpleNamespace(
        begin_assignment=begin_assignment, finish_assignment=finish_assignment,
    ))
    with local_client(create_app(workspace=tmp_path, gui_chat_config=CONFIG)) as c:
        owner, peer = device_headers(c), device_headers(c)
        both = choices(c, owner)
        key = c.post(BLUEPRINTS, headers=owner, json=payload(both)).json()["id"]
        assert _setup(c, owner, key).status_code == 200
        actions = c.app.state.skill_actions
        with c.app.state.blueprints.transaction() as conn:
            profile = c.app.state.blueprints.active_profile(conn, key)
        calls = []
        args = dict(device=profile["device_id"], blueprint_id=key, profile_version=1, blueprint_version=1,
                    source_ref=both[0]["id"], revision=COMMIT, mode="Read", provider="local",
                    label="Read the fixture status", reader=lambda p: calls.append(p) or "idle")

        def approve(**kw):
            return actions.approve(**{**args, **kw})

        yield SimpleNamespace(c=c, owner=owner, peer=peer, key=key, ws=tmp_path, tx=tx, actions=actions,
                              calls=calls, events=events, approve=approve, args=args, both=both,
                              url=f"/api/agents/system-blueprint-{key}/skill-actions")


def send(case, approval, headers=None, **kw):
    return case.c.post(case.url, headers=headers if headers is not None else case.owner, json={
        "approval_id": approval, "confirm": True, **kw,
    })


def test_device_cannot_create_or_extend_a_tool_right(case):
    a = case
    assert a.c.get(a.url, headers=a.owner).json() == {"pending": [], "recent": []}
    assert send(a, "a" * 32).status_code == 404
    assert send(a, "b" * 32, {}).status_code == 401
    for extra in ({"mode": "Write"}, {"provider": "unknown"}, {"revision": "c" * 40},
                  {"device": "another"}, {"profile_version": 2}, {"blueprint_version": 2},
                  {"source_ref": a.both[1]["id"]}):
        with pytest.raises(HTTPException):
            a.approve(**extra)
    approval = a.approve()
    assert a.c.get(a.url, headers=a.peer).status_code == 404
    assert send(a, approval, a.peer).status_code == 404
    assert a.c.post(a.url, headers=a.owner, json={"approval_id": approval}).status_code == 422
    for extra in ({"confirm": 1}, {"confirm": False}, {"mode": "Read"}, {"tool": "probe"}, {"args": []}):
        assert send(a, approval, **extra).status_code == 422
    pending, = a.c.get(a.url, headers=a.owner).json()["pending"]
    assert pending["approval_id"] == approval and pending["source_ref"] == a.both[0]["id"]
    assert "reader" not in pending and PROMPT not in str(pending)
    assert a.calls == a.events == []
    result = send(a, approval)
    assert result.status_code == 200 and result.json()["outcome"] == "idle"
    assert result.json()["assignment_id"] == READ_ID and result.json()["revision"] == COMMIT
    assert send(a, approval).status_code == 404
    assert a.calls == [PROMPT] and a.events == ["started", "completed"]
    state = a.c.get(a.url, headers=a.owner).json()
    assert state["pending"] == [] and state["recent"] == [result.json()]


@pytest.mark.parametrize("kind", ["profile", "removed", "changed", "provider", "mode", "revoked", "expired", "missing"])
def test_stale_or_unverifiable_action_never_reaches_a_reader(case, kind, monkeypatch):
    a = case
    approval = a.approve()
    role = a.tx["components"][0]["detail"]["role_binding"]["roles"][0]
    if kind == "profile":
        assert _setup(a.c, a.owner, a.key).status_code == 200
    elif kind == "removed":
        del a.tx["components"][0]
        _write(a.ws, a.tx)
    elif kind == "changed":
        (a.ws / "skills/sample/SKILL.en.md").write_text("Edited after confirmation.", encoding="utf-8")
    elif kind in ("provider", "mode"):
        role[kind + "s"] = ["other"]
        _write(a.ws, a.tx)
    elif kind == "revoked":
        a.actions.revoke(approval)
    elif kind == "expired":
        monkeypatch.setattr("mile201.skill_actions._now", lambda: float("inf"))
    elif kind == "missing":
        monkeypatch.setitem(sys.modules, "agents_heart", None)
    assert send(a, approval).status_code in (404, 409, 503)
    assert a.calls == a.events == []
    assert send(a, approval).status_code == 404


def test_overlapping_confirmation_runs_only_once(case):
    a = case
    entered, finish = threading.Event(), threading.Event()

    def reader(prompt):
        entered.set()
        assert finish.wait(5)
        return a.args["reader"](prompt)

    approval = a.approve(reader=reader)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(send, a, approval)
        try:
            assert entered.wait(5)
            assert send(a, approval).status_code == 404
        finally:
            finish.set()
        assert first.result().json()["outcome"] == "idle"
    assert a.calls == [PROMPT] and a.events == ["started", "completed"]


@pytest.mark.parametrize("bad", [True, False])
def test_failure_is_recorded_without_reader_details_and_spends_grant(case, bad):
    a = case

    def fail(_):
        if bad:
            raise OSError("private reader failure")
        return "private output"

    approval = a.approve(reader=fail)
    result = send(a, approval)
    assert result.status_code == 503 and "private" not in result.text
    state = a.c.get(a.url, headers=a.owner).json()
    assert "private" not in str(state) and state["recent"][0]["outcome"] == "error"
    assert send(a, approval).status_code == 404
    assert a.events == ["started", "error"]


def test_role_removed_during_assignment_cannot_trigger_a_reader(case, monkeypatch):
    a = case
    begin = sys.modules["agents_heart"].begin_assignment

    def change_source(**kw):
        assignment = begin(**kw)
        del a.tx["components"][0]
        _write(a.ws, a.tx)
        return assignment

    monkeypatch.setattr("agents_heart.begin_assignment", change_source)
    result = send(a, a.approve())
    assert result.status_code == 409 and a.calls == []
    assert a.events == ["started", "interrupted"]


def test_receipt_failure_never_reoffers_a_completed_read(case, monkeypatch):
    a = case

    def fail(**kw):
        raise RuntimeError("internal detail")

    monkeypatch.setattr("agents_heart.finish_assignment", fail)
    key = a.approve()
    result = send(a, key)
    assert result.status_code == 503 and "internal detail" not in result.text
    pending = a.c.get(a.url, headers=a.owner).json()
    assert pending["recent"][0]["status"] == "unconfirmed"
    assert pending["recent"][0]["outcome"] == "idle"
    assert send(a, key).status_code == 404 and a.calls == [PROMPT]


@pytest.mark.parametrize("kind", ["rename", "logout", "delete", "unchanged"])
def test_profile_after_the_final_source_lookup(case, kind, monkeypatch):
    from mile201 import skill_actions

    a = case
    offer = a.approve()
    version = a.c.get("/api/system/core-agents", headers=a.owner).json()["configuration_version"]
    original = skill_actions.source_reason
    entered, resume = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        result = original(*args, **kwargs)
        if a.events == ["started"]:
            entered.set()
            assert resume.wait(15)
        return result

    monkeypatch.setattr(skill_actions, "source_reason", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(send, a, offer)
        try:
            assert entered.wait(15)
            if kind == "rename":
                url = a.url.replace("skill-actions", "display-name")
                change = {"display_name": "Elif", "configuration_version": version}
                assert a.c.post(url, headers=a.owner, json=change).status_code == 200
            elif kind == "delete":
                assert a.c.delete(f"{BLUEPRINTS}/{a.key}?expected_version=1", headers=a.owner).status_code == 200
            elif kind == "logout":
                assert a.c.post("/api/device-auth/logout", headers=a.owner).status_code == 204
        finally:
            resume.set()
        result = future.result(timeout=15)
    if kind == "unchanged":
        assert result.status_code == 200 and a.calls == [PROMPT] and a.events == ["started", "completed"]
    else:
        assert result.status_code in {404, 409}
        assert not a.calls and a.events == ["started", "interrupted"]
    assert send(a, offer).status_code in {401, 404}


@pytest.mark.parametrize("phase", ["begin", "finish"])
@pytest.mark.parametrize("fault", ["absent", "slot", "unknown", "duplicate", "status", "id", "task", "result"])
def test_adapter_must_report_the_expected_read_lifecycle(case, phase, fault, monkeypatch):
    a = case
    module = sys.modules["agents_heart"]
    original = getattr(module, phase + "_assignment")

    def adapter(*, event_recorder, **kwargs):
        def forward(row):
            if fault == "absent":
                return
            if fault == "duplicate":
                event_recorder(dict(row))
            update = {
                "slot": {"slot_id": "other"}, "unknown": {"event": "other"}, "status": {"status": "error"},
                "id": {"assignment_id": "other"}, "task": {"task_id": "other"}, "result": {"result": "other"},
            }
            event_recorder({**row, **update.get(fault, {})})

        return original(event_recorder=forward, **kwargs)

    monkeypatch.setattr(module, phase + "_assignment", adapter)
    approval = a.approve()
    result = send(a, approval)
    assert result.status_code == 503
    assert a.calls == ([] if phase == "begin" else [PROMPT])
    assert a.events == ["started", "interrupted" if phase == "begin" else "completed"]
    assert send(a, approval).status_code == 404
    data = a.c.get(a.url, headers=a.owner).json()
    assert data["pending"] == [] and data["recent"][0]["status"] == "unconfirmed"
    assert "other" not in str(data)
