"""Device-confirmed calls to the local adaptive installer."""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from threading import Lock
from typing import Annotated, Any, Callable, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from mile201.device_auth import request_device_id
from mile201.skill_catalog import public_skill_catalog

CONFIG_ENV = "MILE201_MODULE_INSTALLER_CONFIG"
PREVIEW_TTL = 300
INSTALLER_TIMEOUT = 120
Action = Literal["install", "remove"]
CATALOG_STATES = ("absent", "installed", "pending", "blocked", "modified", "unmanaged")
CATALOG_ACTIONS = {"absent": ["install"], "installed": ["remove"]}
RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{prefix}{number}" for prefix in ("COM", "LPT") for number in range(1, 10)),
}


class ModuleRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    catalog_id: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=255)]

    @field_validator("catalog_id")
    @classmethod
    def safe_id(cls, value: str) -> str:
        # Match the installer's portable path rules, also excluding option-like IDs.
        if (
            value.startswith("-") or value.endswith((".", " "))
            or any(ord(char) < 32 or char in '<>:"|?*/\\' for char in value)
            or value.split(".", 1)[0].upper() in RESERVED_NAMES
        ):
            raise ValueError("Invalid catalog ID")
        return value


class ApplyRequest(ModuleRequest):
    preview_token: Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{43}$")]


@dataclass(frozen=True)
class Preview:
    device_id: str
    action: Action
    catalog_id: str
    commit: str
    expires_at: float


def _installer_command(workspace: Path | None) -> tuple[list[str] | None, str | None]:
    config_path = os.environ.get(CONFIG_ENV)
    if not config_path:
        return None, f"Set {CONFIG_ENV} to the local installer configuration file"
    if workspace is None or not workspace.is_dir():
        return None, "A mile201 workspace is required (serve --workspace)"
    try:
        config = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
        installer = Path(config["installer"]).expanduser()
        bundles = Path(config["bundles_root"]).expanduser()
        skills_registry = Path(config["skills_registry"])
        manifest = bundles / "marker" / "system.v1.json"
        catalog = bundles / "marker" / "modules.catalog.json"
        component_bindings = bundles / "marker" / "component-bindings.json"
        if (
            not installer.is_absolute() or installer.name != "ocean.py"
            or not bundles.is_absolute() or not skills_registry.is_absolute()
        ):
            raise ValueError("Invalid source paths")
        installer = installer.resolve(strict=True)
        source_pins = installer.parent / "architecture" / "marker.source-pins.v1.json"
        if not all(path.is_file() for path in (
            installer, manifest, catalog, component_bindings, source_pins, skills_registry,
        )):
            raise ValueError("Missing installer input files")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None, f"Invalid {CONFIG_ENV}: expected absolute installer, bundles_root and skills_registry paths with marker input files"
    return [
        sys.executable, str(installer), "module",
        "--workspace", str(workspace.resolve()),
        "--bundles-root", str(bundles),
        "--system-manifest", str(manifest),
        "--modules-catalog", str(catalog),
        "--component-bindings", str(component_bindings),
        "--source-pins", str(source_pins),
        "--skills-registry", str(skills_registry),
        "--json",
    ], None


