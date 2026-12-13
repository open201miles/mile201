"""Unit tests for fail-safe optional ecosystem adapter probing."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import mile201.adapters as adapters_module
from mile201.adapters import (
    PUBLIC_ADAPTER_SPECS,
    AdapterRegistry,
    AdapterSpec,
    AdapterStatus,
    probe_adapters,
)
from mile201.db import Mile201DB


def test_public_adapter_catalog_covers_eight_core_modules() -> None:
    expected = {
        "assistant-core",
        "201miles-chat",
        "usmc",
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
    expected = {
        "mile201": ("mile201", ("mile201",), ">=3.10", "required"),
        "ellmos-system-gui": (None, (), None, "required"),
        "201miles-chat": ("201miles-chat", ("miles201_chat",), ">=3.11", "required"),
        "ellmos-scheduler": ("ellmos-scheduler", ("ellmos_scheduler",), ">=3.10", "required"),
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
        "connectors": ("ellmos-connectors", ("connectors",), ">=3.8", "required"),
        "ocean-resources": ("ocean-resources", ("ocean_resources",), ">=3.11", "required"),
        "201miles-agent-bridge": (
            "201miles-agent-bridge", ("miles201_agent_bridge",), ">=3.10", "required",
        ),
        "ellmos-talk": ("ellmos-talk", ("ellmos_talk",), ">=3.10", "optional"),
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


def test_python_floor_reason_is_reported_for_marker_module(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapters_module, "_runtime_python_version", lambda: (3, 10), raising=False)
    status = AdapterRegistry(profile="marker").probe_one("201miles-chat")
    assert status.available is False
    assert status.reason == "requires_python_3_11"


def test_gui_marker_component_is_probed_as_verified_static_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    calls: list[tuple[Path | None, str | None]] = []

    def verified(root: Path | None, *, expected_manifest_sha256: str | None = None):
        calls.append((root, expected_manifest_sha256))
        return SimpleNamespace(source_commit="a" * 40, files={"index.html": b"ok"})

    monkeypatch.setattr(adapters_module, "verify_gui_dist", verified)
    status = AdapterRegistry(profile="marker", gui_dist_dir=tmp_path).probe_one("ellmos-system-gui")

    assert status.available is True
    assert status.import_name == ""
    assert calls == [
        (tmp_path, "0046a1e43e9aa81c952ec62cb055cea5724bf51d10d9e843053e3a32a99735e7")
    ]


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
    assert len(items) == 8
    for item in items:
        assert "module_id" in item
        assert "available" in item
        assert "state" in item
        assert "open201miles" in item["repo_url"]
