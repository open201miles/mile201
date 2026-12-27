"""Unit tests for fail-safe optional ecosystem adapter probing."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

import mile201.adapters as adapters_module
from mile201 import __version__
from mile201.adapters import (
    PUBLIC_ADAPTER_SPECS,
    AdapterRegistry,
    AdapterSpec,
    AdapterStatus,
    probe_adapters,
)
from mile201.db import Mile201DB
from mile201.gui_dist import VerifiedGuiDist


def test_public_adapter_catalog_covers_the_runtime_modules() -> None:
    expected = {
        "assistant-core",
        "201miles-chat",
        "usmc",
        "llm-note",
        "lock-master",
        "ticket-master",
        "policy-registry",
        "201miles-scheduler",
        "connectors",
    }
    assert {spec.module_id for spec in PUBLIC_ADAPTER_SPECS} == expected


def test_marker_catalog_uses_pinned_distribution_import_and_python_names() -> None:
    marker_specs = adapters_module.MARKER_ADAPTER_SPECS
    specs = {spec.module_id: spec for spec in marker_specs}
    legacy = adapters_module._LEGACY_NAMESPACE
    expected = {
        "mile201": ("mile201", ("mile201",), ">=3.10", "required"),
        f"{legacy}-system-gui": (None, (), None, "required"),
        "201miles-chat": ("201miles-chat", ("miles201_chat",), ">=3.11", "required"),
        f"{legacy}-scheduler": (f"{legacy}-scheduler", (f"{legacy}_scheduler",), ">=3.10", "required"),
        "assistant-core": ("assistant-core", ("assistant_core",), ">=3.10", "required"),
        "task-master": ("taskplan", ("taskplan",), ">=3.10", "required"),
        "USMC": ("usmc", ("usmc",), ">=3.10", "required"),
        "GARDENER": (
            "gardener-os",
            ("gardener", "i18n", "seed", "sources", "search_gui", "sleep_union", "gardener_locales"),
            ">=3.10",
            "required",
        ),
        "policy-registry": ("policy-registry", ("policy_registry",), ">=3.10", "required"),
        "lock-master": (
            "lock-master",
            (
                "bulk_lock", "lock_create", "lock_scan", "lock_status", "lock_utils", "permissions",
                "prune_stale_locks", "team_lock", "_lock_master_team",
            ),
            ">=3.10",
            "required",
        ),
        "connectors": (f"{legacy}-connectors", ("connectors",), ">=3.8", "required"),
        "ocean-resources": ("ocean-resources", ("ocean_resources",), ">=3.11", "required"),
        "201miles-agent-bridge": (
            "201miles-agent-bridge", ("miles201_agent_bridge",), ">=3.10", "required",
        ),
        f"{legacy}-talk": (f"{legacy}-talk", (f"{legacy}_talk",), ">=3.10", "optional"),
        "llm-note": ("llm-note", ("llm_note",), ">=3.10", "optional"),
        f"{legacy}-tray": (f"{legacy}-tray", (f"{legacy}_tray",), ">=3.11", "optional"),
        "agents-heart": ("agents-heart", ("agents_heart",), ">=3.11", "optional"),
        "clutch": ("clutch-router", ("clutch",), ">=3.10", "optional"),
    }

    assert set(specs) == set(expected)
    assert len([spec for spec in specs.values() if spec.requirement == "required"]) == 13
    assert "ticket-master" not in specs
    for module_id, (distribution, imports, requires_python, requirement) in expected.items():
        spec = specs[module_id]
        assert spec.dist_candidates == (() if distribution is None else (distribution,))
        assert spec.import_candidates == imports
        assert spec.requires_python == requires_python
        assert spec.requirement == requirement


def test_marker_readiness_requires_every_required_module_but_ignores_non_marker_modules() -> None:
    registry = AdapterRegistry(profile="marker")
    availability = {
        spec.module_id: True for spec in adapters_module.MARKER_ADAPTER_SPECS if spec.requirement == "required"
    }
    availability["ticket-master"] = False

    ready = registry.composition_summary(availability)
    assert ready["all_required_available"] is True
    assert ready["missing_required"] == []

    availability["ocean-resources"] = False
    missing = registry.composition_summary(availability)
    assert missing["all_required_available"] is False
    assert missing["missing_required"] == ["ocean-resources"]


def test_unknown_profile_is_rejected_closed() -> None:
    with pytest.raises(ValueError, match="unknown_profile"):
        AdapterRegistry(profile="future-tier")


def test_cli_rejects_unknown_profile_closed(capsys: pytest.CaptureFixture[str]) -> None:
    from mile201.cli import build_parser

    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(["serve", "--profile", "future-tier"])
    assert raised.value.code == 2
    assert "marker" in capsys.readouterr().err


@pytest.mark.parametrize("module_id", ["agents-heart", f"{adapters_module._LEGACY_NAMESPACE}-tray"])
@pytest.mark.parametrize("installed", [False, True])
def test_optional_profile_module_on_older_python(monkeypatch, module_id, installed) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 10))
    monkeypatch.setattr(
        adapters_module, "_discover_distribution",
        lambda spec: (spec.dist_candidates[0], object()) if installed else None,
    )
    registry = AdapterRegistry(profile="marker")
    status = registry.probe_one(module_id)
    assert not status.available
    assert status.reason == ("requires_python_3_11" if installed else "optional_module_not_installed")
    modules, _ = registry.module_api_snapshot([
        {"id": module_id, "status": status.state, "detail": {"reason": status.reason}},
    ])
    assert [row["id"] for row in modules] == ([module_id] if installed else [])


def test_python_floor_reason_is_reported_for_marker_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 10), raising=False)
    status = AdapterRegistry(profile="marker").probe_one("201miles-chat")
    assert status.available is False
    assert status.reason == "requires_python_3_11"


@pytest.mark.parametrize("profile", ["", "MARKER", "../marker"])
def test_invalid_profiles_are_rejected_closed(profile: str) -> None:
    with pytest.raises(ValueError, match="unknown_profile"):
        AdapterRegistry(profile=profile)


@pytest.mark.parametrize(
    ("module_id", "foreign_import"),
    [("GARDENER", "i18n"), ("lock-master", "permissions"), ("connectors", "connectors")],
)
def test_foreign_same_named_import_does_not_make_module_available(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    module_id: str,
    foreign_import: str,
) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))

    def missing_distribution(name: str):
        raise adapters_module.importlib_metadata.PackageNotFoundError(name)

    foreign = SimpleNamespace(origin=str(tmp_path / foreign_import / "__init__.py"), submodule_search_locations=None)
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", missing_distribution)
    monkeypatch.setattr(
        adapters_module.importlib.util,
        "find_spec",
        lambda name: foreign if name == foreign_import else None,
    )

    status = AdapterRegistry(profile="marker").probe_one(module_id)

    assert status.available is False
    assert status.state == "unavailable"
    assert status.reason == "optional_module_not_installed"


def test_distribution_without_importable_module_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    dist = SimpleNamespace(
        metadata={"Name": "gardener-os"},
        version="1.0",
        files=[],
        read_text=lambda _name: None,
    )
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: None)

    status = AdapterRegistry(profile="marker").probe_one("GARDENER")

    assert status.available is False
    assert status.state == "unavailable"
    assert status.reason == "installed_but_not_importable"


@pytest.mark.parametrize(
    ("source", "reason"),
    [
        ("", None),
        ("raise ImportError('part of the package is missing')", "import_failed:ImportError"),
        ("raise SystemExit(2)", "import_failed:SystemExit"),
    ],
)
def test_import_must_be_owned_by_the_matching_distribution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source: str,
    reason: str | None,
) -> None:
    root = tmp_path / "site-packages"
    module_file = root / "isolated_pkg" / "__init__.py"
    spec = AdapterSpec(
        module_id="isolated",
        role="Ownership fixture",
        repo_url="https://github.com/open201miles/isolated",
        capabilities=(),
        import_candidates=("isolated_pkg",),
        dist_candidates=("isolated-dist",),
    )
    dist = SimpleNamespace(
        metadata={"Name": "isolated-dist"},
        version="1.0",
        files=[Path("isolated_pkg/__init__.py")],
        read_text=lambda _name: "isolated_pkg\n",
        locate_file=lambda relative: root / Path(relative),
    )
    found = SimpleNamespace(origin=str(module_file), submodule_search_locations=[str(module_file.parent)])
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: found)

    module_file.parent.mkdir(parents=True)
    module_file.write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(root))
    monkeypatch.delitem(sys.modules, "isolated_pkg", raising=False)

    status = AdapterRegistry(specs=(spec,)).probe_one("isolated")
    sys.modules.pop("isolated_pkg", None)

    assert status.available is (reason is None)
    assert status.state == ("available" if reason is None else "degraded")
    assert status.reason == reason
    assert status.package_name == "isolated-dist"
    assert status.import_name == "isolated_pkg"


def _editable_install_fixture(tmp_path: Path, layout: str, import_name: str):
    project_root = tmp_path / layout
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir(parents=True)
    if layout == "src":
        source_root = project_root / "src"
        import_path = source_root / import_name / "__init__.py"
    else:
        source_root = project_root
        import_path = source_root / f"{import_name}.py"
    import_path.parent.mkdir(parents=True)
    import_path.write_text("VALUE = 'editable'\n", encoding="utf-8")

    dist_name = f"editable-{layout}-fixture"
    dist_info_name = f"{dist_name.replace('-', '_')}-1.0.dist-info"
    dist_info = site_packages / dist_info_name
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Name: {dist_name}\nVersion: 1.0\n", encoding="utf-8")
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": project_root.as_uri(), "dir_info": {"editable": True}}),
        encoding="utf-8",
    )
    pth_name = f"{dist_name.replace('-', '_')}.pth"
    (site_packages / pth_name).write_text(
        f"import __editable___{dist_name.replace('-', '_')}_finder; "
        f"__editable___{dist_name.replace('-', '_')}_finder.install()\n",
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        "\n".join(
            (
                f"{dist_info_name}/METADATA,,",
                f"{dist_info_name}/direct_url.json,,",
                f"{dist_info_name}/RECORD,,",
                f"{pth_name},,",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    spec = AdapterSpec(
        module_id=f"editable-{layout}",
        role="Editable install fixture",
        repo_url="https://github.com/open201miles/editable-fixture",
        capabilities=(),
        import_candidates=(import_name,),
        dist_candidates=(dist_name,),
    )
    distribution = adapters_module.importlib_metadata.PathDistribution(dist_info)
    return spec, distribution, source_root, import_path


@pytest.mark.parametrize(
    ("layout", "import_name"),
    (("src", "editable_src_package"), ("py-modules", "editable_py_module")),
)
def test_editable_distribution_owns_its_source_import(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    layout: str,
    import_name: str,
) -> None:
    spec, dist, source_root, _import_path = _editable_install_fixture(tmp_path, layout, import_name)
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    monkeypatch.syspath_prepend(str(source_root))

    status = AdapterRegistry(specs=(spec,)).probe_one(spec.module_id)

    assert status.available is True
    assert status.state == "available"
    assert status.import_name == import_name


def test_editable_distribution_owns_import_from_path_pth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spec, dist, source_root, _import_path = _editable_install_fixture(
        tmp_path, "src", "editable_path_pth_package"
    )
    pth_path = Path(dist.locate_file("editable_src_fixture.pth"))
    pth_path.write_text(f"{source_root}\n", encoding="utf-8")
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    monkeypatch.syspath_prepend(str(source_root))

    status = AdapterRegistry(specs=(spec,)).probe_one(spec.module_id)

    assert status.available is True
    assert status.import_name == spec.import_candidates[0]


def test_direct_url_broad_parent_does_not_own_import_outside_path_pth(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spec, dist, source_root, _import_path = _editable_install_fixture(
        tmp_path, "src", "editable_broad_root_package"
    )
    site_packages = Path(dist.locate_file("editable_src_fixture.pth")).parent
    pth_path = site_packages / "editable_src_fixture.pth"
    pth_path.write_text(f"{source_root}\n", encoding="utf-8")
    dist_info = site_packages / "editable_src_fixture-1.0.dist-info"
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": tmp_path.as_uri(), "dir_info": {"editable": True}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    monkeypatch.setattr(adapters_module.site, "getsitepackages", lambda: [str(site_packages)])
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    foreign = SimpleNamespace(
        origin=str(tmp_path / f"{spec.import_candidates[0]}.py"),
        submodule_search_locations=None,
    )
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: foreign)

    status = AdapterRegistry(specs=(spec,)).probe_one(spec.module_id)

    assert status.available is False
    assert status.reason == "installed_import_not_owned"


def test_editable_distribution_does_not_own_import_outside_its_source_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    spec, dist, _source_root, _import_path = _editable_install_fixture(
        tmp_path, "src", "editable_foreign_package"
    )
    foreign = tmp_path / "foreign" / "editable_foreign_package" / "__init__.py"
    found = SimpleNamespace(origin=str(foreign), submodule_search_locations=[str(foreign.parent)])
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: found)

    status = AdapterRegistry(specs=(spec,)).probe_one(spec.module_id)

    assert status.available is False
    assert status.state == "unavailable"
    assert status.reason == "installed_import_not_owned"


def test_talk_unowned_import_remains_optional_for_marker_readiness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    legacy = adapters_module._LEGACY_NAMESPACE
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))
    dist = SimpleNamespace(
        metadata={"Name": f"{legacy}-talk"},
        version="1.0",
        files=[],
        read_text=lambda _name: None,
    )
    foreign = SimpleNamespace(origin=str(tmp_path / "foreign" / f"{legacy}_talk.py"), submodule_search_locations=None)
    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", lambda _name: dist)
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: foreign)
    registry = AdapterRegistry(profile="marker")

    talk_id = f"{legacy}-talk"
    talk = registry.probe_one(talk_id)
    required_available = {
        spec.module_id: True for spec in registry.specs if spec.requirement == "required"
    }

    assert next(spec for spec in registry.specs if spec.module_id == talk_id).requirement == "optional"
    assert talk.available is False
    assert talk.state == "unavailable"
    assert talk.reason == "installed_import_not_owned"
    assert registry.composition_summary(required_available)["all_required_available"] is True


def test_python_floor_accepts_38_on_python_310(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 10))

    def missing_distribution(name: str):
        raise adapters_module.importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", missing_distribution)
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: None)
    spec = AdapterSpec(
        module_id="connectors-38",
        role="Python 3.8 compatible fixture",
        repo_url="https://github.com/open201miles/connectors-38",
        capabilities=(),
        import_candidates=("uninstalled_connectors_38",),
        dist_candidates=("uninstalled-connectors-38",),
        requires_python=">=3.8",
    )

    status = AdapterRegistry(specs=(spec,)).probe_one("connectors-38")

    assert status.available is False
    assert status.reason == "optional_module_not_installed"


def test_unsupported_python_requirement_fails_honestly() -> None:
    with pytest.raises(ValueError, match="unsupported_requires_python"):
        adapters_module._python_floor("~=3.10")


def test_talk_is_optional_when_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    talk_id = f"{adapters_module._LEGACY_NAMESPACE}-talk"
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 12))

    def missing_distribution(name: str):
        raise adapters_module.importlib_metadata.PackageNotFoundError(name)

    monkeypatch.setattr(adapters_module.importlib_metadata, "distribution", missing_distribution)
    monkeypatch.setattr(adapters_module.importlib.util, "find_spec", lambda _name: None)
    registry = AdapterRegistry(profile="marker")
    talk = registry.probe_one(talk_id)
    available_required = {
        spec.module_id: True for spec in registry.specs if spec.requirement == "required"
    }

    assert next(spec for spec in registry.specs if spec.module_id == talk_id).requirement == "optional"
    assert talk.available is False
    assert talk.state == "unavailable"
    assert talk.reason == "optional_module_not_installed"
    assert registry.composition_summary(available_required)["all_required_available"] is True


def test_gui_marker_component_is_probed_as_verified_static_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[tuple[Path | None, str | None]] = []

    def verified(root: Path | None, *, expected_manifest_sha256: str | None = None):
        calls.append((root, expected_manifest_sha256))
        return SimpleNamespace(source_commit="a" * 40, files={"index.html": b"ok"})

    monkeypatch.setattr(adapters_module, "verify_gui_dist", verified)
    status = AdapterRegistry(profile="marker", gui_dist_dir=tmp_path).probe_one(
        f"{adapters_module._LEGACY_NAMESPACE}-system-gui"
    )

    assert status.available is True
    assert status.import_name == ""
    assert calls == [
        (tmp_path, "f920e14bf4451051b40d5abf7ccd2b7de73440fcd8adb818b1c315edbe8bc6cb")
    ]


def test_gui_probe_uses_a_fresh_check_once_and_only_for_the_same_pinned_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[Path | None] = []

    def verified(root: Path | None, *, expected_manifest_sha256: str | None = None):
        calls.append(root)
        raise adapters_module.GuiDistError("gui_dist_manifest_pin_mismatch")

    monkeypatch.setattr(adapters_module, "verify_gui_dist", verified)
    registry = AdapterRegistry(profile="marker", gui_dist_dir=tmp_path)
    gui_id = f"{adapters_module._LEGACY_NAMESPACE}-system-gui"
    manifest = b"fixture"
    pinned = replace(registry._specs[gui_id], expected_manifest_sha256=sha256(manifest).hexdigest())
    registry._specs[gui_id] = pinned
    fresh = VerifiedGuiDist("a" * 40, {"index.html": b"ok"}, manifest, True)

    registry.reuse_verified_gui(tmp_path, fresh)
    assert registry.probe_one(gui_id).available is True and calls == []
    assert registry.probe_one(gui_id).available is False and calls == [tmp_path]  # Used once, then read again.

    registry.reuse_verified_gui(tmp_path / "other", fresh)
    assert registry.probe_one(gui_id).available is False
    registry.reuse_verified_gui(tmp_path, replace(fresh, manifest=b"changed"))
    assert registry.probe_one(gui_id).available is False
    assert calls == [tmp_path] * 3


def test_missing_and_broken_adapters_degrade_safely(tmp_path: Path) -> None:
    specs = (
        AdapterSpec(
            module_id="missing-mod",
            role="Not installed",
            repo_url="https://github.com/open201miles/missing-mod",
            capabilities=("missing.cap",),
            import_candidates=("definitely_missing_pkg_xyz_201",),
            dist_candidates=("definitely-missing-dist-xyz-201",),
        ),
        AdapterSpec(
            module_id="broken-mod",
            role="Broken probe",
            repo_url="https://github.com/open201miles/broken-mod",
            capabilities=("broken.cap",),
            import_candidates=("broken_pkg",),
            dist_candidates=("broken-pkg",),
        ),
    )

    def broken_probe(_spec: AdapterSpec) -> AdapterStatus:
        raise RuntimeError("boom during probe")

    registry = AdapterRegistry(specs=specs, custom_probes={"broken-mod": broken_probe})
    statuses = {s.module_id: s for s in registry.probe_all()}

    assert statuses["missing-mod"].available is False
    assert statuses["missing-mod"].state == "unavailable"
    assert statuses["missing-mod"].reason == "optional_module_not_installed"

    assert statuses["broken-mod"].available is False
    assert statuses["broken-mod"].state == "degraded"
    assert statuses["broken-mod"].reason == "probe_failed:RuntimeError"

    db = Mile201DB(tmp_path / "mile201.db")
    db.init()
    rows = registry.sync_to_db(db)
    assert len(rows) == 2
    assert all(row["enabled"] is False for row in rows)


def test_registry_persists_each_fresh_probe_set_in_one_transaction(tmp_path, monkeypatch):
    db = Mile201DB(tmp_path / "mile201.db")
    db.init()
    specs = tuple(replace(spec, requires_python=None) for spec in PUBLIC_ADAPTER_SPECS[:2])
    first, second = [spec.module_id for spec in specs]
    registry = AdapterRegistry(specs=specs)
    events = []
    connect = db._connect

    @contextmanager
    def traced():
        events.append("connect")
        with connect() as conn:
            conn.set_trace_callback(lambda sql: events.append(sql.split()[0]))
            yield conn

    def available(spec):
        events.append(spec.module_id)
        return AdapterStatus(spec.module_id, spec.role, spec.repo_url, True, "available",
                             capabilities=["read"], version="1.0")

    def broken(spec):
        events.append(spec.module_id)
        raise RuntimeError("private probe detail")

    monkeypatch.setattr(db, "_connect", traced)
    assert AdapterRegistry(specs=()).sync_to_db(db) == []
    assert events == []
    registry.register_probe(first, available)
    registry.register_probe(second, broken)
    rows = registry.sync_to_db(db)
    assert events[:3] == [first, second, "connect"]
    assert events.count("connect") == events.count("BEGIN") == events.count("COMMIT") == 1
    assert [row["id"] for row in rows] == [first, second]
    assert rows[0]["enabled"] and rows[0]["capabilities"] == ["read"]
    assert not rows[1]["enabled"] and rows[1]["status"] == "degraded"
    assert rows[1]["detail"]["reason"] == "probe_failed:RuntimeError"

    registry.register_probe(first, broken)
    registry.register_probe(second, available)
    with connect() as conn:
        conn.execute(f"""CREATE TRIGGER reject_update BEFORE UPDATE ON modules
                         WHEN NEW.id = '{second}' BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="fixture"):
        registry.sync_to_db(db)
    assert db.list_modules() == sorted(rows, key=lambda row: row["id"])
    with connect() as conn:
        conn.execute("DROP TRIGGER reject_update")
    updated = registry.sync_to_db(db)
    assert [row["status"] for row in updated] == ["degraded", "available"]
    assert db.list_modules() == sorted(updated, key=lambda row: row["id"])


