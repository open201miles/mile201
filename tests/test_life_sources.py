"""Exercise the actual optional Life readers with disposable copies and distinct paired devices."""
import hashlib
import json
import sqlite3
from contextlib import closing

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app

HEALTH = "/api/life/overview"
AGENDA = "/api/agenda"
EXPORT = AGENDA + "/export"
CAPS = "/api/gui/capabilities"


@pytest.fixture
def copies(tmp_path, monkeypatch):
    for base in ("HEALTH", "AGENDA"):
        for suffix in ("DEVICE_ID", "SNAPSHOT_SHA256"):
            monkeypatch.delenv(f"MILE201_{base}_{suffix}", raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        owner = client.get("/api/device-auth/me", headers=auth).json()["id"]
    health = tmp_path / "state" / "health-snapshot.db"
    with closing(sqlite3.connect(health)) as conn:
        conn.executescript("""
            CREATE TABLE diagnoses(status TEXT, note TEXT);
            INSERT INTO diagnoses VALUES ('aktiv', 'private-content'), ('archiv', 'private-content');
            CREATE TABLE energy_logs(recorded_at TEXT, spoon_budget INTEGER);
            INSERT INTO energy_logs VALUES ('2026-03-12', 6);
        """)
    agenda = tmp_path / "state" / "agenda-snapshot.json"
    agenda.write_text(json.dumps({"items": [
        {"id": "A1", "title": "Bücher/Ideen", "horizon": "short", "plans": [{"path": "private-content"}]},
        {"id": "A2", "title": "Later", "horizon": "long", "owner": "private-content"},
    ]}), encoding="utf-8")
    return auth, owner, health, agenda


def permit(monkeypatch, copies, only=None):
    _, owner, health, agenda = copies
    for name, file in (("HEALTH", health), ("AGENDA", agenda)):
        if not only or name == only:
            monkeypatch.setenv(f"MILE201_{name}_DEVICE_ID", owner)
            monkeypatch.setenv(f"MILE201_{name}_SNAPSHOT_SHA256", hashlib.sha256(file.read_bytes()).hexdigest())


def with_readers():
    pytest.importorskip("assistant_core.health_summary")
    pytest.importorskip("assistant_core.agenda_report")


@pytest.mark.parametrize("configured", [False, True])
def test_unconfigured_views_and_independent_grants(tmp_path, copies, monkeypatch, configured):
    auth, owner, _, _ = copies
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    monkeypatch.setenv("MILE201_HEALTH_DEVICE_ID", owner)
    monkeypatch.setenv("MILE201_HEALTH_SNAPSHOT_SHA256", "invalid")
    if configured:
        permit(monkeypatch, copies, only="AGENDA")
    with local_client(create_app(workspace=tmp_path)) as client:
        advertised = client.get(CAPS, headers=auth).json()["endpoints"]
        assert not any(e["path"] == HEALTH for e in advertised)
        assert any(e["path"] == AGENDA for e in advertised) is configured
        assert client.get(HEALTH, headers=auth).status_code == 404
        other = device_headers(client)
        for path in (AGENDA, EXPORT, HEALTH):
            assert path not in client.get(CAPS, headers=other).text
            assert client.get(path + "?horizon=other", headers=other).status_code == 404
            assert path not in client.get("/openapi.json", headers=auth).text
    permit(monkeypatch, copies)
    for index, app in enumerate((create_app(workspace=tmp_path, device_auth=False, auth_token="example"),
                                 create_app(db_path=tmp_path / "standalone.db"))):
        with local_client(app) as client:
            headers = {"Authorization": "Bearer example"} if index == 0 else device_headers(client)
            for path in (AGENDA, EXPORT, HEALTH):
                assert client.get(path, headers=headers).status_code == 404


def test_older_provider_does_not_claim_support(tmp_path, copies, monkeypatch):
    permit(monkeypatch, copies)
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda *_: None)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = copies[0]
        caps = {e["path"]: e for e in client.get(CAPS, headers=auth).json()["endpoints"]}
        for path in (HEALTH, AGENDA, EXPORT):
            assert caps[path]["available"] is False
            assert client.get(path, headers=auth).status_code == 503


