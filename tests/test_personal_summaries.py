"""Synthetic snapshots only. No account, profile or file from a user workspace."""

import hashlib
import sqlite3
from contextlib import closing

import pytest
from test_app import device_headers, local_client

from mile201.app import create_app
from mile201.personal_summaries import FINANCE, TAX, summary_grants, summary_reason


@pytest.fixture
def snapshot(monkeypatch, tmp_path):
    for key in ("FINANCE_DEVICE_ID", "FINANCE_SNAPSHOT_SHA256", "TAX_DEVICE_ID", "TAX_PROFILE",
                "PERSONAL_DEVICE_ID", "COUNTS_DEVICE_ID"):
        monkeypatch.delenv(f"MILE201_{key}", raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        owner = client.get("/api/device-auth/me", headers=auth).json()["id"]
    path = tmp_path / "state" / "persoenliches.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE bank_accounts(id INTEGER PRIMARY KEY, balance REAL, balance_date TEXT, iban TEXT);
            INSERT INTO bank_accounts VALUES(987, -5.25, '2026-03-02', 'never-send');
            INSERT INTO bank_accounts VALUES(991, NULL, 'never-send', 'never-send');
            CREATE TABLE credit_contracts(id INTEGER PRIMARY KEY, active INTEGER, monthly_payment REAL, notes TEXT);
            INSERT INTO credit_contracts VALUES(882, 0, 0.0, 'never-send');
            CREATE TABLE steuer_dokumente(username TEXT COLLATE NOCASE, steuerjahr INTEGER, dateipfad TEXT);
            INSERT INTO steuer_dokumente VALUES ('testA', 2025, 'never-send'), ('testa', 2025, 'never-send'),
                ('testA', 2024, 'never-send'), ('other', 2019, 'never-send');
            CREATE TABLE steuer_posten(username TEXT, steuerjahr INTEGER, brutto REAL);
            INSERT INTO steuer_posten VALUES ('testA', 2025, 550), ('testA', 2025, 600),
                ('other', 2019, 3), (NULL, 2025, 30);
        """)
    return path, auth, owner


def permit(monkeypatch, snapshot):
    path, _, owner = snapshot
    monkeypatch.setenv("MILE201_FINANCE_DEVICE_ID", owner)
    monkeypatch.setenv("MILE201_FINANCE_SNAPSHOT_SHA256", hashlib.sha256(path.read_bytes()).hexdigest())
    monkeypatch.setenv("MILE201_TAX_DEVICE_ID", owner)
    monkeypatch.setenv("MILE201_TAX_PROFILE", "testA")


def test_no_implicit_access(tmp_path, snapshot, monkeypatch):
    _, auth, owner = snapshot
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)
    monkeypatch.setenv("MILE201_COUNTS_DEVICE_ID", owner)
    assert not summary_grants()
    monkeypatch.setenv("MILE201_FINANCE_DEVICE_ID", owner)
    monkeypatch.setenv("MILE201_TAX_DEVICE_ID", owner)
    assert not summary_grants()
    monkeypatch.setenv("MILE201_TAX_PROFILE", "  ")
    monkeypatch.setenv("MILE201_FINANCE_SNAPSHOT_SHA256", "invalid")
    with local_client(create_app(workspace=tmp_path)) as client:
        for route in (FINANCE, TAX):
            assert route not in client.get("/api/gui/capabilities", headers=auth).text
            assert client.get(route, headers=auth).status_code == 404
    permit(monkeypatch, snapshot)
    for app in (create_app(workspace=tmp_path, device_auth=False, auth_token="example"),
                create_app(db_path=tmp_path / "standalone.db")):
        assert not any(getattr(route, "path", None) in (FINANCE, TAX) for route in app.routes)


def test_device_boundary_and_exact_profile(tmp_path, snapshot, monkeypatch):
    path, auth, _ = snapshot
    permit(monkeypatch, snapshot)
    before = path.read_bytes()
    with local_client(create_app(workspace=tmp_path)) as client:
        other = device_headers(client)
        for route in summary_grants():
            assert route not in client.get("/openapi.json").json()["paths"]
            assert client.get(route).status_code == 401
            assert client.post(route, headers=auth).status_code == 405
            assert client.get(route + "?username=other", headers=other).status_code == 404
            assert route not in client.get("/api/gui/capabilities", headers=other).text
            cap = client.get("/api/gui/capabilities", headers=auth).json()["endpoints"]
            assert any(row["path"] == route and row["auth"] == "device-bearer" for row in cap)
            if summary_reason(route):
                assert client.get(route, headers=auth).status_code == 503
                continue
            for query in ("?username=other", "?offset=0&offset=1", "?limit=0"):
                assert client.get(route + query, headers=auth).status_code == 400
            response = client.get(route, headers=auth)
            assert response.headers["cache-control"] == "no-store"
            assert response.headers["x-gui-auth-mode"] == "device"
            assert "never-send" not in response.text and "testA" not in response.text
        assert client.get(TAX + "?limit=1", headers=auth).json() == {
            "items": [{"year": 2025, "documents": 1, "entries": 2}], "documents": True, "entries": True,
            "limit": 1, "offset": 0, "total": 2, "next_offset": 1,
        }
        assert client.get(TAX + "?limit=1&offset=1", headers=auth).json()["items"] == [
            {"year": 2024, "documents": 1, "entries": 0}]
        assert client.post("/api/device-auth/logout", headers=auth).status_code == 204
        assert client.get(TAX, headers=auth).status_code == 401
    assert path.read_bytes() == before and not list(path.parent.glob(path.name + "-*"))


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "serialize"), reason="no SQLite image support")
def test_finance_uses_only_the_approved_image(tmp_path, snapshot, monkeypatch):
    path, auth, _ = snapshot
    permit(monkeypatch, snapshot)
    monkeypatch.delenv("MILE201_TAX_PROFILE")
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get(TAX, headers=auth).status_code == 404
        assert client.get(FINANCE, headers=auth).json() == {
            "items": [{"kind": "account", "balance": -5.25, "as_of": "2026-03-02"},
                      {"kind": "account", "balance": None, "as_of": None},
                      {"kind": "credit", "active": False, "monthly_payment": 0.0}],
            "accounts": True, "credits": True, "total": 3, "limit": 50, "offset": 0, "next_offset": None,
        }
        with closing(sqlite3.connect(path)) as db:
            db.executescript("UPDATE bank_accounts SET balance = 90")
        assert client.get(FINANCE, headers=auth).status_code == 503


@pytest.mark.parametrize("change", ["sidecar", "wal", "late_sidecar"])
def test_open_or_changed_snapshot_fails_closed(tmp_path, snapshot, monkeypatch, change):
    path, auth, _ = snapshot
    if change == "wal":
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    permit(monkeypatch, snapshot)
    with local_client(create_app(workspace=tmp_path)) as client:
        if change == "sidecar":
            path.with_name(path.name + "-journal").touch()
        if change == "late_sidecar":
            from mile201 import personal_summaries
            original = personal_summaries.read_snapshot

            def sidecar_during_read(state, read):
                def checked(db):
                    result = read(db)
                    # Simulate another publisher while the read transaction is still held.
                    path.with_name(path.name + "-shm").touch()
                    return result

                return original(state, checked)

            monkeypatch.setattr(personal_summaries, "read_snapshot", sidecar_during_read)
        for route in summary_grants():
            assert client.get(route, headers=auth).status_code == 503
        if change == "wal":
            assert not list(path.parent.glob(path.name + "-*"))


def test_partial_or_malformed_source(tmp_path, snapshot, monkeypatch):
    path, auth, _ = snapshot
    with closing(sqlite3.connect(path)) as db:
        db.executescript("DROP TABLE steuer_posten; ALTER TABLE bank_accounts ADD COLUMN username TEXT;")
    permit(monkeypatch, snapshot)
    with local_client(create_app(workspace=tmp_path)) as client:
        page = client.get(TAX, headers=auth).json()
        assert page["entries"] is False and page["items"][0]["entries"] is None
        if FINANCE in summary_grants():
            assert client.get(FINANCE, headers=auth).status_code == 503
        with closing(sqlite3.connect(path)) as db:
            db.executescript("DROP TABLE steuer_dokumente; CREATE VIEW steuer_dokumente AS SELECT 1;")
        assert client.get(TAX, headers=auth).status_code == 503


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "serialize"), reason="no SQLite image support")
def test_path_swap_after_hash_never_reads_another_image(tmp_path, snapshot, monkeypatch):
    from mile201 import personal_summaries
    path, auth, _ = snapshot
    permit(monkeypatch, snapshot)
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(path.read_bytes())
    with closing(sqlite3.connect(replacement)) as db:
        db.executescript("UPDATE bank_accounts SET balance = 90")
    original = personal_summaries._present
    attempts = []

    def swap(db, table, columns):
        if not attempts:
            attempts.append(True)
            replacement.replace(path)  # Windows may reject replacing an open file.
        return original(db, table, columns)

    monkeypatch.setattr(personal_summaries, "_present", swap)
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get(FINANCE, headers=auth).status_code == 503
        assert attempts


def test_missing_sqlite_image_support_disables_only_finance(tmp_path, snapshot, monkeypatch):
    from types import SimpleNamespace

    from mile201 import personal_summaries

    _, auth, _ = snapshot
    permit(monkeypatch, snapshot)
    monkeypatch.setattr(personal_summaries, "sqlite3", SimpleNamespace(Connection=object))
    with local_client(create_app(workspace=tmp_path)) as client:
        caps = client.get("/api/gui/capabilities", headers=auth).json()["endpoints"]
        row = next(r for r in caps if r["path"] == FINANCE)
        assert row["available"] is False and row["reason_code"] == "finance_snapshot_check_unavailable"
        response = client.get(FINANCE, headers=auth)
        assert response.status_code == 503 and response.json()["detail"] == row["reason_code"]
        assert client.get(TAX, headers=auth).json()["total"] == 2
        other = device_headers(client)
        assert client.get(FINANCE, headers=other).status_code == 404
        assert FINANCE not in client.get("/api/gui/capabilities", headers=other).text
