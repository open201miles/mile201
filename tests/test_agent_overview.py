"""Every paired device sees the agents and runs of the host. Results and control stay with the device that owns the agent."""

import json

from test_agent_profiles import AGENTS, _setup
from test_agent_retries import RUNS, _attempt, _later, _runs, host  # noqa: F401
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_task_worker import _agent, _read, _round, _run, _task, _wait_for, worker_host  # noqa: F401

from mile201.agent_runs import RETRY_DELAYS

AGENT_FIELDS = {"agent_id", "agent_name", "status", "reason_code", "auto_work", "own"}
RUN_FIELDS = {"run", "agent_id", "agent_name", "own", "task_id", "task_title", "task_status", "state", "reason_code",
              "started_at", "ended_at", "attempt", "next_attempt_at"}


def _shared_fields(body):
    def public(row):
        return {k: v for k, v in row.items() if k not in {"own", "start_cause"}}
    return {**body, **{key: [public(row) for row in body[key]] for key in ("agents", "runs")}}


def test_a_second_device_sees_the_same_runs_but_cannot_control_them(worker_host):  # noqa: F811
    app, calls, release = worker_host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        task = _task(client, "Wait")
        _round(client)
        _wait_for(lambda: calls)

        seen = {}
        for name, headers in (("owner", owner), ("peer", peer)):
            response = client.get(RUNS, headers=headers)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            seen[name] = response.json()
            row, = seen[name]["runs"]
            assert (row["task_id"], row["state"], row["ended_at"], row["own"]) == (task, "running", None, name == "owner")
            listed, = seen[name]["agents"]
            assert listed == {"agent_id": f"system-blueprint-{agent}", "agent_name": "Review documentation", "status": "running",
                              "reason_code": None, "auto_work": True, "own": name == "owner"}
        assert seen["owner"]["schema"] == "mile201.agent-runs.v1"
        assert seen["owner"]["runs"][0]["start_cause"] == {"kind": "automatic"}
        assert "start_cause" not in seen["peer"]["runs"][0]
        assert _shared_fields(seen["owner"]) == _shared_fields(seen["peer"])

        # The peer knows both IDs now. Neither its own nor the owner's configuration version lets it change anything.
        run = row["run"]
        version = client.get(AGENTS).json()["configuration_version"]
        for foreign in (version, client.get(AGENTS, headers=peer).json()["configuration_version"]):
            start = {"expected_version": 1, "configuration_version": foreign, "start_request_id": "a" * 32}
            grants = {"configuration_version": foreign, "memory_mode": "private"}
            refused = [
                client.post(f"{BLUEPRINTS}/{agent}/start", headers=peer, json=start),
                client.post(f"{BLUEPRINTS}/{agent}/runs/{run}/stop", headers=peer),
                client.get(f"{BLUEPRINTS}/{agent}/runs/{run}", headers=peer),
                _setup(client, peer, agent, version=foreign, auto_work=False),
                client.post(f"/api/agents/system-blueprint-{agent}/memory-mode", headers=peer, json=grants),
                client.delete(f"{BLUEPRINTS}/{agent}?expected_version=1", headers=peer),
            ]
            assert [response.status_code for response in refused] == [404] * len(refused)
        assert client.get(RUNS, headers=owner).json() == seen["owner"]

        assert client.post(f"{BLUEPRINTS}/{agent}/runs/{run}/stop").status_code == 200  # The owner still can.
        stopped, = client.get(RUNS, headers=peer).json()["runs"]
        assert (stopped["state"], stopped["reason_code"], stopped["next_attempt_at"]) == ("interrupted", "agent_run_stopped", None)
        assert stopped["ended_at"]
        release.set()


def test_an_unpaired_or_revoked_device_sees_nothing(host):  # noqa: F811
    app, *_ = host
    with local_client(app()) as client:
        owner, gone = device_headers(client), device_headers(client)
        client.headers.update(owner)
        _agent(client, auto_work=True)
        _attempt(client, _task(client, "Work"), count=1)
        assert client.get(RUNS, headers=gone).status_code == 200
        with client.app.state.db._connect() as conn:
            conn.execute("UPDATE device_credentials SET revoked_at='2026-01-01T00:00:00+00:00' WHERE id<>"
                         "(SELECT device_id FROM device_blueprints)")
        del client.headers["Authorization"]
        for headers in ({}, {"Authorization": "Bearer wrong"}, gone):
            for path in (RUNS, "/api/tasks"):
                response = client.get(path, headers=headers)
                assert response.status_code == 401 and "Work" not in response.text and "runs" not in response.json()