def test_paired_reads_are_aggregate_only_and_match_export(tmp_path, copies, monkeypatch):
    with_readers()
    auth, owner, health, agenda = copies
    permit(monkeypatch, copies)
    before = [f.read_bytes() for f in (health, agenda)]
    with local_client(create_app(workspace=tmp_path)) as client:
        caps = {e["path"]: e for e in client.get(CAPS, headers=auth).json()["endpoints"]}
        for path in (HEALTH, AGENDA, EXPORT):
            assert caps[path]["available"] is True
            response = client.get(path, headers=auth)
            assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
            assert b"private-content" not in response.content and owner.encode() not in response.content
            assert client.post(path, headers=auth).status_code == 405
        summary = client.get(HEALTH, headers=auth).json()["health_energy"]
        assert summary["data_source"] == "measured" and summary["local_only"] and summary["zero_pii"]
        assert summary["spoon_budget"] == 6 and summary["active_entries_count"] == 1
        assert summary["upcoming_exams_30d"] is None and summary["last_recorded_at"] == "2026-03-12"
        for horizon, count in (("all", 2), ("long", 1), ("mid", 0), ("short", 1)):
            data = client.get(AGENDA, params={"horizon": horizon}, headers=auth).json()
            assert data["count"] == len(data["items"]) == count
            for fmt in ("pdf", "html", "md", "txt"):
                res = client.get(EXPORT, params={"horizon": horizon, "format": fmt, "language": "en"}, headers=auth)
                assert res.status_code == 200 and b"private-content" not in res.content
                assert (b"A1" in res.content) is (horizon in ("all", "short"))
                assert (b"A2" in res.content) is (horizon in ("all", "long"))
                assert res.headers["content-disposition"].endswith(f'{horizon}.{fmt}"')
        for path in (HEALTH + "?source=other", AGENDA + "?horizon=other", EXPORT + "?format=ics",
                     EXPORT + "?horizon=all&horizon=mid", EXPORT + "?language=xxx", AGENDA + "?source=alternate"):
            assert client.get(path, headers=auth).status_code == 400
    assert before == [f.read_bytes() for f in (health, agenda)]


def test_a_different_copy_needs_a_new_opt_in(tmp_path, copies, monkeypatch):
    with_readers()
    auth, _, health, agenda = copies
    permit(monkeypatch, copies)
    with local_client(create_app(workspace=tmp_path)) as client:
        agenda.write_text('{"items":[{"title":"Unexpected"}]}', encoding="utf-8")
        with closing(sqlite3.connect(health)) as db:
            db.executescript("UPDATE energy_logs SET spoon_budget=2")
        for path in (HEALTH, AGENDA, EXPORT):
            res = client.get(path, headers=auth)
            assert res.status_code == 503 and "Unexpected" not in res.text


@pytest.mark.parametrize("content", ['{"items":[],"items":[]}', '{"items":[{"title":"Bad","weight":NaN}]}',
                                     '[]', '{}', 'not json', '[' * 1200 + ']' * 1200])
def test_invalid_agenda_has_no_download(tmp_path, copies, monkeypatch, content):
    with_readers()
    auth, _, _, agenda = copies
    agenda.write_text(content, encoding="utf-8")
    permit(monkeypatch, copies)
    with local_client(create_app(workspace=tmp_path)) as client:
        for path in (AGENDA, EXPORT):
            assert client.get(path, headers=auth).status_code == 503
        assert client.get(HEALTH, headers=auth).status_code == 200


