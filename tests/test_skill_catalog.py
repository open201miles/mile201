"""Paired, read-only discovery of the public registry bound to this installation."""

import hashlib
import json

import pytest
from test_app import device_headers, local_client
from test_module_actions import installer_config  # noqa: F401

from mile201.app import create_app
from mile201.module_actions import CONFIG_ENV
from mile201.roles import INSTALL_SCHEMA, REPORT_SCHEMA

URL = "/api/modules/skill-catalog"
REV = "1" * 40


def _entry(name="sample", status="active"):
    return {
        "id": f"skill:general:{name}", "name": name, "category": "general", "type": "skill",
        "status": status, "version": "1.0.5", "description": "Examples.", "languages": ["en", "de"],
        "path": "/hidden/path", "prompt": "not for the browser", "roles": [{"id": "untrusted"}],
        "localizations": [
            {"language": language, "title": title, "description": summary, "path": "hidden"}
            for language, title, summary in (
                ("de", "Büro", "Entwürfe prüfen"), ("en", "Office", "Check drafts"),
            )
        ],
    }


def _registry(*entries):
    return json.dumps({
        "summary": {"schema_version": "public-catalog-v1", "component_count": len(entries)},
        "components": entries, "secrets": "hidden",
    }).encode()


def _bind(root, raw, *, verify=True):
    registry = root / "skills/registry/components.json"
    registry.write_bytes(raw)
    pin = {
        "uri": f"repo://open201miles/skills@{REV}/registry/components.json",
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    source = {"skills_registry": pin}
    (root / "installer/architecture/marker.source-pins.v1.json").write_text(json.dumps(source))
    tx = {
        "schema": REPORT_SCHEMA, "apply": True, "verify": {"all_ok": verify}, "components": [],
        "source_pins": {**source, "status": "verified"},
    }
    receipt = {"schema": INSTALL_SCHEMA, "workspace": str(root), "plan": {"transaction": tx}}
    (root / "ocean.install.json").write_text(json.dumps(receipt), encoding="utf-8")
    return registry


@pytest.fixture
def catalog(tmp_path, installer_config):  # noqa: F811
    with local_client(create_app(db_path=tmp_path / "state/mile201.db")) as client:
        yield client, device_headers(client), tmp_path


def test_catalog_is_a_read_only_projection_for_the_paired_device(catalog):
    client, headers, root = catalog
    single = _entry("no-locale", "stable")
    single["localizations"] = []
    _bind(root, _registry(_entry(), _entry("test", "beta"), _entry("idea", "draft"), single))
    assert client.get(URL).status_code == 401
    cap = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
    assert [row for row in cap if row["path"] == URL] == [{
        "path": URL, "method": "GET", "available": True, "kind": "read", "auth": "device-bearer",
    }]
    response = client.get(URL, headers=headers)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    report = response.json()
    assert report["schema"] == "mile201.public-skills.v1" and report["revision"] == REV
    assert report["authority"] == "none" and report["count"] == len(report["entries"]) == 4
    first = report["entries"][0]
    assert set(first) == {"id", "name", "category", "type", "version", "status", "description", "translations"}
    assert first["translations"]["de"] == {"title": "Büro", "description": "Entwürfe prüfen"}
    assert report["entries"][-1]["translations"] == {}
    assert all(value not in response.text for value in ("hidden", "untrusted", "browser", str(root)))
    assert client.get(URL, params={"path": "elsewhere"}, headers=headers).status_code == 400
    assert client.post(URL, headers=headers).status_code == 405


def test_catalog_is_unavailable_without_module_configuration(tmp_path, monkeypatch):
    monkeypatch.delenv(CONFIG_ENV, raising=False)
    with local_client(create_app(workspace=tmp_path)) as client:
        headers = device_headers(client)
        assert client.get(URL, headers=headers).status_code == 503
        cap = client.get("/api/gui/capabilities", headers=headers).json()["endpoints"]
        assert next(row for row in cap if row["path"] == URL)["available"] is False


@pytest.mark.parametrize("defect", [
    "duplicate", "changed", "mismatched-id", "invalid-status", "missing", "incomplete", "count", "schema",
    "other-source", "translation", "control", "oversize", "duplicate-key", "failed-verification", "wrong-operator",
])
def test_bad_public_registry_does_not_authorize_an_entry_or_disclose_local_paths(catalog, defect):
    client, headers, root = catalog
    row = _entry()
    if defect == "mismatched-id":
        row["id"] = "skill:general:different"
    if defect == "invalid-status":
        row["status"] = "installed"
    if defect == "translation":
        row["localizations"].append(row["localizations"][0])
    if defect == "control":
        row["localizations"][0]["title"] = "not\u202eplain"
    entries = [row] * (2 if defect == "duplicate" else 1)
    raw = _registry(*entries)
    if defect == "incomplete":
        raw = b'{"components":[]}'
    if defect == "count":
        raw = raw.replace(b'"component_count": 1', b'"component_count": 0')
    if defect == "schema":
        raw = raw.replace(b"public-catalog-v1", b"private-catalog-v1")
    if defect == "oversize":
        raw += b" " * (4 * 1024 * 1024)
    if defect == "duplicate-key":
        raw = b'{"components": [],' + raw[1:]
    registry = _bind(root, raw, verify=defect != "failed-verification")
    if defect in ("missing", "changed", "other-source", "wrong-operator"):
        assert client.get(URL, headers=headers).status_code == 200
        if defect == "changed":
            registry.write_bytes(raw.replace(b"Office", b"Orange"))
        elif defect == "missing":
            registry.rename(registry.with_name("moved.json"))
        elif defect == "other-source":
            file = root / "ocean.install.json"
            file.write_bytes(file.read_bytes().replace(b"open201miles", b"another-org"))
        else:
            file = root / "installer/architecture/marker.source-pins.v1.json"
            file.write_bytes(file.read_bytes().replace(REV.encode(), b"2" * 40))
    response = client.get(URL, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "public_skill_catalog_unavailable"}


def test_empty_catalog_and_unavailable_are_distinct(catalog):
    client, headers, root = catalog
    _bind(root, _registry())
    response = client.get(URL, headers=headers)
    assert response.status_code == 200
    assert response.json()["entries"] == [] and response.json()["count"] == 0
