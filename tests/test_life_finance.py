"""Life reads small, non-identifying counters from one approved synthetic snapshot."""
import sqlite3
from contextlib import closing

import pytest
import test_personal_summaries as samples
from test_app import device_headers, local_client

from mile201.app import create_app

snapshot = samples.snapshot
PATH = "/api/life/finance"
EXTRA = "MILE201_FINANCE_EXTRA_COUNTS"
SCHEMA = """
CREATE TABLE abo_subscriptions(id INTEGER PRIMARY KEY, name TEXT, aktiv INTEGER, bestaetigt INTEGER);
INSERT INTO abo_subscriptions VALUES (1,'never-send',1,1),(2,'never-send',1,0),(3,'never-send',0,1),
 (4,'never-send',1,NULL),(5,'never-send',NULL,NULL);
CREATE TABLE financial_emails(id INTEGER PRIMARY KEY, message_id TEXT UNIQUE, status TEXT, subject TEXT);
INSERT INTO financial_emails VALUES (1,'never-send','neu','never-send'),(2,'other','ignoriert','never-send');
CREATE TABLE household_finances(id INTEGER PRIMARY KEY, entry_type TEXT, description TEXT);
INSERT INTO household_finances VALUES (1,'einnahme','never-send'),(2,'ausgabe','never-send');
CREATE TABLE wish_items(id INTEGER PRIMARY KEY, title TEXT, status TEXT, review_at TEXT);
INSERT INTO wish_items VALUES (1,'never-send','review_due','2025-01-10'),(2,'never-send','discarded','2020-06-10'),
 (3,'never-send','cooling_off','2000-01-01'),(4,'never-send','cooling_off','2999-01-01');
"""
pytestmark = pytest.mark.skipif(not hasattr(sqlite3.Connection, "serialize"), reason="no SQLite image support")


def initialize(monkeypatch, snapshot, sql="", extra="", subscriptions=False):
    path, _, owner = snapshot
    if sql:
        with closing(sqlite3.connect(path)) as db:
            db.executescript(sql)
    samples.permit(monkeypatch, snapshot)
    monkeypatch.setenv(EXTRA, extra)
    if subscriptions:
        monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", owner)


def test_life_counts_are_bound_to_device_and_whole_snapshot(tmp_path, snapshot, monkeypatch):
    path, auth, _ = snapshot
    initialize(monkeypatch, snapshot, SCHEMA + """
        WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<120)
        INSERT INTO bank_accounts SELECT i, 0, '2026-01-01', 'never-send' FROM n;
    """, "mail,household,wishlist", True)
    before = path.read_bytes()
    with local_client(create_app(workspace=tmp_path)) as client:
        other = device_headers(client)
        assert PATH not in client.get("/api/gui/capabilities", headers=other).text
        assert PATH not in client.get("/openapi.json", headers=auth).text
        assert client.get(PATH + "?offset=1", headers=other).status_code == 404
        assert PATH in client.get("/api/gui/capabilities", headers=auth).text
        for query in ("?offset=0", "?limit=10", "?device=user", "?fields=mail"):
            assert client.get(PATH + query, headers=auth).status_code == 400
        res = client.get(PATH, headers=auth)
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        assert "never-send" not in res.text and "987" not in res.text and "-5.25" not in res.text
        assert res.json() == {
            "accounts": {"state": "measured", "total": 122, "with_balance": 121},
            "credits": {"state": "measured", "total": 1, "active": 0, "unknown": 0},
            "subscriptions": {"state": "measured", "total": 5, "active": 3, "confirmed": 1,
                              "unconfirmed": 1, "unverified": 1, "unknown": 1},
            "mail": {"state": "measured", "total": 2, "ignored": 1},
            "household": {"state": "measured", "income": 1, "expenses": 1},
            "wishlist": {"state": "measured", "total": 3, "review_due": 2},
        }
        assert path.read_bytes() == before
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO bank_accounts(id) VALUES (822)")
            db.commit()
        assert client.get(PATH, headers=auth).status_code == 503


@pytest.mark.parametrize("extra", ["", "mail,unknown", "mail,mail", "*,mail"])
def test_other_sections_need_specific_opt_ins(tmp_path, snapshot, monkeypatch, extra):
    _, auth, _ = snapshot
    initialize(monkeypatch, snapshot, SCHEMA, extra)
    monkeypatch.setenv("MILE201_PERSONAL_DEVICE_ID", "b" * 32)
    with local_client(create_app(workspace=tmp_path)) as client:
        for name in ("mail", "subscriptions", "wishlist", "household"):
            assert client.get(PATH, headers=auth).json()[name] == {"state": "not_granted"}


