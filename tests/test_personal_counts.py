import sqlite3
from contextlib import closing

from test_app import device_headers, local_client

from mile201.app import create_app

URL = "/api/personal/counts"


def test_personal_counts(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_COUNTS_DEVICE_ID", raising=False)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        auth = device_headers(client)
        owner = client.get("/api/device-auth/me", headers=auth).json()["id"]
        assert client.get(URL, headers=auth).status_code == 404
    monkeypatch.setenv("MILE201_COUNTS_DEVICE_ID", owner)
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        snapshot = tmp_path / "state" / "persoenliches.db"
        assert client.get(URL).status_code == 401
        other = device_headers(client)
        assert client.get(URL, headers=other).status_code == 404
        for headers, visible in ((auth, True), (other, False)):
            caps = client.get("/api/gui/capabilities", headers=headers).json()
            assert any(row["path"] == URL for row in caps["endpoints"]) is visible
        assert client.get(URL, headers=auth).status_code == 503
        assert not snapshot.exists()
        with closing(sqlite3.connect(snapshot)) as db:
            db.executescript("""
                CREATE TABLE contacts(name TEXT);
                INSERT INTO contacts VALUES ('synthetic'), ('test');
                CREATE TABLE abo_subscriptions(id INTEGER);
                CREATE TABLE steuer_dokumente(id INTEGER);
                INSERT INTO steuer_dokumente VALUES (1);
            """)
        before = snapshot.read_bytes()
        response = client.get(URL, headers=auth)
        assert response.headers["cache-control"] == "no-store"
        assert response.json() == {"contacts": 2, "subscriptions": 0, "tax_documents": 1}
        assert client.post(URL, headers=auth).status_code == 405
        assert snapshot.read_bytes() == before
        snapshot.with_suffix(".db-wal").touch()
        assert client.get(URL, headers=auth).status_code == 503
