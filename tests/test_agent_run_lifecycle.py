import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import mile201.agent_runs as agent_runs
from mile201 import routines
from mile201.agent_runs import AgentRuns
from mile201.blueprints import BlueprintStore
from mile201.db import Mile201DB
from mile201.gui_chat import ActiveChat
from mile201.model_turns import ModelTurns


@pytest.fixture
def claimed_run(tmp_path):
    db = Mile201DB(tmp_path / "mile201.db")
    db.init()
    store = BlueprintStore(db)
    runs = AgentRuns(db, store, SimpleNamespace(turns=ModelTurns()), None)
    task = db.create_task(title="Work")
    with db._connect() as conn:
        conn.execute("INSERT INTO device_credentials VALUES ('peer', 'Peer', 'digest', '', NULL)")
        conn.execute("INSERT INTO device_blueprints (device_id, name, version) VALUES ('peer', 'agent', 1)")
        store.record(conn, 1, 1, {"title": "Agent", "persona_prompt": "Role"})
        conn.execute("""INSERT INTO device_agent_profiles
                        (blueprint_id, profile_version, blueprint_version, backend, model, configured_at,
                         memory_mode, allow_task_context) VALUES (1, 1, 1, 'ollama', 'model', '', 'private', 0)""")
        conn.execute("UPDATE tasks SET assignee_kind='agent', assignee='system-blueprint-1' WHERE id=?", (task["id"],))
        run = runs._claim_run(conn, 1, "request-id", task)
    runs.open()
    try:
        yield runs, run["generation"], task["id"]
    finally:
        runs.close()


def test_stop_during_prompt_preparation_skips_the_model(claimed_run, monkeypatch):
    runs, generation, _ = claimed_run
    snapshot = {"title": "Agent", "persona_prompt": "Role"}
    monkeypatch.setattr(runs.store, "revision", lambda *_: {"snapshot": snapshot})
    calls = []

    def prompt(_, *, device, mode):
        assert (device, mode) == ("peer", "private")
        runs.stop("peer", 1, generation)
        return ""

    async def model(*_):
        calls.append(True)
        return SimpleNamespace(ok=True, answer="Result")

    runs.memory = SimpleNamespace(prompt=prompt)
    monkeypatch.setattr(agent_runs, "ask_model", model)
    active = ActiveChat(None, None, SimpleNamespace(ChatRuntime=SimpleNamespace(MAX_CONTEXT_CHARS=4000)))
    runs.chat.active = active
    runs._execute(generation, active, 1, agent_runs._Claim(2))
    assert calls == []
    assert runs.read("peer", 1, generation)["execution"]["state"] == "interrupted"


@pytest.mark.parametrize("metadata", [[], {"agent_run": ["unexpected"], "keep": True}])
def test_unexpected_task_metadata_does_not_strand_the_run(claimed_run, metadata):
    runs, generation, task_id = claimed_run
    with runs.db._connect() as conn:
        conn.execute("UPDATE tasks SET metadata_json=? WHERE id=?", (json.dumps(metadata), task_id))
    runs._finish(generation, "completed", None, "Result")
    assert runs.read("peer", 1, generation)["execution"]["state"] == "completed"
    task = runs.db.get_task(task_id)
    assert task["metadata"]["agent_run"]["run"] == generation
    assert task["metadata"].get("keep") is (True if isinstance(metadata, dict) else None)


@pytest.mark.parametrize("release_during_close", [True, False])
def test_close_drains_a_settlement_waiting_for_sqlite(claimed_run, monkeypatch, release_during_close):
    runs, generation, task_id = claimed_run
    busy = threading.Event()
    settle = runs._settle

    def attempt(*args):
        try:
            settle(*args)
        except sqlite3.OperationalError:
            busy.set()
            raise

    monkeypatch.setattr(runs, "_settle", attempt)
    if not release_during_close:
        monkeypatch.setattr(agent_runs, "SETTLEMENT_GRACE_SECONDS", 0.3)
    with sqlite3.connect(runs.db.path) as blocker:
        blocker.execute("BEGIN IMMEDIATE")
        worker = threading.Thread(target=runs._finish, args=(generation, "completed", None, "Result"), daemon=True)
        worker.start()
        assert busy.wait(6)
        closer = threading.Thread(target=runs.close, daemon=True)
        closer.start()
        try:
            closer.join(0.1)
            assert closer.is_alive() and runs.holds_workspace
            if release_during_close:
                blocker.rollback()
            closer.join(3)
            assert not closer.is_alive() and not runs.holds_workspace
        finally:
            blocker.rollback()
            closer.join(3)
            worker.join(3)
    assert not worker.is_alive()
    assert runs.read("peer", 1, generation)["result"] == ("Result" if release_during_close else None)
    assert runs.db.get_task(task_id)["status"] == ("review" if release_during_close else "in_progress")