def test_missing_empty_and_invalid_are_distinct(tmp_path, snapshot, monkeypatch):
    _, auth, _ = snapshot
    initialize(monkeypatch, snapshot, """
        CREATE TABLE wish_items(id INTEGER PRIMARY KEY, title TEXT, status TEXT, review_at TEXT);
        CREATE TABLE household_finances(id INTEGER PRIMARY KEY, entry_type TEXT, user_id TEXT);
        CREATE TABLE abo_subscriptions(id INTEGER PRIMARY KEY, name TEXT, aktiv INTEGER);
        INSERT INTO abo_subscriptions VALUES (1,'never-send',1);
    """, "mail,household,wishlist", True)
    with local_client(create_app(workspace=tmp_path)) as client:
        data = client.get(PATH, headers=auth).json()
        assert data["mail"] == {"state": "missing"}
        assert data["household"] == {"state": "unavailable"}
        assert data["wishlist"] == {"state": "measured", "total": 0, "review_due": 0}
        assert data["subscriptions"]["unverified"] == 1
        assert data["accounts"]["total"] == 2


@pytest.mark.parametrize("table,sql", [
    ("mail", "UPDATE financial_emails SET status='unknown' WHERE id=2;"),
    ("mail", "ALTER TABLE financial_emails ADD COLUMN profile_id TEXT;"),
    ("mail", "INSERT INTO financial_emails VALUES (8,'','neu','never-send');"),
    ("mail", "ALTER TABLE financial_emails RENAME TO old_mail;"
             "CREATE TABLE financial_emails(id INTEGER PRIMARY KEY, message_id TEXT, status TEXT);"
             "INSERT INTO financial_emails VALUES (1,'m','neu'),(2,'m','ignoriert');"),
    ("household", "INSERT INTO household_finances VALUES (3,'other','never-send');"),
    ("wishlist", "UPDATE wish_items SET review_at='2026-02-31' WHERE id=3;"),
    ("wishlist", "UPDATE wish_items SET status='custom' WHERE id=2;"),
    ("credits", "UPDATE credit_contracts SET active=88;"),
    ("subscriptions", "UPDATE abo_subscriptions SET aktiv=4;"),
    ("accounts", "UPDATE bank_accounts SET balance='???';"),
])
def test_one_broken_source_does_not_invent_zeroes(tmp_path, snapshot, monkeypatch, table, sql):
    _, auth, _ = snapshot
    initialize(monkeypatch, snapshot, SCHEMA + sql, "mail,household,wishlist", True)
    with local_client(create_app(workspace=tmp_path)) as client:
        data = client.get(PATH, headers=auth).json()
        assert data[table] == {"state": "unavailable"}
        assert all(data[k]["state"] == "measured" for k in data if k != table)

@pytest.mark.parametrize("value", ["\t", "\n", "\u00a0", "\t \r\n", "a\x00b", "a\u200bb", " m "])
def test_unusable_identifiers_cannot_hide_duplicate_mail(value):
    from mile201.life_finance import counts

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        db.execute("UPDATE financial_emails SET message_id=? WHERE id=2", (value,))
        assert counts(db, frozenset({"mail"}))["mail"] == {"state": "unavailable"}


@pytest.mark.parametrize("stamp,valid", [
    ("2024-01-01unbekannt", False), ("2024-01-01T27:65:00", False),
    ("2024-01-01 31:23:00", False), ("2024-01-012", False), ("2024-01-01T", False),
    ("2024-01-01T15:22:00+05:90", False), ("2024-01-01T15:22:00+24:00", False),
    ("2024-02-31T12:15:00Z", False), ("2024-01-01", True), ("2024-01-01T15:22", True),
    ("2024-01-01 15:22:30.022", True), ("2024-01-01T12:22:03-05:30", True),
    ("2024-01-01T12:22:03.550001Z", True),
])
def test_due_wishes_validate_the_entire_local_timestamp(stamp, valid):
    from mile201.life_finance import counts

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        db.execute("UPDATE wish_items SET review_at=? WHERE id=3", (stamp,))
        result = counts(db, frozenset({"wishlist"}))["wishlist"]
        if valid:
            assert result == {"state": "measured", "total": 3, "review_due": 2}
        else:
            assert result == {"state": "unavailable"}