def test_chat_turn_custom_handler_and_fallback() -> None:
    registry = AdapterRegistry()
    fallback = registry.run_chat_turn("Status check", session_id="s-fallback", mode="safe")
    assert fallback["ok"] is True
    assert fallback["degraded"] is True
    assert "s-fallback" in fallback["answer"]

    registry.set_chat_handler(lambda prompt, sid, backend, mode: {"ok": True, "answer": f"echo:{prompt}", "adapter": "mock"})
    live = registry.run_chat_turn("Hello", session_id="s-live", mode="full")
    assert live["ok"] is True
    assert live["degraded"] is False
    assert live["answer"] == "echo:Hello"
    assert live["adapter"] == "mock"

    def exploding_chat(*_args: object) -> dict[str, object]:
        raise ValueError("bad backend response")

    registry.set_chat_handler(exploding_chat)
    degraded = registry.run_chat_turn("Hello", session_id="s-err")
    assert degraded["ok"] is True
    assert degraded["degraded"] is True
    assert degraded["error"] == "ValueError"


def test_probe_adapters_returns_serializable_dicts() -> None:
    items = probe_adapters()
    assert len(items) == len(PUBLIC_ADAPTER_SPECS)
    for item in items:
        assert "module_id" in item
        assert "available" in item
        assert "state" in item
        owner = "13upto200" if item["module_id"] == "llm-note" else "open201miles"
        assert item["repo_url"].startswith(f"https://github.com/{owner}/")


def test_the_running_host_is_never_missing(monkeypatch):
    # A workspace starts the host from its own source folder, next to the installed package.
    monkeypatch.setattr(adapters_module, "_discover_distribution", lambda _spec: None)
    status = AdapterRegistry(profile="marker").probe_one("mile201")
    assert (status.available, status.reason, status.version) == (True, None, __version__)