def test_the_overview_has_no_result_and_no_private_field(host):  # noqa: F811
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        for title, outcome in (("First", "ok"), ("Second", "tool_limit"), ("Third", "backend_error")):
            outcomes.append(outcome)
            _attempt(client, _task(client, title, description="Private instruction."), count=1)
        # A newer draft of the role is not what runs, so its title is not published.
        with client.app.state.db._connect() as conn:
            snapshot = json.loads(conn.execute("SELECT snapshot_json FROM device_blueprint_revisions").fetchone()[0])
            client.app.state.blueprints.record(conn, agent, 2, {**snapshot, "title": "Secret draft"})
            conn.execute("UPDATE device_blueprints SET version=2 WHERE id=?", (agent,))
            results = [row["result"] for row in conn.execute("SELECT result FROM device_agent_runs")]
        assert len(results) == 3 and all(results)

        for headers in (owner, peer):
            response = client.get(RUNS, headers=headers)
            body = response.json()
            assert set(body) == {"schema", "agents", "runs", "has_more"}
            assert all(set(row) == AGENT_FIELDS for row in body["agents"])
            expected = RUN_FIELDS | {"start_cause"} if headers is owner else RUN_FIELDS
            assert all(set(row) == expected for row in body["runs"])
            if headers is owner:
                assert all(row["start_cause"] == {"kind": "automatic"} for row in body["runs"])
            for private in (*results, "Result for", "Private instruction", "Summarize the assigned task.", "Secret draft"):
                assert private not in response.text
            assert [(row["state"], row["reason_code"]) for row in body["runs"]] == [
                ("blocked", "agent_run_model_failed"), ("blocked", "agent_run_model_requested_tools"), ("completed", None)]
            assert body["runs"][0]["next_attempt_at"] and body["agents"][0]["status"] == "ready"


def test_pages_have_no_gap_and_no_repeat_while_new_runs_start(host):  # noqa: F811
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        _agent(client, auto_work=True)
        tasks = [_task(client, f"Task {number}") for number in range(5)]
        for task in tasks:
            _attempt(client, task, count=1)
        expected = [row["run"] for row in _runs(client)]
        assert len(expected) == 5

        read, query = [], {"limit": 2}
        while True:
            page = client.get(RUNS, params=query).json()
            read += [row["run"] for row in page["runs"]]
            assert page["has_more"] is (len(read) < 5)
            if not page["has_more"]:
                break
            _attempt(client, _task(client, "New"), count=1)  # A run starts between two pages.
            query["before"] = read[-1]
        assert read == expected
        assert len(_runs(client)) == 7
        assert client.get(RUNS, params={"limit": 7}).json()["has_more"] is False
        assert [row["run"] for row in _runs(client, limit=2, offset=2)] == [row["run"] for row in _runs(client)][2:4]
        assert [row["run"] for row in _runs(client, limit=2, offset=1, before=expected[0])] == expected[2:4]

        for bad in ({"limit": 0}, {"limit": 51}, {"limit": "x"}, {"offset": -1}, {"before": "x"}):
            assert client.get(RUNS, params=bad).status_code == 422
        assert client.get(RUNS, params={"before": "0" * 32}).status_code == 404


def test_the_task_filter_keeps_paging_and_visibility(host):  # noqa: F811
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        _agent(client, auto_work=True)
        task, other = _task(client, "Work"), _task(client, "Other", assignee="")
        outcomes += ["backend_error", "ok"] * 2
        for count in (1, 2, 3):
            _attempt(client, task, count=count)
            _attempt(client, _task(client, f"Between {count}"), count=1)
            _later(client, RETRY_DELAYS[count - 1])
        for headers in (owner, peer):
            def read(headers=headers, **query):
                response = client.get(RUNS, params=query, headers=headers)
                assert response.status_code == 200
                return response.json()

            everything = read()
            wanted = [row for row in everything["runs"] if row["task_id"] == task]
            assert len(everything["runs"]) == 6 and [row["attempt"] for row in wanted] == [3, 2, 1]
            assert read(task_id=task) == {**everything, "runs": wanted}
            page = read(task_id=task, limit=2)
            rest = read(task_id=task, limit=2, before=page["runs"][-1]["run"])
            assert page["runs"] + rest["runs"] == wanted and (page["has_more"], rest["has_more"]) == (True, False)
            for without in (other, 999_999):
                assert read(task_id=without) == {**everything, "runs": []}
        for bad in ("0", "-1", "x", "", "1.5", str(2**63)):
            assert client.get(RUNS, params={"task_id": bad}).status_code == 422, bad


