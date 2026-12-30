"""CLI for the mile201 local-first runtime host."""

from __future__ import annotations

import argparse
import json
import platform
import socket
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any, Sequence

from mile201.adapters import SUPPORTED_PROFILES, AdapterRegistry
from mile201.app import RUNTIME_VERSION, create_app, create_control_app
from mile201.db import DatabaseSchemaError, Mile201DB, default_db_path
from mile201.device_auth import LOOPBACK_HOSTS, PAIRING_TTL, DeviceAuthConfigError, create_pairing_code
from mile201.gui_chat import BACKENDS, GuiChatConfigError, configured_gui_chat
from mile201.gui_dist import GuiDistError, configured_gui_dist, verify_gui_dist
from mile201.roles import RoleLibrary, RoleUnavailable, export_roles, read_role_file


def _resolve_db(db_path: str | None, workspace: str | None) -> Mile201DB:
    ws = Path(workspace).expanduser().resolve() if workspace else None
    resolved = Path(db_path).expanduser().resolve() if db_path else default_db_path(ws)
    return Mile201DB(db_path=resolved, workspace=ws)


def _cmd_init(args: argparse.Namespace) -> int:
    db = _resolve_db(args.db, args.workspace)
    init_info = db.init()
    registry = AdapterRegistry()
    synced = registry.sync_to_db(db)
    payload = {
        "ok": True,
        "version": RUNTIME_VERSION,
        "db_path": init_info["db_path"],
        "schema_version": init_info["schema_version"],
        "journal_mode": init_info["journal_mode"],
        "adapters_probed": len(synced),
        "adapters_available": sum(1 for m in synced if m["status"] == "available"),
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"mile201 initialized: {payload['db_path']}")
        print(f"Schema v{payload['schema_version']} ({payload['journal_mode']} mode)")
        print(f"Adapters: {payload['adapters_available']}/{payload['adapters_probed']} available")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    db = _resolve_db(args.db, args.workspace)
    initialized = db.path.exists()
    if initialized:
        health = db.health_check()
        counts = db.counts()
        modules = db.list_modules()
        backend = db.get_kv("runtime.backend", "local")
        model = db.get_kv("runtime.model", "")
        mode = db.get_kv("runtime.mode", "safe")
    else:
        health = {"ok": False, "db_path": str(db.path), "journal_mode": "uninitialized", "schema_version": 0}
        counts = {"tasks": 0, "tasks_open": 0, "sessions": 0, "messages": 0, "modules": 0, "kv_keys": 0}
        modules = []
        backend = "local"
        model = ""
        mode = "safe"
    payload = {
        "ok": bool(health["ok"]),
        "initialized": initialized,
        "version": RUNTIME_VERSION,
        "db_path": str(db.path),
        "schema_version": health["schema_version"],
        "journal_mode": health["journal_mode"],
        "runtime": {"backend": backend, "model": model, "mode": mode},
        "counts": counts,
        "modules": [
            {"id": m["id"], "status": m["status"], "version": m["version"]}
            for m in modules
        ],
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        state = "ready" if initialized and health["ok"] else "not initialized (run 'mile201 init')"
        print(f"mile201 v{RUNTIME_VERSION} [{state}]")
        print(f"DB: {payload['db_path']} (schema v{payload['schema_version']}, {payload['journal_mode']})")
        print(f"Mode: {mode} | Backend: {backend} | Tasks: {counts['tasks']} | Sessions: {counts['sessions']}")
    return 0


def _check_gui_dist(gui_dist: str | None, manifest_sha256: str | None) -> dict[str, Any]:
    try:
        dist = verify_gui_dist(configured_gui_dist(gui_dist), expected_manifest_sha256=manifest_sha256)
    except GuiDistError as exc:
        return {"ok": False, "detail": str(exc), "integrity_verified": False}
    if dist is None:
        return {"ok": True, "detail": "optional static GUI dist not configured", "integrity_verified": False}
    return {
        "ok": True,
        "detail": (
            "configured GUI dist matches the supplied manifest pin"
            if dist.release_pin_verified
            else "configured GUI dist matches its manifest; no independent pin configured"
        ),
        "integrity_verified": True,
        "release_pin_verified": dist.release_pin_verified,
        "files_verified": len(dist.files),
        "source_commit": dist.source_commit,
    }


def _cmd_doctor(args: argparse.Namespace) -> int:
    db = _resolve_db(args.db, args.workspace)
    gui_check = _check_gui_dist(args.gui_dist, args.gui_manifest_sha256)
    checks: list[dict[str, Any]] = [{"name": "gui_dist", **gui_check}]

    py_ok = sys.version_info >= (3, 10)
    checks.append({
        "name": "python_version",
        "ok": py_ok,
        "detail": f"{platform.python_version()} (>=3.10 required)",
    })

    checks.append({
        "name": "sqlite3_runtime",
        "ok": True,
        "detail": f"SQLite {sqlite3.sqlite_version}",
    })

    try:
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        web_ok = True
        web_detail = "fastapi and uvicorn importable"
    except Exception as exc:
        web_ok = False
        web_detail = f"import error: {exc}"
    checks.append({"name": "web_stack", "ok": web_ok, "detail": web_detail})

    if gui_check["ok"]:
        db_parent_writable = False
        try:
            db.path.parent.mkdir(parents=True, exist_ok=True)
            probe_file = db.path.parent / ".mile201_write_probe"
            probe_file.write_text("ok", encoding="utf-8")
            probe_file.unlink()
            db_parent_writable = True
            db_dir_detail = f"writable ({db.path.parent})"
        except OSError as exc:
            db_dir_detail = f"not writable ({exc})"
        checks.append({"name": "state_directory", "ok": db_parent_writable, "detail": db_dir_detail})

        if db.path.exists():
            db_health = db.health_check()
            checks.append({
                "name": "database",
                "ok": bool(db_health["ok"]),
                "detail": f"schema v{db_health['schema_version']}, journal={db_health['journal_mode']}",
            })
        else:
            checks.append({
                "name": "database",
                "ok": True,
                "detail": "uninitialized (will be created on 'mile201 init' or 'serve')",
            })

    adapters = [item.to_dict() for item in AdapterRegistry().probe_all()]
    healthy = all(item["ok"] for item in checks)
    payload = {
        "ok": healthy,
        "version": RUNTIME_VERSION,
        "checks": checks,
        "adapters": adapters,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"mile201 doctor v{RUNTIME_VERSION} — {'PASS' if healthy else 'FAIL'}")
        for item in checks:
            mark = "PASS" if item["ok"] else "FAIL"
            print(f"  [{mark}] {item['name']}: {item['detail']}")
        avail = sum(1 for a in adapters if a["available"])
        print(f"  [INFO] adapters: {avail}/{len(adapters)} optional open201miles modules installed")
    return 0 if healthy else 1


def _cmd_export_roles(args: argparse.Namespace) -> int:
    try:
        print(export_roles(RoleLibrary(Path(args.workspace), tuple(args.role_module)), Path(args.output)))
    except (RoleUnavailable, OSError) as exc:
        print(f"mile201 export-roles: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    db = _resolve_db(args.db, args.workspace)
    gui_dist_dir = configured_gui_dist(args.gui_dist)
    adapters = AdapterRegistry(profile=args.profile, gui_dist_dir=gui_dist_dir)
    try:
        if args.host not in LOOPBACK_HOSTS:
            raise DeviceAuthConfigError("The runtime host must bind to an explicit loopback address")
        device_auth = not args.legacy_local_auth
        if device_auth and args.auth_token is not None:
            raise DeviceAuthConfigError("--auth-token requires --legacy-local-auth")
        chat_config = configured_gui_chat(args.gui_chat_base_url, args.gui_chat_model, args.gui_chat_backend)
        exported_roles = None
        if args.role_library or args.role_library_sha256:
            if not (args.role_library and args.role_library_sha256) or args.role_module:
                raise RoleUnavailable("--role-library needs --role-library-sha256 and excludes --role-module")
            exported_roles = read_role_file(args.role_library, args.role_library_sha256)
        main_app = create_app(
            db=db,
            gui_dist_dir=gui_dist_dir,
            gui_manifest_sha256=args.gui_manifest_sha256,
            gui_chat_config=chat_config,
            auth_token=args.auth_token,
            device_auth=device_auth,
            role_module_pins=tuple(args.role_module),
            exported_roles=exported_roles,
            adapters=adapters,
            include_control_routes=True,
        )
    except GuiDistError as exc:
        print(f"mile201 serve: GUI dist rejected ({exc})", file=sys.stderr)
        return 1
    except GuiChatConfigError as exc:
        print(f"mile201 serve: GUI chat configuration rejected ({exc})", file=sys.stderr)
        return 1
    except DeviceAuthConfigError as exc:
        print(f"mile201 serve: authentication configuration rejected ({exc})", file=sys.stderr)
        return 1
    except RoleUnavailable as exc:
        print(f"mile201 serve: role library rejected ({exc})", file=sys.stderr)
        return 1

    settings = dict(host=args.host, log_level=args.log_level, workers=1, proxy_headers=False, access_log=False)
    if not args.control_port or args.control_port == args.port:
        uvicorn.run(main_app, port=args.port, **settings)
        return 0

    control_app = create_control_app(db=db, auth_token=args.auth_token, device_auth=device_auth, adapters=adapters)
    main_server = uvicorn.Server(uvicorn.Config(main_app, port=args.port, **settings))
    control_ready = threading.Event()
    stopping = threading.Event()
    control_failed = threading.Event()

    class ControlServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            control_ready.set()

    control_server = ControlServer(uvicorn.Config(control_app, port=args.control_port, **settings))

    def run_control() -> None:
        try:
            control_server.run()
        finally:
            if not stopping.is_set():
                control_failed.set()
                main_server.should_exit = True
            control_ready.set()

    control_thread = threading.Thread(target=run_control, daemon=True, name="mile201-control-api")
    control_thread.start()
    try:
        # Uvicorn sets started only after binding the requested listener.
        if not control_ready.wait(timeout=10) or not control_server.started or control_failed.is_set():
            print(f"mile201 serve: control listener did not start on {args.host}:{args.control_port}", file=sys.stderr)
            return 1
        main_server.run()
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        control_server.should_exit = True
        control_thread.join(timeout=3.0)

    if control_failed.is_set():
        print(f"mile201 serve: control listener stopped on {args.host}:{args.control_port}", file=sys.stderr)
        return 1
    return 0 if main_server.started else 1


def _cmd_devices(args: argparse.Namespace) -> int:
    if args.device_command == "pair" and not sys.stdout.isatty():
        print("mile201 devices pair: run this command in an interactive terminal", file=sys.stderr)
        return 1
    db = _resolve_db(args.db, args.workspace)
    if not db.path.is_file():
        print("mile201 devices: start the runtime or initialize its workspace database first", file=sys.stderr)
        return 1
    try:
        db.init()
        if args.device_command == "pair":
            code = create_pairing_code(db)
            print(f"One-time device code (valid for {PAIRING_TTL // 60} minutes): {code}")
            print("Enter this code on the running host's /token-dashboard page.")
        elif args.device_command == "list":
            print(json.dumps({"devices": db.list_devices()}, ensure_ascii=False))
        elif not db.revoke_device(args.device_id):
            print("mile201 devices revoke: active device not found", file=sys.stderr)
            return 1
        else:
            print("Device revoked.")
    except (sqlite3.Error, OSError):
        print("mile201 devices: workspace database unavailable", file=sys.stderr)
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mile201",
        description="mile201 — slim local-first runtime host CLI",
    )
    parser.add_argument("--version", action="version", version=f"mile201 {RUNTIME_VERSION}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize mile201.db and probe optional ecosystem adapters")
    p_init.add_argument("--workspace", default=None, help="Workspace directory for state/mile201.db")
    p_init.add_argument("--db", default=None, help="Explicit path to mile201.db")
    p_init.add_argument("--json", action="store_true", help="Output JSON")
    p_init.set_defaults(func=_cmd_init)

    p_status = sub.add_parser("status", help="Show database, runtime state, and adapter summary")
    p_status.add_argument("--workspace", default=None, help="Workspace directory")
    p_status.add_argument("--db", default=None, help="Explicit path to mile201.db")
    p_status.add_argument("--json", action="store_true", help="Output JSON")
    p_status.set_defaults(func=_cmd_status)

    p_doctor = sub.add_parser("doctor", help="Run local runtime and optional adapter diagnostics")
    p_doctor.add_argument("--workspace", default=None, help="Workspace directory")
    p_doctor.add_argument("--db", default=None, help="Explicit path to mile201.db")
    p_doctor.add_argument("--gui-dist", default=None, help="Verify an official GUI dist directory (or MILE201_GUI_DIST)")
    p_doctor.add_argument("--json", action="store_true", help="Output JSON")
    p_doctor.set_defaults(func=_cmd_doctor)

    p_serve = sub.add_parser("serve", help="Run the mile201 FastAPI host (:8000) and control API (:8081)")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8000, help="Main HTTP port (default: 8000)")
    p_serve.add_argument(
        "--control-port",
        type=int,
        default=8081,
        help="Optional secondary control port for tray compatibility (default: 8081, 0 to disable)",
    )
    p_serve.add_argument("--workspace", default=None, help="Workspace directory")
    p_serve.add_argument("--db", default=None, help="Explicit path to mile201.db")
    p_serve.add_argument("--gui-dist", default=None, help="Serve an optional official GUI dist after verification")
    p_serve.add_argument(
        "--profile",
        choices=SUPPORTED_PROFILES,
        default=None,
        help="Expected installed composition (omit to use the legacy adapter catalog)",
    )
    p_serve.add_argument("--gui-chat-base-url", help="Local model API /v1 URL (or MILE201_GUI_CHAT_BASE_URL)")
    p_serve.add_argument("--gui-chat-model", help="Explicit model for local GUI chat (or MILE201_GUI_CHAT_MODEL)")
    p_serve.add_argument("--gui-chat-backend", choices=BACKENDS,
                         help="Local provider name in the role editor (or MILE201_GUI_CHAT_BACKEND, default: ollama)")
    p_serve.add_argument("--role-module", action="append", default=[], metavar="MODULE_ID=COMMIT",
                         help="Read roles from workspace/modules/MODULE_ID at this exact commit instead of the "
                              "installed module list (repeatable)")
    p_serve.add_argument("--role-library", metavar="FILE",
                         help="Read roles from a file written by export-roles instead of module checkouts")
    p_serve.add_argument("--role-library-sha256", metavar="SHA256", help="Expected SHA-256 of the --role-library file")
    p_serve.add_argument("--legacy-local-auth", action="store_true", help="Use a shared Bearer token for API-only clients")
    p_serve.add_argument("--auth-token", default=None, help="Legacy local token (prefer MILE201_AUTH_TOKEN)")
    p_serve.add_argument("--log-level", default="info", help="Uvicorn log level")
    p_serve.set_defaults(func=_cmd_serve)

    p_export = sub.add_parser("export-roles", help="Write the module roles to one file and print its SHA-256")
    p_export.add_argument("--workspace", required=True, help="Workspace directory with the module checkouts")
    p_export.add_argument("--role-module", action="append", default=[], metavar="MODULE_ID=COMMIT",
                          help="Module and exact commit instead of the installed module list (repeatable)")
    p_export.add_argument("--output", required=True, metavar="FILE", help="File to write")
    p_export.set_defaults(func=_cmd_export_roles)

    from mile201.telegram_service import add_commands

    add_commands(sub)

    p_devices = sub.add_parser("devices", help="Authorize and revoke devices in the local workspace")
    device_commands = p_devices.add_subparsers(dest="device_command", required=True)
    for action, help_text in (
        ("pair", "Generate a one-time registration code on the local terminal"),
        ("list", "List device identities and revocation state"),
        ("revoke", "Revoke a device by ID"),
    ):
        command = device_commands.add_parser(action, help=help_text)
        command.add_argument("--workspace", default=None, help="Workspace directory")
        command.add_argument("--db", default=None, help="Explicit path to mile201.db")
        if action == "revoke":
            command.add_argument("device_id")
        command.set_defaults(func=_cmd_devices)

    for command in (p_doctor, p_serve):
        command.add_argument(
            "--gui-manifest-sha256",
            help="Expected SHA-256 of dist-manifest.json (or MILE201_GUI_MANIFEST_SHA256), not the ZIP digest",
        )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except DatabaseSchemaError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
