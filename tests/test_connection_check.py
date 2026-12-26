from types import SimpleNamespace

import pytest
from test_app import device_headers, local_client

from mile201.app import create_app
from mile201.connection_check import PATH, build_connection_router


def test_local_checks_require_a_paired_device_and_a_single_choice(tmp_path, monkeypatch):
    with local_client(create_app(workspace=tmp_path)) as client:
        assert client.get(PATH + "?service=calendar").status_code == 401
        auth = device_headers(client)
        caps = client.get("/api/gui/capabilities", headers=auth).json()
        assert next(row for row in caps["endpoints"] if row["path"] == PATH) == {
            "method": "GET", "path": PATH, "kind": "read", "available": True, "auth": "device-bearer",
        }
        client.headers.update(auth)
        for query in ("", "service=invalid", "service=mail&service=calendar", "service=mail&token=private"):
            r = client.get(PATH + "?" + query)
            assert r.status_code == 400 and r.json() == {"detail": "choose_one_service"}
        store = client.app.state.db
        monkeypatch.setattr(client.app.state.adapters, "get_loaded_module", lambda *_: pytest.fail("module load"))
        store.upsert_module(module_id="connectors", status="available", detail={"token": "private"})
        for service, reason in [("telegram", "delivery_setup_blocked"), ("mail", "mail_provider_missing")]:
            r = client.get(PATH, params={"service": service})
            assert r.headers["cache-control"] == "no-store" and r.headers["x-gui-auth-mode"] == "device"
            assert r.json() == {"service": service, "scope": "local_capabilities", "reason": reason,
                                "account_verified": False}
        store.upsert_module(module_id="connectors", enabled=False, status="available")
        assert client.get(PATH + "?service=telegram").json()["reason"] == "messaging_module_missing"
        assert client.post(PATH).status_code == 405
        assert client.post("/api/device-auth/logout").status_code == 204
        assert client.get(PATH + "?service=mail").status_code == 401


def test_legacy_hosts_offer_no_device_check(tmp_path):
    with local_client(create_app(workspace=tmp_path, device_auth=False, auth_token="fictional")) as client:
        client.headers.update({"Authorization": "Bearer fictional"})
        assert client.get(PATH + "?service=mail").status_code == 404
        assert all(row["path"] != PATH for row in client.get("/api/gui/capabilities").json()["endpoints"])


def test_checks_do_not_open_calendar_or_load_tasks(monkeypatch):
    life = SimpleNamespace(reason_code="missing")
    scheduler = SimpleNamespace(module_reason="missing", routines=None)
    monkeypatch.setattr("mile201.connection_check.request_device_id", lambda _: "test")
    route = build_connection_router(lambda: pytest.fail("unselected service"), life, scheduler).routes[0]

    def reason(service):
        from starlette.datastructures import QueryParams
        return route.endpoint(SimpleNamespace(query_params=QueryParams(service=service)))["reason"]

    assert reason("calendar") == "calendar_module_missing"
    life.reason_code = None
    assert reason("calendar") == "internal_calendar_only"
    assert reason("briefing") == "scheduler_module_missing"
    scheduler.module_reason = None
    assert reason("briefing") == "schedule_execution_blocked"
    scheduler.routines = SimpleNamespace(failed=True)
    assert reason("briefing") == "schedule_execution_blocked"
    scheduler.routines.failed = False
    assert reason("briefing") == "briefing_template_available"
