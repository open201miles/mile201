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
        "schema": REPORT_SCHEMA, "apply": True, "verify": {"all_ok": verify},
        "components": [{"kind": "module", "ref": "module:mile201", "status": "resolved"}],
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

@pytest.mark.parametrize(("stage", "replace"), [
    ("pin", "receipt"), ("registry", "receipt"), ("registry", "pin"),
])
def test_mixed_generation_was_never_a_valid_installation(catalog, monkeypatch, stage, replace):
    from mile201 import skill_catalog

    client, headers, root = catalog
    files = {
        "registry": _bind(root, _registry(_entry())),
        "pin": root / "installer/architecture/marker.source-pins.v1.json",
        "receipt": root / "ocean.install.json",
    }
    incoming = files[stage]
    valid = incoming.read_bytes()
    incoming.write_bytes(b"{}")
    assert client.get(URL, headers=headers).status_code == 503
    read = skill_catalog._contents
    changed = False

    def during_update(path):
        nonlocal changed
        if not changed and path == incoming:
            changed = True
            files[replace].write_bytes(b"{}")
            incoming.write_bytes(valid)
        return read(path)

    monkeypatch.setattr(skill_catalog, "_contents", during_update)
    response = client.get(URL, headers=headers)
    assert changed
    assert response.status_code == 503
    assert response.json() == {"detail": "public_skill_catalog_unavailable"}
    assert client.get(URL, headers=headers).status_code == 503


@pytest.mark.parametrize("index", range(3), ids=["receipt", "pin", "registry"])
def test_inputs_are_rechecked_after_projection(catalog, monkeypatch, index):
    from mile201 import skill_catalog

    client, headers, root = catalog
    registry = _bind(root, _registry(_entry()))
    files = (root / "ocean.install.json", root / "installer/architecture/marker.source-pins.v1.json", registry)
    target = files[index]
    previous = target.read_bytes()
    project = skill_catalog._project

    def during_render(row):
        result = project(row)
        target.write_bytes(b"{}")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(skill_catalog, "_project", during_render)
        response = client.get(URL, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "public_skill_catalog_unavailable"}
    target.write_bytes(previous)
    assert client.get(URL, headers=headers).json()["count"] == 1

@pytest.mark.parametrize("components", [
    [], [None], [{}], [{"kind": "module", "ref": "skill:invalid"}],
    [{"kind": "module", "ref": "module: "}],
    [{"kind": "module", "ref": "module:host"}, {"kind": "module", "ref": "module:host"}],
    [{"kind": "module", "ref": "module:one", "detail": {"catalog_id": "other"}}],
    [{"kind": "module", "ref": "module:one", "detail": {"placement_id": "other"}}],
    [{"kind": "module", "ref": "module:one", "detail": {"binding": {"catalog_id": "other"}}}],
    [{"kind": "skill", "ref": "skill:example", "detail": {"placement_id": "other"}}],
    [{"kind": "unknown", "ref": "unknown:one"}], [{"kind": "module", "ref": "module:../wrong"}],
])
def test_receipt_requires_a_coherent_component_list(catalog, components):
    client, headers, root = catalog
    _bind(root, _registry(_entry()))
    receipt = root / "ocean.install.json"
    document = json.loads(receipt.read_bytes())
    document["plan"]["transaction"]["components"] = components
    receipt.write_text(json.dumps(document), encoding="utf-8")
    response = client.get(URL, headers=headers)
    assert response.status_code == 503
    assert response.json() == {"detail": "public_skill_catalog_unavailable"}


def test_explicit_alias_and_legacy_components_are_accepted(catalog):
    client, headers, root = catalog
    _bind(root, _registry())
    receipt = root / "ocean.install.json"
    document = json.loads(receipt.read_bytes())
    binding = {"placement_id": "alias", "catalog_id": "provider"}
    document["plan"]["transaction"]["components"] = [
        {"kind": "module", "ref": "module:mile201"},
        {"kind": "module", "ref": "module:alias", "detail": {"binding": binding}},
        {"kind": "skill", "ref": "skill:example"},
        {"kind": "access_surface", "ref": "access_surface:desktop"},
    ]
    receipt.write_text(json.dumps(document), encoding="utf-8")
    assert client.get(URL, headers=headers).json()["count"] == 0

@pytest.mark.parametrize("placement", [True, False])
@pytest.mark.parametrize("name", ["-alias", "a" * 256, "a" * 255, "normal"])
def test_receipt_identity_does_not_authorize_an_installer_argument(catalog, placement, name):
    from mile201.module_actions import ModuleRequest

    client, headers, root = catalog
    _bind(root, _registry(_entry()))
    receipt = root / "ocean.install.json"
    document = json.loads(receipt.read_bytes())
    alias, provider = (name, "provider") if placement else ("alias", name)
    binding = {"placement_id": alias, "catalog_id": provider}
    document["plan"]["transaction"]["components"] = [
        {"kind": "module", "ref": "module:" + alias, "detail": {"binding": binding}},
    ]
    receipt.write_text(json.dumps(document), encoding="utf-8")
    if name.startswith("-") or len(name) > 255:
        with pytest.raises(ValueError):
            ModuleRequest(catalog_id=name)
    else:
        assert ModuleRequest(catalog_id=name).catalog_id == name
    response = client.get(URL, headers=headers)
    assert response.status_code == 200 and response.json()["authority"] == "none"
