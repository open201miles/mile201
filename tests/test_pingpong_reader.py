"""Only an operator-configured device may offer and confirm a pinned local status check."""
import hashlib
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_agent_profiles import CONFIG, _setup
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS
from test_installed_skill_roles import COMMIT, _write
from test_role_composition import choices, payload
from test_skill_actions import READ_ID, send

from mile201.app import create_app

REV = "dccfdd8a8f82979ee730ac968438f4f2b1bd1209"
ENV = "MILE201_PINGPONG_READER_CONFIG"
SOURCE = "skill:pingpong:pingpong"


@pytest.fixture()
def ping(tmp_path, skill_receipt, monkeypatch):
    tmp_path = tmp_path.resolve()
    monkeypatch.delenv(ENV, raising=False)
    tx = json.loads(json.dumps(skill_receipt).replace(COMMIT, REV).replace("general", "infrastructure")
                    .replace("sample", "pingpong").replace("reviewer", "pingpong"))
    tx["components"] = tx["components"][:1]
    (tmp_path / "skills/sample").rename(tmp_path / "skills/pingpong")
    proof = tx["components"][0]["detail"]["role_binding"]
    proof["roles"][0].update(modes=["ListenSync"], providers=["codex"])
    _write(tmp_path, tx)
    program = tmp_path / "reader.py"
    program.write_bytes(b"# synthetic check")
    root = tmp_path / "demo-sync"
    (root / "agents/registry").mkdir(parents=True)
    config = tmp_path / "local.json"
    runs = []

    def begin(**kw):
        assert kw["mode"] == "safe" and kw["backend_id"] == "codex" and kw["model_id"] == "no-model"
        data = {k: v for k, v in kw.items() if k not in ("mode", "event_recorder")}
        data.update(assignment_id=READ_ID, session_id="demo", started_at="2026-01-02T03:04:05+00:00")
        kw["event_recorder"](dict(data, event="assignment.started", status="started"))
        return SimpleNamespace(**data)

    def finish(**kw):
        kw["event_recorder"](dict(vars(kw["assignment"]), event="assignment.ended", status=kw["status"],
                                   result=kw["result"], ended_at="2026-01-02T03:04:06+00:00"))

    monkeypatch.setitem(sys.modules, "agents_heart", SimpleNamespace(begin_assignment=begin, finish_assignment=finish))
    with local_client(create_app(workspace=tmp_path, gui_chat_config=CONFIG)) as c:
        owner, peer = device_headers(c), device_headers(c)
        key = c.post(BLUEPRINTS, headers=owner, json=payload(choices(c, owner))).json()["id"]
        assert _setup(c, owner, key).status_code == 200
        with c.app.state.blueprints.transaction() as conn:
            device = c.app.state.blueprints.active_profile(conn, key)["device_id"]
        url = f"/api/agents/system-blueprint-{key}/skill-actions"
        setup = dict(device=device, blueprint_id=key, profile_version=1, blueprint_version=1,
                     slot="demo-slot", sync_root=str(root), reader=str(program))
        config.write_text(json.dumps(setup))
        request = dict(profile_version=1, blueprint_version=1, source_ref=SOURCE, revision=REV)

        def post(auth=owner, **extra):
            return c.post(url + "/offer", headers=auth, json={**request, **extra})

        def listing():
            return c.get(url, headers=owner).json()

        assert "available_read" not in listing() and post().status_code == 404
        monkeypatch.setenv(ENV, str(config))
        from mile201 import pingpong_reader as reader
        monkeypatch.setattr(reader, "READER_SHA", hashlib.sha256(program.read_bytes()).hexdigest())
        monkeypatch.setattr(reader, "SKILL_SHA", proof["sha256"])
        monkeypatch.setattr(reader, "PROMPT_SHA", proof["roles"][0]["prompt_sha256"])

        def run(args, **kw):
            runs.append((args, kw))
            return SimpleNamespace(returncode=1, stdout=b'{"slot":"demo-slot","verdict":"idle","secret":"private"}')

        monkeypatch.setattr(reader, "run", run)
        yield SimpleNamespace(c=c, url=url, owner=owner, peer=peer, key=key, tmp_path=tmp_path, tx=tx, proof=proof,
                              post=post, listing=listing, request=request, config=config, setup=setup, begin=begin,
                              device=device, program=program, reader=reader, root=root, runs=runs)


def test_read_is_explicit_bound_private_and_once(ping):
    a = ping
    response = a.c.get("/api/gui/capabilities", headers=a.owner)
    assert response.status_code == 200
    offers = [item for item in response.json()["endpoints"] if item["path"] == "/api/agents/{id}/skill-actions/offer"]
    assert len(offers) == 1
    assert offers[0]["method"] == "POST" and offers[0]["kind"] == "write"
    assert offers[0]["auth"] == "device-bearer" and offers[0]["available"] is True
    assert a.c.post(a.url + "/offer", json=a.request).status_code == 401
    assert not a.runs
    expected = dict(a.request, label="PingPong", mode="ListenSync", provider="codex")
    assert a.listing()["available_read"] == expected
    assert a.post(a.peer).status_code == 404
    for extra in ({"slot": "other"}, {"confirm": True}, {"profile_version": True}, {"reader": "other"}):
        assert a.post(**extra).status_code == 422
    for extra in ({"source_ref": "another"}, {"revision": "a" * 40}, {"blueprint_version": 2}):
        assert a.post(**extra).status_code == 409
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(lambda _: a.post().json(), range(2))
    key = first["approval_id"]
    assert first == second == dict(expected, approval_id=key)
    assert a.listing()["pending"] == [first] and not a.runs
    assert send(a, key, a.peer).status_code == 404
    assert send(a, key, confirm=False).status_code == 422 and not a.runs
    result = send(a, key)
    assert result.status_code == 200 and result.json()["outcome"] == "idle"
    assert send(a, key).status_code == 404
    (args, kwargs), = a.runs
    assert args == [sys.executable, "-I", "-B", "-", "check", "--slot", "demo-slot", "--sync-root", str(a.root), "--json"]
    assert kwargs["input"] == a.program.read_bytes() and 0 < kwargs["timeout"] <= 5
    for secret in ("demo-slot", "demo-sync", a.device, "private", str(a.config)):
        assert secret not in result.text and secret not in str(a.listing())


