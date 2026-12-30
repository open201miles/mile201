"""Two real SQLite connections contend for one reservation, including after restarts."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from test_app import device_headers, local_client

from mile201 import task_leases
from mile201.app import create_app
from mile201.db import SCHEMA_VERSION, DatabaseSchemaError, Mile201DB

TASKS = "/api/tasks"
TICKET = "T-20310405-100000121"
CLAIM = {"expected_fence": 0, "expected_version": 1, "ttl_seconds": 60}


@pytest.fixture
def host(tmp_path, monkeypatch):
    stamp = [1_900_000_000]
    monkeypatch.setattr(task_leases, "now", lambda: stamp[0])
    client = local_client(create_app(workspace=tmp_path))
    return client, device_headers(client), device_headers(client), stamp


def proof(row):
    return {"fence": row["fence"], "lease_id": row["lease_id"]}


def reserve(client, owner):
    task = client.post(TASKS, json={"title": "Sort books"}, headers=owner).json()["task"]
    url = f"{TASKS}/{task['id']}"
    assert task["lease"] == {"resource": str(task["id"]), "state": "free", "fence": 0}
    result = client.post(url + "/lease", json=CLAIM, headers=owner)
    assert result.status_code == 200
    return url, result.json()


def test_only_loopback_device_exposes_the_three_actions(host, tmp_path):
    client, owner, _, _ = host
    caps = "/api/gui/capabilities"
    url = f"{TASKS}/{TICKET}/lease"
    assert client.post(url, json={}).status_code == 401
    original = client.get(caps, headers=owner).json()
    routes = [e for e in original["endpoints"] if "/lease" in e["path"]]
    assert [r["path"] for r in routes] == [TASKS + "/{id}/lease" + s for s in ("", "/renew", "/release")]
    assert all(r["auth"] == "device-bearer" and r["method"] == "POST" and r["available"]
               and r["protocol"] == "mile201.task-lease.v1" for r in routes)
    # Pass Host separately. Older Starlette test transports split IPv6 URL authorities on ':'.
    for address, peer in [("[::1]", "::1"), ("[::1]", "127.0.0.1"), ("127.0.0.1", "::1"), ("localhost", "127.0.0.1")]:
        other = TestClient(client.app, base_url="http://127.0.0.1", headers={"Host": address}, client=(peer, 50000))
        assert not any("/lease" in e["path"] for e in other.get(caps, headers=owner).json()["endpoints"])
        assert other.get(TASKS + "?ticket_lease_after=", headers=owner).status_code == 403
        assert other.post(url, json={}, headers=owner).status_code == 403
    old = local_client(create_app(workspace=tmp_path, device_auth=False, auth_token="test-only"))
    old.headers.update({"Authorization": "Bearer test-only"})
    assert old.post(url, json={}).status_code == 405
    assert not any(route.path.endswith('/lease') for route in old.app.routes if hasattr(route, 'path'))
    assert "ticket_leases" not in old.get(TASKS).json()


def test_tasks_and_tickets_use_separate_keys_and_have_no_implicit_fallback(host):
    client, owner, peer, stamp = host
    url, hold = reserve(client, owner)
    assert hold["issued_at"] == hold["server_now"] == stamp[0]
    assert hold["expires_at"] == stamp[0] + 60 and hold["mine"] is True
    ticket_url = f"{TASKS}/{TICKET}/lease"
    ticket = client.post(ticket_url, json={}, headers=peer).json()
    assert ticket["resource"] == TICKET and ticket["fence"] == 1
    assert ticket["owner"] != hold["owner"]
    for headers in owner, peer:
        res = client.get(TASKS + "?ticket_lease_after=", headers=headers)
        assert "lease_id" not in res.text and "Fixture device" not in res.text
        rows = res.json()
        assert rows["total"] == len(rows["tasks"]) == 1
        assert rows["tasks"][0]["lease"]["mine"] == (headers == owner)
        assert rows["ticket_leases"]["items"][0]["mine"] == (headers == peer)
        assert client.post(url + "/lease", json=CLAIM, headers=headers).status_code == 409
        assert client.post(ticket_url, json={}, headers=headers).status_code == 409
    stamp[0] += 18
    renewed = client.post(url + "/lease/renew", json=proof(hold), headers=owner).json()
    assert proof(renewed) == proof(hold) and renewed["issued_at"] == hold["issued_at"]
    assert renewed["expires_at"] == stamp[0] + 60
    assert client.post(ticket_url + "/release", json=proof(ticket), headers=peer).status_code == 200
    assert client.get(TASKS + "?ticket_lease_after=", headers=owner).json()["ticket_leases"]["items"] == []


@pytest.mark.parametrize("operation", ["renew", "release"])
def test_owner_fence_expiry_and_stale_calls(host, operation, tmp_path):
    client, owner, peer, stamp = host
    url, hold = reserve(client, owner)
    action = f"{url}/lease/{operation}"
    for headers, body in [(peer, proof(hold)), (owner, dict(proof(hold), fence=2)),
                          (owner, dict(proof(hold), lease_id="f" * 32))]:
        assert client.post(action, json=body, headers=headers).status_code == 409
    stamp[0] = hold["expires_at"]
    assert client.post(action, json=proof(hold), headers=owner).status_code == 409
    assert client.get(url, headers=peer).json()["task"]["lease"]["state"] == "expired"
    assert client.post(url + "/lease", json=CLAIM, headers=peer).status_code == 409
    restarted = local_client(create_app(workspace=tmp_path))
    current = restarted.post(url + "/lease", json=dict(CLAIM, expected_fence=1), headers=peer).json()
    assert current["fence"] == 2 and current["lease_id"] != hold["lease_id"]
    assert client.post(action, json=proof(hold), headers=owner).status_code == 409
    assert client.post(action, json=dict(proof(hold), fence=2), headers=peer).status_code == 409
    assert client.post(action, json=proof(current), headers=peer).status_code == 200


@pytest.mark.parametrize("method", ["PATCH", "PUT"])
def test_protected_edit_rechecks_inside_transaction(host, method):
    client, owner, peer, stamp = host
    url, hold = reserve(client, owner)
    edit = {"title": "Sort four books", "expected_version": 1}
    own = dict(edit, lease=proof(hold))
    for headers, body in [(owner, edit), (peer, edit), (peer, own), (owner, dict(own, lease=dict(proof(hold), fence=4)))]:
        assert client.request(method, url, headers=headers, json=body).status_code == 409
    assert client.get(url, headers=peer).json()["task"]["version"] == 1
    assert client.request(method, url, headers=owner, json=own).json()["task"]["version"] == 2
    stamp[0] += 60
    assert client.request(method, url, headers=owner, json=dict(own, expected_version=2)).status_code == 409
    assert client.request(method, url, headers=peer, json={"status": "review"}).status_code == 200


def test_released_claim_cannot_be_replayed_or_revived(host):
    client, owner, peer, _ = host
    url, hold = reserve(client, owner)
    release = url + "/lease/release"
    assert client.post(release, json=proof(hold), headers=owner).json() == {
        "resource": hold["resource"], "fence": 1, "state": "released"}
    assert client.post(release, json=proof(hold), headers=owner).status_code == 409
    assert client.post(url + "/lease", json=CLAIM, headers=owner).status_code == 409
    hold2 = client.post(url + "/lease", json=dict(CLAIM, expected_fence=1), headers=owner).json()
    assert hold2["fence"] == 2
    assert client.post(release, json=proof(hold), headers=owner).status_code == 409
    saved = client.patch(url, json={"lease": proof(hold2), "status": "done"}, headers=owner).json()["task"]
    assert saved["lease"]["state"] == "ineligible"
    assert client.post(url + "/lease", json=dict(CLAIM, expected_version=2, expected_fence=2),
                       headers=peer).status_code == 409
    assert client.post(release, json=proof(hold2), headers=owner).status_code == 409


@pytest.mark.parametrize("kind", ["task", "ticket"])
def test_two_hosts_one_winner_across_independent_stores(host, tmp_path, kind):
    first, a, b, _ = host
    second = local_client(create_app(workspace=tmp_path))
    assert first.app.state.db is not second.app.state.db
    key, payload = TICKET, {}
    if kind == "task":
        task = first.post(TASKS, json={"title": "Sort"}, headers=a).json()["task"]
        key, payload = task["id"], CLAIM
    url = f"{TASKS}/{key}/lease"
    barrier = Barrier(2)

    def compete(client, headers):
        barrier.wait(10)
        return client.post(url, headers=headers, json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(compete, first, a), pool.submit(compete, second, b)]
        replies = [job.result(timeout=15) for job in jobs]
    assert sorted(r.status_code for r in replies) == [200, 409]
    winner = next(i for i, r in enumerate(replies) if r.status_code == 200)
    receipt = replies[winner].json()
    assert receipt["fence"] == 1 and "lease_id" not in replies[1 - winner].text
    assert second.post(url + "/release", headers=[a, b][winner], json=proof(receipt)).status_code == 200


@pytest.mark.parametrize("bad", [
    {"ttl_seconds": 59}, {"ttl_seconds": 86401}, {"ttl_seconds": True}, {"ttl_seconds": "60"},
    {"fence": 20}, {"owner": "other"}, {"expected_version": 1}, {"expected_fence": False},
])
def test_bad_claim_never_writes(host, bad):
    client, owner, _, _ = host
    url = f"{TASKS}/{TICKET}/lease"
    assert client.post(url, json=bad, headers=owner).status_code == 422
    assert client.post(url, json={}, headers=owner).json()["fence"] == 1


def test_bad_resource_and_task_versions(host):
    client, owner, _, _ = host
    assert client.post(TASKS + "/42/lease", json=CLAIM, headers=owner).status_code == 404
    for key in ["0", "013", "t-20310405-21", "T-20310405-01.txt", "9007199254740992"]:
        assert client.post(f"{TASKS}/{key}/lease", json=CLAIM, headers=owner).status_code == 422
    task = client.post(TASKS, json={"title": "Sort"}, headers=owner).json()["task"]
    url = f"{TASKS}/{task['id']}/lease"
    assert client.post(url, json={}, headers=owner).status_code == 422
    assert client.post(url, json=dict(CLAIM, expected_version=2), headers=owner).status_code == 409
    assert client.post(url, json=CLAIM, headers=owner).json()["fence"] == 1


def test_ticket_page_only_shows_current_claims(host):
    client, owner, _, stamp = host
    for n in range(26):
        result = client.post(f"{TASKS}/T-20310405-{100+n}/lease", headers=owner, json={"ttl_seconds": 120 if n else 60})
        assert result.status_code == 200
    url = TASKS + "?ticket_lease_after="
    assert client.get(url + "bad", headers=owner).status_code == 422
    first = client.get(url, headers=owner).json()["ticket_leases"]
    assert first["next_after"] == "T-20310405-124"
    stamp[0] += 60  # One row from page one has expired, so the offset has shifted.
    second = client.get(url + first["next_after"], headers=owner).json()["ticket_leases"]
    assert [t["resource"] for t in second["items"]] == ["T-20310405-125"]
    assert second["next_after"] is None
    pages = [first, second]
    assert len({t["resource"] for page in pages for t in page["items"]}) == 26
    stamp[0] += 60
    assert client.get(TASKS + "?ticket_lease_after=", headers=owner).json()["ticket_leases"]["items"] == []


@pytest.mark.parametrize("view", ["detail", "list"])
def test_a_concurrent_completion_cannot_mix_task_versions_and_reservations(host, tmp_path, monkeypatch, view):
    client, owner, peer, _ = host
    url, hold = reserve(client, owner)
    other = local_client(create_app(workspace=tmp_path))
    describe = task_leases.describe_tasks

    def finish_elsewhere(conn, items, device):
        monkeypatch.setattr(task_leases, "describe_tasks", describe)
        edit = {"lease": proof(hold), "status": "done", "expected_version": 1}
        assert other.patch(url, headers=owner, json=edit).status_code == 200
        describe(conn, items, device)

    monkeypatch.setattr(task_leases, "describe_tasks", finish_elsewhere)
    prior = client.get(url if view == "detail" else TASKS, headers=peer).json()
    task = prior["task"] if view == "detail" else prior["tasks"][0]
    assert (task["version"], task["status"], task["lease"]["state"]) == (1, "open", "active")
    latest = client.get(url, headers=peer).json()["task"]
    assert (latest["version"], latest["status"], latest["lease"]["state"]) == (2, "done", "ineligible")


def test_upgrade_preserves_tasks_and_missing_ledger_cannot_reset_fence(tmp_path):
    db = Mile201DB(workspace=tmp_path)
    db.init()
    before = db.create_task(title="Prior work")
    with db._connect() as conn:
        # Construct a schema 13 fixture before any claim exists.
        conn.execute("ALTER TABLE device_agent_appointments DROP COLUMN start_cause_json")
        conn.execute("ALTER TABLE device_agent_runs DROP COLUMN start_cause_json")
        conn.execute("DROP TABLE task_leases")
        conn.execute("DROP TABLE gui_chat_handoffs")
        conn.execute("DELETE FROM schema_migrations WHERE version>=14")
        conn.execute("PRAGMA user_version=13")
    for _ in range(2):
        assert db.init()["schema_version"] == SCHEMA_VERSION >= 14
        assert db.get_task(before["id"]) == before
        assert "task_leases" in db.health_check()["tables"]
    with db._connect() as conn:
        conn.execute("ALTER TABLE task_leases RENAME TO inaccessible_leases")
    with pytest.raises(DatabaseSchemaError):
        db.init()
    assert db.health_check()["missing_tables"] == ["task_leases"]


def test_revocation_between_authentication_and_commit_never_changes_a_reserved_task(host, monkeypatch):
    client, owner, peer, _ = host
    url, hold = reserve(client, owner)
    store = client.app.state.db
    real_update = store.update_task

    def change(*args, **kwargs):
        assert store.revoke_device(kwargs["lease_device"])
        return real_update(*args, **kwargs)

    monkeypatch.setattr(store, "update_task", change)
    response = client.patch(url, headers=owner, json={"title": "Changed", "lease": proof(hold)})
    assert response.status_code == 409
    unchanged = client.get(url, headers=peer).json()["task"]
    assert unchanged["version"] == 1 and unchanged["title"] == "Sort books"


def test_late_renewal_never_reopens_a_released_claim(host, tmp_path):
    client, owner, _, stamp = host
    other = local_client(create_app(workspace=tmp_path))
    url, hold = reserve(client, owner)
    stamp[0] += 12
    barrier = Barrier(2)

    def invoke(receiver, operation):
        barrier.wait(timeout=10)
        return receiver.post(url + "/lease/" + operation, headers=owner, json=proof(hold))

    with ThreadPoolExecutor(max_workers=2) as pool:
        renew = pool.submit(invoke, client, "renew")
        release = pool.submit(invoke, other, "release")
        assert release.result().status_code == 200
        assert renew.result().status_code in (200, 409)
    assert client.get(url, headers=owner).json()["task"]["lease"]["state"] == "free"
    assert client.post(url + "/lease/renew", headers=owner, json=proof(hold)).status_code == 409


def test_completing_an_expired_task_prevents_renewal_after_clock_rollback(host):
    client, owner, peer, stamp = host
    url, hold = reserve(client, owner)
    stamp[0] += 60
    assert client.patch(url, headers=peer, json={"status": "done"}).status_code == 200
    stamp[0] -= 20
    assert client.post(url + "/lease/renew", headers=owner, json=proof(hold)).status_code == 409
    assert client.patch(url, headers=peer, json={"status": "open"}).status_code == 200


@pytest.mark.parametrize("method, suffix", [
    ("POST", "/lease"), ("POST", "/lease/renew"), ("POST", "/lease/release"),
    ("PATCH", ""), ("PUT", ""),
])
def test_bad_proof_never_echoes_a_receipt(host, method, suffix):
    client, owner, _, _ = host
    url, row = reserve(client, owner)
    malformed = {**proof(row), "lease_id": row["lease_id"] + "!"}
    payload = malformed if suffix else {"lease": malformed, "expected_version": 1, "title": "Changed"}
    response = client.request(method, url + suffix, json=payload, headers=owner)
    assert response.status_code == 422
    assert row["lease_id"] not in response.text
    assert response.headers["Cache-Control"] == "no-store"
    readback = client.get(url, headers=owner).json()["task"]
    assert readback["title"] == "Sort books" and readback["lease"]["state"] == "active"