def _run_installer(
    command: list[str], action: Action | Literal["list"], catalog_id: str | None = None,
    *, expected_commit: str | None = None,
) -> dict[str, Any]:
    args = [*command[:3], action]
    if catalog_id is not None:
        args.append(catalog_id)
    args.extend(command[3:])
    cwd = Path(command[1]).parent
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    stderr = ""
    try:
        if expected_commit is None:
            result = subprocess.run(
                args, cwd=cwd, stdin=subprocess.DEVNULL,
                capture_output=True, encoding="utf-8", timeout=INSTALLER_TIMEOUT,
                check=False, creationflags=creationflags,
            )
            stdout, returncode = result.stdout, result.returncode
            stderr = result.stderr
        else:
            args.extend(["--apply", "--expect-commit", expected_commit])
            # The child retains its output handle after a timeout and can finish
            # writing without a pipe reader or a background thread.
            with TemporaryFile() as output:
                process = subprocess.Popen(
                    args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output,
                    stderr=subprocess.DEVNULL, shell=False, creationflags=creationflags,
                )
                returncode = process.wait(timeout=INSTALLER_TIMEOUT)
                output.seek(0)
                stdout = output.read().decode("utf-8")
    except subprocess.TimeoutExpired as exc:
        if expected_commit is not None:
            raise HTTPException(504, {
                "code": "module_installer_timeout",
                "message": "The operation continues. Refresh module status to see the result.",
                "refresh_endpoint": "/api/modules/refresh",
            }) from exc
        raise HTTPException(504 if action == "list" else 500, "module_installer_timeout") from exc
    except UnicodeError as exc:
        code = "module_installer_response_invalid" if action == "list" else "module_installer_unavailable"
        raise HTTPException(500, code) from exc
    except OSError as exc:
        raise HTTPException(500, "module_installer_unavailable") from exc
    try:
        report = json.loads(stdout)
    except (ValueError, RecursionError):
        report = None
    if returncode:
        if action == "list":
            message = report.get("message") if isinstance(report, dict) else None
            if not isinstance(message, str):
                message = stderr.strip()
            raise HTTPException(
                422 if returncode in (2, 3) else 500,
                message or "module_installer_failed",
            )
        if returncode == 7:
            # A required placement or changed workspace can invalidate a previously valid preview.
            raise HTTPException(409 if expected_commit is not None else 422, "module_placement_protected")
        code = {2: 400, 3: 422, 6: 423, 10: 409}.get(returncode, 500)
        raise HTTPException(code, report if isinstance(report, dict) else "module_installer_failed")
    if action == "list":
        return _catalog_response(report)
    if not isinstance(report, dict) or report.get("module") != {"id": catalog_id} or report.get("action") != action:
        raise HTTPException(500, "module_installer_response_invalid")
    if expected_commit is not None:
        completed = "installed" if action == "install" else "removed"
        if (
            not str(report.get("schema", "")).endswith(".open-ocean.module-command.v1")
            or report.get("result") not in (completed, "noop")
            or report.get("pin") != {"kind": "git-commit", "value": expected_commit}
            or not all(isinstance(report.get(key), str) and report[key] for key in ("target", "receipt_path"))
        ):
            raise HTTPException(500, "module_installer_response_invalid")
    return report


def _catalog_response(report: Any) -> dict[str, Any]:
    invalid = HTTPException(500, "module_installer_response_invalid")
    if (
        not isinstance(report, dict)
        or not isinstance(report.get("schema"), str)
        or not report["schema"].endswith(".open-ocean.module-list.v1")
        or not isinstance(report.get("workspace"), str)
        or not isinstance(report.get("modules"), list)
    ):
        raise invalid

    modules: list[dict[str, Any]] = []
    response: dict[str, Any] = {"ok": True, "modules": modules}
    if "blocked" in report:
        blocked = report["blocked"]
        if (
            not isinstance(blocked, dict) or blocked.get("reason") != "workspace-locked"
            or not isinstance(blocked.get("message"), str)
        ):
            raise invalid
        response["blocked"] = {"reason": blocked["reason"], "message": blocked["message"]}

    for row in report["modules"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or row.get("state") not in CATALOG_STATES
            or not isinstance(row.get("target"), str)
        ):
            raise invalid
        pin = row.get("pin")
        if (
            not isinstance(pin, dict) or pin.get("kind") != "git-commit"
            or not isinstance(pin.get("value"), str)
            or not re.fullmatch(r"[0-9a-fA-F]{40}", pin["value"])
        ):
            raise invalid
        state = row["state"]
        module = {
            "catalog_id": row["id"], "state": state,
            "pin": {"kind": pin["kind"], "value": pin["value"]},
            "actions": [] if "blocked" in response else CATALOG_ACTIONS.get(state, []),
        }
        for field in ("name", "reason"):
            if field in row:
                if not isinstance(row[field], str):
                    raise invalid
                module[field] = row[field]
        modules.append(module)
    return response


