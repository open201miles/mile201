"""Task identities, shared across paired devices. Never use a display label at claim time."""
import sqlite3

import pytest
from test_agent_profiles import AGENTS, _setup
from test_agent_runs import TASKS, _agent, _app, _finished, _start, _task, _task_now, model_server, workspace  # noqa: F401
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_task_worker import _round, worker_host  # noqa: F401
from test_upgrade import STAMP, _schema_nine

from mile201.db import DatabaseSchemaError, Mile201DB


def test_a_name_shared_by_two_devices_never_picks_the_local_profile(workspace):  # noqa: F811
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner, peer = device_headers(client), device_headers(client)
            client.headers.update(owner)
            first = _agent(client, owner, name="one", title="Elif")
            other = _agent(client, peer, name="two", title="ELIF")
            job = _task(client, owner, "Unclear", "  Elif  ")
            for headers, agent in ((owner, first), (peer, other)):
                listed, = client.get(AGENTS, headers=headers).json()["agents"]
                assert listed["next_task"] is None
                assert _start(client, headers, agent).status_code == 409
            assert _task_now(client, job)["assignee_kind"] == "ambiguous"
            assert client.delete(f"{BLUEPRINTS}/{other}?expected_version=1", headers=peer).status_code == 200
            assert _start(client, owner, first).status_code == 409
            # A routine round trip cannot turn a previously ambiguous alias into a grant.
            assert client.patch(f"{TASKS}/{job}", json={"assignee": "Elif"}).json()["task"]["assignee_kind"] == "ambiguous"
            assert not calls
            chosen = client.patch(f"{TASKS}/{job}", json={
                "assignee": f"system-blueprint-{first}", "assignee_kind": "agent", "expected_version": 2,
            })
            assert chosen.status_code == 200 and chosen.json()["task"]["assignee_kind"] == "agent"
            assert _finished(client, owner, first, _start(client, owner, first))["execution"]["task_id"] == job
            assert len(calls) == 1


def test_resolving_a_legacy_label_once_keeps_the_job_through_rename(workspace):  # noqa: F811
    with model_server() as (config, calls, _):
        with local_client(_app(workspace, config)) as client:
            owner = device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner, name="first", title="Nora")
            job = _task(client, owner, "Do this", "NORA")
            assert _task_now(client, job)["assignee"] == f"system-blueprint-{agent}"
            changed = _payload(name="first", title="Elif", persona_role="task_worker")
            assert client.post(BLUEPRINTS, json={**changed, "expected_version": 1}).status_code == 200
            assert _setup(client, owner, agent, expected=2).status_code == 200
            other = _agent(client, owner, name="other", title="Elif")
            third = _agent(client, owner, name="third", title="Nora")
            assert _start(client, owner, other).status_code == _start(client, owner, third).status_code == 409
            started = _start(client, owner, agent, version=2)
            result = _finished(client, owner, agent, started)["execution"]
            assert result["task_id"] == job and result["state"] == "completed" and len(calls) == 1


def test_worker_ignores_free_text_even_if_it_spells_an_id_or_a_future_name(worker_host):  # noqa: F811
    from test_task_worker import _agent as worker

    app, calls, _ = worker_host
    with local_client(app()) as client:
        owner = device_headers(client)
        client.headers.update(owner)
        endpoints = client.get("/api/gui/capabilities").json()["endpoints"]
        assert [(row["method"], row["assignee_kinds"]) for row in endpoints if "assignee_kinds" in row] == [
            ("POST", ["text", "agent"]), ("PATCH", ["text", "agent"]),
        ]
        future = _task(client, owner, "No retroactive grant", "review-documentation")
        agent = worker(client, auto_work=True)
        for label in ("Review documentation", "review-documentation", f"system-blueprint-{agent}"):
            key = _task(client, owner, "For a person", label, assignee_kind="text")
            assert _task_now(client, key)["assignee_kind"] == "text"
        _round(client)
        assert not calls
        assert _task_now(client, future)["assignee_kind"] == "text"
        assert client.get(AGENTS).json()["agents"][0]["next_task"] is None
        for address, kind in (("review-documentation", "agent"), ("system-blueprint-999", "agent"), ("x", "bad")):
            assert client.post(TASKS, json={"title": "Invalid", "assignee_kind": kind, "assignee": address}).status_code == 422
        assert client.patch(f"{TASKS}/{future}", json={"assignee_kind": "agent"}).status_code == 422