def test_tasks_say_whether_an_agent_worked_on_them(host):  # noqa: F811
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        _agent(client, auto_work=True)
        worked = _task(client, "Work")
        # Any device can write metadata. Only a receipt counts.
        fake = _task(client, "Fake", assignee="", metadata={"agent_run": {"run": "f" * 32, "state": "completed"}, "has_agent_run": True})
        _attempt(client, worked, count=1)
        assert client.patch(f"/api/tasks/{worked}", json={"metadata": {}, "expected_version": _read(client, worked)["version"]}
                            ).json()["task"]["has_agent_run"] is True
        for headers in (owner, peer):
            listed = {task["id"]: task["has_agent_run"] for task in client.get("/api/tasks", headers=headers).json()["tasks"]}
            assert listed == {worked: True, fake: False}
            assert client.get(f"/api/tasks/{worked}", headers=headers).json()["task"]["has_agent_run"] is True


def test_only_the_owner_gets_a_link_and_only_to_a_real_receipt(host):  # noqa: F811
    app, *_ = host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work")
        _attempt(client, task, count=1)
        real = {"run": _runs(client)[0]["run"], "state": "completed", "result_private": True,
                "worker_id": f"system-blueprint-{agent}"}
        for note, headers, linked in (
            (real, owner, True), (real, peer, False), ({**real, "run": "f" * 32}, owner, False),
            ({**real, "worker_id": "system-blueprint-999"}, owner, False),
        ):
            saved = client.patch(f"/api/tasks/{task}", json={
                "metadata": {"agent_run": {**note, "result_available": True}}, "expected_version": _read(client, task)["version"]})
            assert saved.status_code == 200
            shown = client.get(f"/api/tasks/{task}", headers=headers).json()["task"]["metadata"]["agent_run"]
            assert shown.get("result_available", False) is linked


def test_deleted_and_damaged_agents_do_not_hide_anything(host):  # noqa: F811
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        owner, peer = device_headers(client), device_headers(client)
        client.headers.update(owner)
        agent = _agent(client, auto_work=True)
        task = _task(client, "Work")
        _attempt(client, task, count=1)
        assert any(row["path"] == RUNS for row in client.get("/api/gui/capabilities").json()["endpoints"])
        with client.app.state.db._connect() as conn:
            conn.execute("UPDATE device_blueprint_revisions SET snapshot_sha256='0'")
        for headers in (owner, peer):
            listed, = client.get(RUNS, headers=headers).json()["agents"]
            assert (listed["status"], listed["reason_code"]) == ("configured", "blueprint_snapshot_unverified")
        with client.app.state.db._connect() as conn:
            conn.execute("UPDATE device_blueprints SET deleted=1 WHERE id=?", (agent,))
            conn.execute("DELETE FROM tasks WHERE id=?", (task,))
        for headers in (owner, peer):
            body = client.get(RUNS, headers=headers).json()
            row, = body["runs"]
            assert body["agents"] == [] and row["agent_name"] == "Review documentation"
            assert (row["task_id"], row["task_title"], row["task_status"]) == (task, None, None)


def test_a_planned_attempt_is_shown_only_on_the_latest_run(host):  # noqa: F811
    app, _, outcomes, _ = host
    with local_client(app()) as client:
        client.headers.update(device_headers(client))
        _agent(client, auto_work=True)
        task = _task(client, "Work")
        outcomes += ["backend_error", "backend_error"]
        _attempt(client, task, count=1)
        _later(client, RETRY_DELAYS[0])
        _attempt(client, task, count=2)
        latest, first = _runs(client, limit=2)
        assert latest["next_attempt_at"] and first["next_attempt_at"] is None and (latest["attempt"], first["attempt"]) == (2, 1)