def _commit(report: dict[str, Any]) -> str:
    pin = report.get("pin")
    if isinstance(pin, dict) and pin.get("kind") == "git-commit":
        value = pin.get("value")
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value):
            return value
    raise HTTPException(500, "module_installer_pin_invalid")


def build_module_actions_router(
    workspace: Path | None, require_auth: Callable[..., None], refresh: Callable[[], Any],
) -> tuple[APIRouter, bool]:
    router = APIRouter(prefix="/api/modules", dependencies=[Depends(require_auth)])
    command, unavailable = _installer_command(workspace)
    previews: dict[str, Preview] = {}
    preview_lock = Lock()

    def authorize_device(request: Request) -> str:
        device_id = request_device_id(request)
        if device_id is None:
            raise HTTPException(401, "device_credential_required")
        return device_id

    def authorize(request: Request) -> str:
        device_id = authorize_device(request)
        # The same local origin rule as device enrollment, after loopback middleware.
        origin = f"{request.url.scheme}://{request.headers['host']}"
        if request.headers.getlist("Origin") != [origin]:
            raise HTTPException(403, "module_action_origin_invalid")
        return device_id

    def preview(action: Action, body: ModuleRequest, request: Request) -> dict[str, Any]:
        device_id = authorize(request)
        if command is None:
            raise HTTPException(503, unavailable)
        report = _run_installer(command, action, body.catalog_id)
        if report.get("result") == "noop":
            return report
        commit = _commit(report)
        token = secrets.token_urlsafe(32)
        with preview_lock:
            now = time.monotonic()
            for key in [key for key, entry in previews.items() if entry.expires_at <= now]:
                del previews[key]
            if len(previews) >= 256:
                raise HTTPException(503, "module_preview_capacity_reached")
            previews[token] = Preview(device_id, action, body.catalog_id, commit, now + PREVIEW_TTL)
        return {**report, "preview_token": token}

    def apply(action: Action, body: ApplyRequest, request: Request) -> dict[str, Any]:
        device_id = authorize(request)
        if command is None:
            raise HTTPException(503, unavailable)
        with preview_lock:
            entry = previews.get(body.preview_token)
            if (
                entry is None or entry.expires_at <= time.monotonic()
                or (entry.device_id, entry.action, entry.catalog_id) != (device_id, action, body.catalog_id)
            ):
                raise HTTPException(409, "module_preview_invalid_or_expired")
            del previews[body.preview_token]
        report = _run_installer(command, action, body.catalog_id, expected_commit=entry.commit)
        refresh()
        return report

    @router.get("/skill-catalog")
    def skill_catalog(request: Request, response: Response) -> dict[str, Any]:
        authorize_device(request)
        if request.query_params:
            raise HTTPException(400, "unexpected_query")
        if command is None or workspace is None:
            raise HTTPException(503, "public_skill_catalog_unavailable")
        try:
            source = Path(command[command.index("--source-pins") + 1])
            registry = Path(command[command.index("--skills-registry") + 1])
            result = public_skill_catalog(workspace, source, registry)
        except (OSError, KeyError, ValueError, TypeError, RecursionError, OverflowError):
            raise HTTPException(503, "public_skill_catalog_unavailable") from None
        response.headers["Cache-Control"] = "no-store"
        return result

    @router.get("/catalog")
    def catalog(request: Request) -> dict[str, Any]:
        authorize_device(request)
        if command is None:
            raise HTTPException(503, unavailable)
        return _run_installer(command, "list")

    @router.post("/install/preview")
    def install_preview(body: ModuleRequest, request: Request) -> dict[str, Any]:
        return preview("install", body, request)

    @router.post("/install/apply")
    def install_apply(body: ApplyRequest, request: Request) -> dict[str, Any]:
        return apply("install", body, request)

    @router.post("/remove/preview")
    def remove_preview(body: ModuleRequest, request: Request) -> dict[str, Any]:
        return preview("remove", body, request)

    @router.post("/remove/apply")
    def remove_apply(body: ApplyRequest, request: Request) -> dict[str, Any]:
        return apply("remove", body, request)

    return router, command is not None