def test_stop_works_while_an_answer_cannot_be_stored(claimed_run, monkeypatch):
    runs, generation, _ = claimed_run
    monkeypatch.setattr(agent_runs, "SETTLEMENT_GRACE_SECONDS", 0.1)
    failed = threading.Event()

    def settle(*_):
        failed.set()
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(runs, "_settle", settle)
    worker = threading.Thread(target=runs._finish, args=(generation, "completed", None, "Result"), daemon=True)
    worker.start()
    assert failed.wait(5)
    stopper = threading.Thread(target=runs.stop, args=("peer", 1, generation), daemon=True)
    stopper.start()
    stopper.join(5)
    assert not stopper.is_alive()
    assert runs.read("peer", 1, generation)["execution"]["state"] == "interrupted"
    runs.close()
    worker.join(5)
    assert not worker.is_alive()


def test_close_waits_for_a_newer_answer_when_an_older_run_ends(claimed_run, monkeypatch):
    runs, _, _ = claimed_run
    waiting, writable, stored = threading.Event(), threading.Event(), []

    def settle(generation, *_):
        if generation == "new" and not writable.is_set():
            waiting.set()
            raise sqlite3.OperationalError("database is locked")
        stored.append(generation)

    monkeypatch.setattr(runs, "_settle", settle)
    newer = threading.Thread(target=runs._finish, args=("new", "completed", None, "Result"), daemon=True)
    newer.start()
    assert waiting.wait(5)
    runs._finish("old", "completed", None, "Late")
    closer = threading.Thread(target=runs.close, daemon=True)
    closer.start()
    closer.join(0.3)
    assert closer.is_alive()
    writable.set()
    closer.join(5)
    newer.join(5)
    assert stored == ["old", "new"]


def test_readmes_explain_shared_assignment_and_manual_restart():
    root = Path(__file__).resolve().parents[1]
    for name, phrases in {
        "README.md": ("Tasks are shared across paired devices", "assign one to an enabled agent",
                      "interrupted tasks stay open for manual restart"),
        "README_de.md": ("Von jedem gekoppelten Gerät aus", "gemeinsame Aufgaben", "eingeschalteten Agenten",
                         "unterbrochene, weiterhin offene Aufgaben von Hand neu starten"),
    }.items():
        lines = (root / name).read_text(encoding="utf-8").splitlines()
        assert any(all(phrase in line for phrase in phrases) for line in lines), name


@pytest.mark.parametrize("eol", ["\n", "\r\n", "\r", "\u2028"])
@pytest.mark.parametrize("count", [0, 1, 3, 40, 42])
def test_legacy_task_context_removes_only_the_serialized_section(eol, count):
    # Frozen format produced by schema 7/8. Keep independent of the current renderer.
    rows = [f"- Aufgabe {n} (Priorität normal, wartet auf Prüfung, seit 01.04.2025)" for n in range(min(count, 40))]
    if count > 40:
        rows.append(f"- … und {count - 40} weitere")
    block = eol * 2 + f"Offene Aufgaben ({count}):" + eol + eol.join(rows or ["- keine"])
    prefix = f"Arbeite gründlich.{eol}- Erste Anweisung."
    suffix = f"{eol}- Ergänzung des Nutzers.{eol}{eol}Zweite Anweisung."
    assert routines._without_legacy_task_list(prefix + block + suffix) == prefix + suffix
    assert routines._without_legacy_task_list(prefix + block) == prefix
    assert routines._without_legacy_task_list(prefix + suffix) == prefix + suffix


def test_legacy_task_context_mixed_line_endings_and_ambiguous_boundaries():
    row = "- Beispiel (Priorität kritisch, in Arbeit, seit 02.03.2026)"
    block = "\nOffene Aufgaben (1):\r\n" + row
    assert routines._without_legacy_task_list("Vorher" + block + "\rDanach") == "Vorher\rDanach"
    for broken in ("\n" + row, "\n" + row + block, block.replace("Offene", "Andere"),
                   block + block, block + "\n" + row, block.replace("(1)", "(2)"),
                   block.replace("(1)", "(0)"), block + "\n- … und 2 weitere",
                   block.replace("(1)", "(41)"), block.replace("seit", "ab")):
        with pytest.raises(agent_runs.AmbiguousLegacyTaskList):
            routines._without_legacy_task_list("Vorher" + broken + "\nDanach")
