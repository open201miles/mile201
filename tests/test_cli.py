"""CLI tests for mile201 commands (init, status, doctor, --version)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import pytest
import uvicorn
from test_app import device_headers, local_client

from mile201.adapters import PUBLIC_ADAPTER_SPECS
from mile201.cli import main
from mile201.gui_dist import DIST_SCHEMA


def test_cli_init_status_and_doctor_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db_file = tmp_path / "state" / "mile201.db"

    rc_before = main(["status", "--db", str(db_file), "--json"])
    assert rc_before == 0
    before = json.loads(capsys.readouterr().out)
    assert before["initialized"] is False

    rc_init = main(["init", "--db", str(db_file), "--json"])
    assert rc_init == 0
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["ok"] is True
    assert init_out["journal_mode"] == "wal"
    assert init_out["adapters_probed"] == len(PUBLIC_ADAPTER_SPECS)

    rc_status = main(["status", "--db", str(db_file), "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["initialized"] is True
    assert status_out["ok"] is True
    assert len(status_out["modules"]) == len(PUBLIC_ADAPTER_SPECS)

    rc_doctor = main(["doctor", "--db", str(db_file), "--json"])
    assert rc_doctor == 0
    doctor_out = json.loads(capsys.readouterr().out)
    assert doctor_out["ok"] is True
    assert any(c["name"] == "database" and c["ok"] for c in doctor_out["checks"])


def test_cli_doctor_fails_when_gui_dist_missing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["doctor", "--workspace", str(tmp_path), "--gui-dist", str(tmp_path / "missing-dist"), "--json"])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False


def test_cli_refuses_configured_unverified_gui_before_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_bytes(b"unverified")
    db_file = tmp_path / "mile201.db"
    monkeypatch.setenv("MILE201_GUI_DIST", str(dist))

    def reject_start(*args, **kwargs):
        pytest.fail("No listener may start before GUI verification passes")

    monkeypatch.setattr(uvicorn, "run", reject_start)
    monkeypatch.setattr(uvicorn, "Server", reject_start)
    assert main(["doctor", "--db", str(db_file), "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    gui = next(check for check in result["checks"] if check["name"] == "gui_dist")
    assert gui["ok"] is False and gui["detail"] == "gui_dist_manifest_missing"
    assert main(["serve", "--db", str(db_file)]) == 1
    assert "gui_dist_manifest_missing" in capsys.readouterr().err
    assert not db_file.exists()


def test_cli_api_only_mode_needs_no_gui_dist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MILE201_GUI_DIST", raising=False)
    monkeypatch.delenv("MILE201_GUI_MANIFEST_SHA256", raising=False)
    served = []

    def observe_app(app, **kwargs):
        served.append(app)

    monkeypatch.setattr(uvicorn, "run", observe_app)
    assert main(["serve", "--workspace", str(tmp_path), "--control-port", "0"]) == 0
    assert len(served) == 1
    client = local_client(served[0])
    assert client.get("/health").status_code == 200
    state = client.get("/api/gui/capabilities", headers=device_headers(client)).json()
    assert state["gui"]["status"] == "unavailable"
    assert state["gui"]["integrity_verified"] is False
    assert state["kit"]["served"] is False


def test_cli_manifest_pin_applies_to_doctor_and_serve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    page = b"<html>verified</html>"
    (dist / "index.html").write_bytes(page)
    manifest = json.dumps({
        "schema": DIST_SCHEMA,
        "source_commit": "a" * 40,
        "files": {"index.html": sha256(page).hexdigest()},
    }).encode("utf-8")
    (dist / "dist-manifest.json").write_bytes(manifest)
    monkeypatch.setenv("MILE201_GUI_MANIFEST_SHA256", "0" * 64)
    db_file = tmp_path / "state" / "mile201.db"
    common = ["--db", str(db_file), "--gui-dist", str(dist)]
    pin_flag = ["--gui-manifest-sha256", sha256(manifest).hexdigest()]
    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.append(app))

    assert main(["doctor", *common, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert any(check["detail"] == "gui_dist_manifest_pin_mismatch" for check in result["checks"])
    assert main(["serve", *common, "--control-port", "0"]) == 1
    assert not started
    assert not db_file.parent.exists()

    assert main(["doctor", *common, *pin_flag, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    gui = next(check for check in result["checks"] if check["name"] == "gui_dist")
    assert gui["release_pin_verified"] is True
    assert main(["serve", *common, *pin_flag, "--control-port", "0", "--legacy-local-auth",
                 "--auth-token", "legacy-only"]) == 1
    assert not started
    assert main(["serve", *common, *pin_flag, "--control-port", "0"]) == 0
    with local_client(started[0]) as client:
        assert client.get("/").content == page
        assert client.get("/api/gui/capabilities", headers=device_headers(client)).json()["gui"]["release_pin_verified"] is True


def test_cli_pin_without_dist_is_rejected_before_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("MILE201_GUI_DIST", raising=False)
    db_file = tmp_path / "mile201.db"

    def reject_start(*args, **kwargs):
        pytest.fail("A missing GUI distribution must block either listener")

    monkeypatch.setattr(uvicorn, "run", reject_start)
    monkeypatch.setattr(uvicorn, "Server", reject_start)
    assert main(["serve", "--db", str(db_file), "--gui-manifest-sha256", "a" * 64]) == 1
    assert "gui_dist_manifest_pin_without_dist" in capsys.readouterr().err
    assert not db_file.exists()


def test_python_module_entrypoint_version() -> None:
    root = Path(__file__).resolve().parent.parent
    env = dict(os.environ)
    src_path = str(root / "src")
    env["PYTHONPATH"] = f"{src_path}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    proc = subprocess.run(
        [sys.executable, "-m", "mile201", "--version"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0
    assert "mile201" in proc.stdout


def test_serve_aborts_when_its_control_port_cannot_bind(tmp_path: Path) -> None:
    src = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "PYTHONPATH": str(src)}
    with socket.socket() as blocked:
        if sys.platform == "win32":
            blocked.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        blocked.bind(("127.0.0.1", 0))
        blocked.listen()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "mile201", "serve", "--workspace", str(tmp_path),
             "--host", "127.0.0.1", "--port", "0", "--control-port", str(blocked.getsockname()[1])],
            capture_output=True, text=True, env=env, timeout=20,
        )

    assert result.returncode == 1
    assert "control listener did not start" in result.stderr