def test_missing_health_source_and_unrepresentable_pdf(tmp_path, copies, monkeypatch):
    with_readers()
    auth, _, health, agenda = copies
    agenda.write_text('{"items":[{"title":"春"}]}', encoding="utf-8")
    permit(monkeypatch, copies)
    with local_client(create_app(workspace=tmp_path)) as client:
        health.rename(health.with_suffix(".offline"))
        assert client.get(HEALTH, headers=auth).json()["health_energy"]["data_source"] == "empty_configured"
        assert client.get(EXPORT + "?format=pdf", headers=auth).status_code == 422
        assert "春" in client.get(EXPORT + "?format=html", headers=auth).text

@pytest.mark.parametrize("kind", ["HEALTH", "AGENDA"])
def test_each_view_has_its_own_device(tmp_path, copies, monkeypatch, kind):
    with_readers()
    auth, _, _, _ = copies
    permit(monkeypatch, copies, only=kind)
    with local_client(create_app(workspace=tmp_path)) as client:
        other = device_headers(client)
        for path in (HEALTH, AGENDA, EXPORT):
            wanted = (kind == "HEALTH") == (path == HEALTH)
            assert client.get(path, headers=auth).status_code == (200 if wanted else 404)
            assert client.get(path, headers=other).status_code == 404
            assert client.get(path).status_code == 401
            assert path not in client.get(CAPS, headers=other).text


def test_recheck_readback_and_reject_unexpected_health_fields(tmp_path, copies, monkeypatch):
    with_readers()
    from assistant_core import health_summary as module

    auth, _, _, _ = copies
    permit(monkeypatch, copies)
    with local_client(create_app(workspace=tmp_path)) as client:
        original = module.health_summary
        monkeypatch.setattr(module, "health_summary", lambda path: {**original(path), "text": "private-content"})
        response = client.get(HEALTH, headers=auth)
        assert response.status_code == 200 and b"private-content" not in response.content
        for field in ({"zero_pii": False}, {"local_only": False}, {"spoon_budget": True},
                      {"upcoming_exams_30d": -1}, {"last_recorded_at": "not-a-date"}):
            monkeypatch.setattr(module, "health_summary", lambda path, field=field: {**original(path), **field})
            assert client.get(HEALTH, headers=auth).status_code == 503


def test_snapshot_is_unchanged_during_measurement(tmp_path, copies, monkeypatch):
    with_readers()
    from assistant_core import health_summary as module

    auth, _, _, _ = copies
    permit(monkeypatch, copies)
    with local_client(create_app(workspace=tmp_path)) as client:
        original = module.health_summary

        def replaced(path):
            values = original(path)
            with closing(sqlite3.connect(path)) as db:
                db.executescript("UPDATE energy_logs SET spoon_budget=9")
            return values

        monkeypatch.setattr(module, "health_summary", replaced)
        assert client.get(HEALTH, headers=auth).status_code == 503
        assert client.get(AGENDA, headers=auth).status_code == 200

@pytest.mark.parametrize("difference", [None, "st_ino", "st_dev", "st_size", "st_mtime_ns", "during_read"])
def test_snapshot_identity_across_path_and_handle(tmp_path, monkeypatch, difference):
    from types import SimpleNamespace

    from mile201 import life_sources

    path = tmp_path.resolve() / "approved.json"
    path.write_bytes(b"{}")
    digest = hashlib.sha256(b"{}").hexdigest()
    info = path.lstat()
    calls = []

    def fstat(fd):
        calls.append(fd)
        attrs = {key: getattr(info, key) for key in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_mode")}
        # On Windows the path and the descriptor can disagree on the meaning of ctime.
        attrs["st_ctime_ns"] = info.st_ctime_ns + 4000
        if difference == "during_read":
            attrs["st_ctime_ns"] += len(calls)
        elif difference:
            attrs[difference] += 1
        return SimpleNamespace(**attrs)

    monkeypatch.setattr(life_sources, "os", SimpleNamespace(fstat=fstat))
    if difference is None:
        assert life_sources._checked(path, digest, 100, keep=True)[1] == b"{}"
        assert len(calls) == 2 and calls[0] == calls[1]
    else:
        with pytest.raises(ValueError):
            life_sources._checked(path, digest, 100)
