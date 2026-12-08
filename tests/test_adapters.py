"""Unit tests for fail-safe optional ecosystem adapter probing."""

from __future__ import annotations

from pathlib import Path

from mile201.adapters import PUBLIC_ADAPTER_SPECS, AdapterRegistry, AdapterSpec, AdapterStatus, probe_adapters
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