def test_upgrade_assigns_only_unique_verified_aliases_once(tmp_path):
    path = tmp_path / "example.db"
    _schema_nine(path)
    with sqlite3.connect(path) as con:
        con.execute("ALTER TABLE device_agent_appointments ADD COLUMN blueprint_version INTEGER CHECK(blueprint_version > 0)")
        con.execute("INSERT INTO schema_migrations VALUES (10,'appointment_role_versions','before')")
        con.execute("PRAGMA user_version=10")
        for label in ("Alt", "old-role", "Unknown", "system-blueprint-7"):
            con.execute("INSERT INTO tasks(title, assignee, created_at, updated_at) VALUES (?, ?, ?, ?)",
                        (label, label, STAMP, STAMP))
    db = Mile201DB(path)
    db.init()
    rows = db.list_tasks(status="open")
    assert len(rows) == 4
    for row in rows:
        if row["title"] == "Unknown":
            assert row["assignee_kind"] == "text" and row["version"] == 1
        else:
            assert row["assignee_kind"] == "agent" and row["assignee"] == "system-blueprint-7"
            if row["title"] != row["assignee"]:
                assert row["version"] == 2
    db.init()
    assert db.list_tasks(status="open") == rows


def test_assignment_upgrade_refuses_an_unrecorded_column(tmp_path):
    path = tmp_path / "inconsistent.db"
    _schema_nine(path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE tasks ADD COLUMN assignee_kind TEXT DEFAULT 'agent'")
    with pytest.raises(DatabaseSchemaError):
        Mile201DB(path).init()


def test_agent_slot_distinguishes_host_selection_pending_reply_and_actual_run(workspace):  # noqa: F811
    import time
    from dataclasses import replace

    from test_agent_runs import _model_busy

    with model_server() as (config, calls, release):
        with local_client(_app(workspace, config)) as client:
            owner, peer = device_headers(client), device_headers(client)
            client.headers.update(owner)
            agent = _agent(client, owner)
            _task(client, owner, "HANG", "review-documentation")
            assert client.get(AGENTS).json()["run_slot"] == "free"
            generation = _start(client, owner, agent).json()["execution"]["generation"]
            _model_busy(calls, 1)
            runner = client.app.state.blueprints.runner
            runner.chat.use(replace(config, model="next-model"))
            current = client.get(AGENTS).json()
            row, = current["agents"]
            assert current["run_slot"] == "running"
            assert row["active_execution"] == {"backend": config.backend, "model": config.model}
            assert row["next_execution"] == {"backend": config.backend, "model": "next-model"}
            assert row["model_source"] == "host"
            outlook = client.get(AGENTS, headers=peer).json()
            assert outlook["run_slot"] == "running" and outlook["agents"] == []
            assert config.model not in str(outlook) and generation not in str(outlook)
            stop = f"{BLUEPRINTS}/{agent}/runs/{generation}/stop"
            assert client.post(stop).status_code == 200
            current = client.get(AGENTS).json()
            row, = current["agents"]
            assert current["run_slot"] == "free" and row["active_execution"] is None
            assert row["pending_replies"] == 1
            assert row["last_run"]["state"] == "interrupted" and not row["running"]
            release.set()
            for _ in range(120):
                row, = client.get(AGENTS).json()["agents"]
                if not row["pending_replies"]:
                    break
                time.sleep(0.025)
            assert row["last_run"]["state"] == "interrupted" and row["pending_replies"] == 0
            runner.chat.use(None)
            row, = client.get(AGENTS).json()["agents"]
            assert row["active_execution"] is row["next_execution"] is None


def test_failed_assignment_migration_rolls_back_both_field_and_rename(tmp_path):
    path = tmp_path / "atomic.db"
    _schema_nine(path)
    with sqlite3.connect(path) as con:
        con.execute("INSERT INTO tasks(title, assignee, created_at, updated_at) VALUES ('One', 'Alt', ?, ?)",
                    (STAMP, STAMP))
        con.execute("""CREATE TRIGGER break_assignment BEFORE INSERT ON schema_migrations
                       WHEN NEW.version=11 BEGIN SELECT RAISE(ABORT, 'leave unchanged'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="leave unchanged"):
        Mile201DB(path).init()
    with sqlite3.connect(path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 9
        assert con.execute("SELECT assignee, version FROM tasks WHERE title='One'").fetchone() == ("Alt", 1)
        assert "assignee_kind" not in {row[1] for row in con.execute("PRAGMA table_info(tasks)")}
        con.execute("DROP TRIGGER break_assignment")
    db = Mile201DB(path)
    db.init()
    assert db.list_tasks(status="open")[0]["assignee"] == "system-blueprint-7"


def test_invalid_legacy_digest_cannot_silently_grant_an_alias(tmp_path):
    path = tmp_path / "broken.db"
    _schema_nine(path)
    with sqlite3.connect(path) as con:
        con.execute("UPDATE device_blueprint_revisions SET snapshot_sha256='broken'")
        con.execute("INSERT INTO tasks(title, assignee, created_at, updated_at) VALUES ('One', 'Alt', ?, ?)",
                    (STAMP, STAMP))
    db = Mile201DB(path)
    db.init()
    assert db.list_tasks(status="open")[0]["assignee_kind"] != "agent"

@pytest.mark.parametrize("kind,title,echo", [
    ("ambiguous", "Elif", "  ELIF  "),
    ("text", "Elif", "  ELIF  "),
    ("text", "Elif", "  SYSTEM-BLUEPRINT-1  "),
    ("text", "Straße", " STRASSE "),
])
def test_legacy_spelling_change_is_not_an_assignment(workspace, kind, title, echo):  # noqa: F811
    with model_server() as (config, calls, _):
        app = _app(workspace, config)
        with local_client(app) as client:
            owner, peer = device_headers(client), device_headers(client)
            client.headers.update(owner)
            first = _agent(client, owner, name="one", title=title)
            key = f"system-blueprint-{first}"
            other = _agent(client, peer, name="two", title=title.upper())
            label = key if "BLUEPRINT" in echo else title
            extra = {} if kind == "ambiguous" else {"assignee_kind": kind}
            job = _task(client, owner, "Keep owner", label, **extra)
            assert _task_now(client, job)["assignee_kind"] == kind
            assert client.delete(f"{BLUEPRINTS}/{other}?expected_version=1", headers=peer).status_code == 200
            url = f"{TASKS}/{job}"
            updated = client.patch(url, json={"assignee": echo, "expected_version": 1})
            assert updated.status_code == 200
            assert updated.json()["task"]["assignee_kind"] == kind
            assert client.get(AGENTS).json()["agents"][0]["next_task"] is None
            assert _start(client, owner, first).status_code == 409
            explicit = {"assignee": key, "assignee_kind": "agent"}
            assert client.patch(url, json={**explicit, "expected_version": 1}).status_code == 409
            assert _task_now(client, job)["assignee_kind"] == kind
            assert client.patch(url, json={**explicit, "expected_version": 2}).status_code == 200
            label_only = client.patch(url, json={"assignee": key.upper()}).json()["task"]
            assert (label_only["assignee_kind"], label_only["assignee"]) == ("agent", key)
            reset = client.patch(url, json={"assignee": key, "assignee_kind": "text"}).json()["task"]
            assert reset["assignee_kind"] == "text"
            assert _start(client, owner, first).status_code == 409
            assert not calls