@pytest.mark.parametrize("change", ["delete", "slot", "reader", "profile", "source", "mode", "during", "link"])
def test_revoked_read_never_launches(ping, change, monkeypatch):
    a = ping
    key = a.post().json()["approval_id"]
    if change == "delete":
        a.config.unlink()
    elif change == "slot":
        a.config.write_text(json.dumps(dict(a.setup, slot="changed")))
    elif change == "profile":
        assert _setup(a.c, a.owner, a.key).status_code == 200
    elif change == "reader":
        a.program.write_bytes(b"changed")
    elif change == "source":
        a.proof["repository"] = "https://example.invalid/skills"
        _write(a.tmp_path, a.tx)
    elif change == "mode":
        a.proof["roles"][0]["modes"] = ["WriteSync"]
        _write(a.tmp_path, a.tx)
    elif change == "link":
        try:
            (a.root / "agents/registry/test.state.json").symlink_to(a.program)
        except OSError:
            pytest.skip("symlinks unavailable")
    else:
        def revoke(**kw):
            a.config.unlink()
            return a.begin(**kw)

        monkeypatch.setattr("agents_heart.begin_assignment", revoke)
    assert send(a, key).status_code == 409
    assert send(a, key).status_code == 404 and not a.runs
    if change not in ("slot", "link"):
        assert "available_read" not in a.listing()


def test_invalid_configuration_or_receipt_is_not_offered(ping, monkeypatch):
    a = ping
    for extra in ({"slot": "../bad"}, {"device": "another"}, {"reader": "local"}, {"command": "ignored"},
                  {"sync_root": "//remote/path"}, {"blueprint_id": True}, {"profile_version": 2}):
        a.config.write_text(json.dumps(dict(a.setup, **extra)))
        assert "available_read" not in a.listing() and a.post().status_code in (404, 409)
    a.config.write_text(json.dumps(a.setup))
    monkeypatch.setattr(a.reader, "PROMPT_SHA", "e" * 64)
    assert "available_read" not in a.listing() and a.post().status_code == 409 and not a.runs


@pytest.mark.parametrize("code,data", [(1, b""), (1, b'{"slot":"demo-slot","verdict":"call-for-me"}'),
                                       (0, b'{"slot":"other","verdict":"call-for-me"}'),
                                       (3, b'{"verdict":"check-failed","error":"private"}'), (None, b"")])
def test_subprocess_failure_cannot_look_idle(ping, code, data, monkeypatch):
    a = ping

    def failure(*args, **kw):
        if code is None:
            raise TimeoutError("private")
        return SimpleNamespace(returncode=code, stdout=data)

    monkeypatch.setattr(a.reader, "run", failure)
    key = a.post().json()["approval_id"]
    result = send(a, key)
    assert result.status_code == 503 and "private" not in result.text
    assert a.listing()["recent"][0]["outcome"] == "error"
    assert send(a, key).status_code == 404


def test_recreated_config_does_not_restore_a_previous_offer(ping):
    a = ping
    key = a.post().json()["approval_id"]
    a.config.unlink()
    assert a.listing()["pending"] == []
    a.config.write_text(json.dumps(a.setup))
    assert send(a, key).status_code == 409 and not a.runs


def test_profile_change_while_inspecting_sync_entries_blocks_launch(ping, monkeypatch):
    a = ping
    key = a.post().json()["approval_id"]
    verify = a.reader._check_tree

    def inspect(root):
        verify(root)
        assert _setup(a.c, a.owner, a.key).status_code == 200

    monkeypatch.setattr(a.reader, "_check_tree", inspect)
    assert send(a, key).status_code == 409 and not a.runs

@pytest.mark.parametrize("change", ["profile", "role", "expiry", "inputs", "operator"])
def test_changes_while_preparing_program_prevent_read(ping, change, monkeypatch):
    from mile201 import skill_actions

    a = ping
    key = a.post().json()["approval_id"]
    original = a.reader.PingPongReader._program
    reads = []

    def prepare(reader):
        program = original(reader)
        reads.append(True)
        if len(reads) == 2:
            if change == "profile":
                assert _setup(a.c, a.owner, a.key).status_code == 200
            elif change == "role":
                a.proof["roles"][0]["modes"] = ["WriteSync"]
                _write(a.tmp_path, a.tx)
            elif change == "expiry":
                monkeypatch.setattr(skill_actions, "_now", lambda: float("inf"))
            elif change == "inputs":
                (a.root / "agents/registry/test.state.json").write_bytes(b"x" * (4 * 1024 * 1024 + 1))
            else:
                a.config.write_text(json.dumps(dict(a.setup, slot="changed")))
        return program

    monkeypatch.setattr(a.reader.PingPongReader, "_program", prepare)
    result = send(a, key)
    assert len(reads) >= 2
    assert result.status_code == (404 if change == "expiry" else 409)
    assert not a.runs
    assert send(a, key).status_code == 404
