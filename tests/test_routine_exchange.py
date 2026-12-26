"""Synthetic device and routine-library exchange contracts."""
from types import SimpleNamespace

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app

PATH = "/api/routines/export"
ROW = {
    "exchange_id": "a" * 32, "name": "Wäsche", "description": "Fixture", "specific_day": None,
    "is_active": 1, "interval_type": "quartal", "interval_value": 1,
    "assigned_agent": "private", "last_completed_at": "private", "category": "private",
}


def _endpoint(client):
    caps = client.get("/api/gui/capabilities").json()
    return next(row for row in caps["endpoints"] if row["path"] == PATH)


def test_device_bundle_preserves_ids_and_omits_local_state(tmp_path, monkeypatch):
    rows = [ROW.copy(), {**ROW, "exchange_id": "b" * 32, "interval_type": "woechentlich", "is_active": 0}]

    class UpgradeNeeded(ValueError):
        pass

    class Library:
        def __init__(self, _path):
            pass

        def routines_for_exchange(self):
            if not rows:
                raise UpgradeNeeded
            return rows

    module = SimpleNamespace(Life=Library, ExchangeNotPrepared=UpgradeNeeded)
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda *_: module)
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get(PATH).status_code == 401
        client.headers.update(device_headers(client))
        endpoint = _endpoint(client)
        assert endpoint["available"] and endpoint["kind"] == "read" and endpoint["auth"] == "device-bearer"
        response = client.get(PATH)
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        assert 'filename="routinika-bundle-v1.json"' in response.headers["content-disposition"]
        assert "private" not in response.text
        bundle = response.json()
        assert bundle["schema"] == "routinika-bundle-v1" and bundle["exported_at"].endswith("+00:00")
        assert not any(bundle[k] for k in ("steps", "today", "history", "step_completions", "settings", "assets"))
        items = bundle["items"]
        assert [(r["title"], r["interval_type"], r["interval_value"], r["is_active"]) for r in items] == [
            ("Wäsche", "monatlich", 3, 1), ("Wäsche", "wöchentlich", 1, 0)]
        assert [r["id"] for r in items] == ["a" * 32, "b" * 32]
        rows[0]["name"] = "Changed"
        assert [r["id"] for r in client.get(PATH).json()["items"]] == ["a" * 32, "b" * 32]
        for patch in ({"specific_day": "31"}, {"interval_type": "unknown"}, {"interval_value": 122}):
            rows[0] = {**ROW, **patch}
            error = client.get(PATH)
            assert error.status_code == 422 and error.json()["detail"] == "routine_schedule_not_representable"
        rows[0] = {**ROW, "description": "x" * 5001}
        assert client.get(PATH).json()["detail"] == "routine_description_not_representable"
        rows.clear()
        response = client.get(PATH)
        assert response.status_code == 409 and response.json()["detail"] == "routine_exchange_not_prepared"


@pytest.mark.parametrize("old", [False, True])
def test_old_and_absent_libraries_do_not_advertise_bundle(tmp_path, monkeypatch, old):
    module = SimpleNamespace(Life=lambda _: object()) if old else None
    monkeypatch.setattr(AdapterRegistry, "get_loaded_module", lambda *_: module)
    with local_client(create_app(workspace=tmp_path)) as client:
        client.headers.update(device_headers(client))
        endpoint = _endpoint(client)
        assert not endpoint["available"]
        response = client.get(PATH)
        assert response.status_code == 503 and response.json()["detail"] == endpoint["reason_code"]
