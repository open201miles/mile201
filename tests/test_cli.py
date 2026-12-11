"""CLI tests for mile201 commands (init, status, doctor, --version)."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from mile201.cli import main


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
    assert init_out["adapters_probed"] == 8

    rc_status = main(["status", "--db", str(db_file), "--json"])
    assert rc_status == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["initialized"] is True
    assert status_out["ok"] is True
    assert len(status_out["modules"]) == 8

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
