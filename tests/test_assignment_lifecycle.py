"""An appointment follows the source resolution and can never grant another device control."""

import threading

import pytest
from test_agent_profiles import _setup
from test_agent_retries import RUNS
from test_agent_runs import _finished, _model_busy, _start, _task, model_server
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_installed_skill_roles import _draft, _prepare, _write
from test_role_chat import _chat, _turn
from test_role_composition import PREVIEW, choices, payload
from test_roles import LIBRARY

from mile201 import role_dispatch
from mile201.app import create_app
from mile201.db import Mile201DB


@pytest.fixture
def local(tmp_path, monkeypatch):
    pytest.importorskip("miles201_chat")
    monkeypatch.delenv("MILE201_ROLE_DISPATCH", raising=False)
    tx = _prepare(tmp_path)
    _write(tmp_path, tx)
    with model_server() as (config, calls, release):
        with local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
            own, peer = device_headers(c), device_headers(c)
            both = choices(c, own)
            agent = c.post(BLUEPRINTS, headers=own, json=payload(both)).json()["id"]
            assert _setup(c, own, agent).status_code == 200
            yield c, own, peer, both, agent, tx, calls, release


def test_private_assignment_follows_source_on_chat_and_persistent_run(tmp_path, local):
    c, own, peer, both, agent, _, calls, _ = local
    chat = _chat(f"module-role-{agent}-v1")
    answer = _turn(c, own, chat, "$sample Check something private").json()
    decision = answer["role_assignment"]
    assert decision["source_ref"] == both[0]["id"] and decision["source_revision"] == both[0]["source_revision"]
    assert decision["selector"] == "host" and decision["reason"] == "explicit"
    assert decision["model"] == "test-model" and decision["backend"] == "ollama"
    assert "private" not in repr(decision) and "tools" not in calls[-1]
    _task(c, own, "@" + both[1]["id"] + " Check", f"system-blueprint-{agent}")
    run = _finished(c, own, agent, _start(c, own, agent))
    assert run["execution"]["state"] == "completed" and len(calls) == 2
    trace = run["role_assignment"]
    assert trace["source_ref"] == both[1]["id"] and trace["id"] != decision["id"]
    assert trace["source_revision"] == both[1]["source_revision"] and "tools" not in calls[-1]
    assert c.get(RUNS, headers=own).json()["runs"][0]["role_assignment"] == trace
    assert "role_assignment" not in c.get(RUNS, headers=peer).json()["runs"][0]
    # A new reader on the same store can reconstruct this without an active model.
    reader = Mile201DB(workspace=tmp_path)
    with reader._connect() as conn:
        raw = conn.execute("SELECT assignment_json FROM device_agent_runs").fetchone()["assignment_json"]
    assert role_dispatch.assignment_view(raw) == trace


def test_single_and_direct_role_produce_receipts_without_a_library_agent(local):
    c, own, _, both, _, _, calls, _ = local
    original = c.get(LIBRARY, headers=own).json()["templates"][0]
    agent = c.post(BLUEPRINTS, headers=own, json={**_draft(original), "name": "single-sample"}).json()["id"]
    chat = _chat(f"module-role-{agent}-v1")
    fixed = _turn(c, own, chat, "Read").json()["role_assignment"]
    assert fixed["reason"] == "fixed_role" and fixed["source_ref"] == both[0]["id"]
    choice = c.post(PREVIEW, headers=own, json={"role_bindings": both, "text": "$sample Read"}).json()
    dynamic = _chat(choice["parts"][0]["chat_slot_id"])
    direct = _turn(c, own, dynamic, "Read").json()["role_assignment"]
    assert direct["reason"] == "explicit" and direct["source_ref"] == fixed["source_ref"]
    assert direct["id"] != fixed["id"] and len(calls) == 2


def test_bad_dispatch_never_falls_back_to_another_model(local, monkeypatch):
    c, own, _, _, agent, _, calls, _ = local
    monkeypatch.setenv("MILE201_ROLE_DISPATCH", "not-configured")
    chat = _chat(f"module-role-{agent}-v1")
    error = _turn(c, own, chat, "$sample Read")
    assert error.status_code == 503 and error.json()["detail"] == "agent_role_dispatch_unavailable"
    _task(c, own, "$sample Read", f"system-blueprint-{agent}")
    blocked = _finished(c, own, agent, _start(c, own, agent))
    assert blocked["execution"]["error_code"] == "agent_role_dispatch_unavailable"
    assert "role_assignment" not in blocked and not calls


@pytest.mark.parametrize("kind", ["chat", "job"])
def test_removed_skill_during_dispatch_blocks_inference(tmp_path, local, monkeypatch, kind):
    c, own, _, _, agent, tx, calls, _ = local
    original = role_dispatch.appoint
    tickets = []

    def remove(*args, **kwargs):
        ticket = original(*args, **kwargs)
        tickets.append(ticket)
        tx["components"] = tx["components"][1:]
        _write(tmp_path, tx)
        return ticket

    monkeypatch.setattr(role_dispatch, "appoint", remove)
    if kind == "chat":
        error = _turn(c, own, _chat(f"module-role-{agent}-v1"), "$sample read")
        assert error.status_code == 409 and error.json()["detail"].startswith("agent_role_source_")
    else:
        _task(c, own, "$sample read", f"system-blueprint-{agent}")
        run = _finished(c, own, agent, _start(c, own, agent))
        assert run["execution"]["error_code"].startswith("agent_role_source_")
    assert len(tickets) == 1 and tickets[0].ended and not calls


def test_late_answer_closes_once_as_interrupted(local, monkeypatch):
    c, own, _, _, agent, _, calls, release = local
    done = threading.Event()
    endings = []
    close = role_dispatch.Assignment.close

    def observed(self, status):
        close(self, status)
        endings.append(status)
        done.set()

    monkeypatch.setattr(role_dispatch.Assignment, "close", observed)
    _task(c, own, "$sample HANG", f"system-blueprint-{agent}")
    execution = _start(c, own, agent).json()["execution"]
    _model_busy(calls, 1)
    url = f"{BLUEPRINTS}/{agent}/runs/{execution['generation']}"
    assert c.post(url + "/stop", headers=own).json()["execution"]["state"] == "interrupted"
    release.set()
    assert done.wait(timeout=10) and endings == ["interrupted"]
    assert c.get(url, headers=own).json()["execution"]["state"] == "interrupted"
