import json

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app

BASE = "/api/governance"
SECRET = "/private/SECRET/rules.md"


@pytest.fixture(autouse=True)
def lock_folders(tmp_path, monkeypatch):
    """The folders to scan for locks. Never those of the computer that runs the tests."""
    monkeypatch.setenv("MILE201_LOCK_ROOTS", str(tmp_path / "lock_roots.json"))


def _rule(identifier, kind="rule", **fields):
    return {
        "id": identifier, "kind": kind, "title": f"Title of {identifier}", "summary": "SECRET summary", "scope": "global",
        "owner": "SECRET owner", "priority": 100, "precedence": 100, "version": "1", "privacy": "private",
        "source": {"uri": SECRET, "type": "file", "session": "SECRET session", "quote": "SECRET quote"},
        "hash": {"algorithm": "sha256", "value": "a" * 64}, "consumers": ["*"], "status": "active",
        "adoption": "adopted", **fields,
    }


@pytest.fixture
def registry(tmp_path, monkeypatch):
    library = pytest.importorskip("policy_registry")
    path = tmp_path / "rules" / "registry.json"
    monkeypatch.setenv("POLICY_REGISTRY_PATH", str(path))
    monkeypatch.delenv("POLICY_INTERACTION_MODE", raising=False)

    def write(*entries):
        library.PolicyRegistry(path).save({"entries": list(entries)})
        return path

    return write


@pytest.fixture
def client(tmp_path):
    with local_client(create_app(workspace=tmp_path / "ws", adapters=AdapterRegistry(profile="marker"))) as client:
        yield client


def _page(client):
    caps = client.get("/api/gui/capabilities").json()
    endpoint = next(item for item in caps["endpoints"] if item["path"] == f"{BASE}/policy-registry")
    return next(item for item in caps["pages"] if item["id"] == "rules"), endpoint["available"]


def test_without_the_module_the_page_stays_unconnected(tmp_path):
    with local_client(create_app(workspace=tmp_path, adapters=AdapterRegistry(specs=()))) as client:
        assert client.get(f"{BASE}/policy-registry").status_code == 401
        client.headers.update(device_headers(client))
        for path in ("policy-registry", "decisions", "policies", "effective-policy?scope=global"):
            answer = client.get(f"{BASE}/{path}")
            assert (answer.status_code, answer.json()) == (503, {"detail": "policy_provider_not_configured"})
        page, available = _page(client)
        assert page["status"] == "unavailable" and page["missing"] == ["policy_provider_not_configured"] and not available


def test_a_missing_or_broken_registry_is_not_an_empty_one(registry, client):
    client.headers.update(device_headers(client))
    assert client.get(f"{BASE}/policies").json() == {"detail": "policy_registry_missing"}
    status = client.get(f"{BASE}/status").json()
    assert (status["policies_availability"], status["policies_reason"]) == ("unavailable", "policy_registry_missing")
    path = registry()
    assert client.get(f"{BASE}/policies").json()["count"] == 0  # The file appeared while the host runs.
    assert _page(client) == ({"id": "rules", "path": "/governance/regeln", "status": "configured", "missing": []}, True)
    path.write_text("{", encoding="utf-8")
    answer = client.get(f"{BASE}/policies")
    assert (answer.status_code, answer.json()) == (503, {"detail": "policy_registry_read_failed"})


def test_rules_are_shown_without_paths_quotes_or_owners(registry, client):
    path = registry(_rule("r1"), _rule("p1", "policy", title="Naming"), _rule("d1", "decision"),
                    _rule("e1", "evidence", source={"uri": "https://example.org/SECRET"}))
    before = path.read_bytes()
    client.headers.update(device_headers(client))
    answers = {name: client.get(f"{BASE}/{name}") for name in ("policy-registry", "decisions", "policies", "status")}
    assert all(answer.status_code == 200 for answer in answers.values())
    assert not any("SECRET" in answer.text for answer in answers.values())
    ids = {name: {item["id"] for item in answers[name].json()[key]} for name, key in
           (("policy-registry", "entries"), ("decisions", "decisions"), ("policies", "policies"), ("status", "policies"))}
    assert ids == {"policy-registry": {"r1", "p1", "d1", "e1"}, "decisions": {"d1"}, "policies": {"r1", "p1"},
                   "status": {"r1", "p1"}}
    entries = {item["id"]: item for item in answers["policy-registry"].json()["entries"]}
    assert entries["r1"]["source"] == {"type": "local-pointer", "label": "r1"}
    assert entries["e1"]["source"]["type"] == "remote-pointer"
    assert (entries["r1"]["source_state"], entries["r1"]["source_verified"]) == ("unchecked", False)
    status = answers["status"].json()
    assert (status["availability"], status["lock_count"], status["active_locks"]) == ("unavailable", None, [])
    assert [item["id"] for item in client.get(f"{BASE}/policy-registry", params={"query": "naming"}).json()["entries"]] == ["p1"]
    assert client.get(f"{BASE}/policy-registry", params={"kind": "other"}).status_code == 422
    assert path.read_bytes() == before


def test_the_effective_rule_is_one_rule_or_an_open_conflict(registry, client):
    registry(_rule("low", priority=10), _rule("high", priority=200))
    client.headers.update(device_headers(client))
    effective = client.get(f"{BASE}/effective-policy", params={"scope": "global"}).json()["effective"]
    assert (effective["status"], effective["selected"]["id"]) == ("resolved", "high")
    assert effective["candidate_ids"] == ["high", "low"] and "SECRET" not in json.dumps(effective)
    registry(_rule("one"), _rule("two"))
    effective = client.get(f"{BASE}/effective-policy", params={"scope": "global"}).json()["effective"]
    assert (effective["status"], effective["selected"]) == ("conflict", None)
    assert client.get(f"{BASE}/effective-policy").status_code == 422


def test_a_change_while_reading_is_reported(registry, client, monkeypatch):
    path = registry(_rule("r1"))
    client.headers.update(device_headers(client))
    library = pytest.importorskip("policy_registry").PolicyRegistry
    search = library.search

    def search_and_change(self, *args, **kwargs):
        found = search(self, *args, **kwargs)
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return found

    monkeypatch.setattr(library, "search", search_and_change)
    answer = client.get(f"{BASE}/policies")
    assert (answer.status_code, answer.json()) == (409, {"detail": "policy_registry_changed_during_read"})
