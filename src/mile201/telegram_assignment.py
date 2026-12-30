"""A local operator permits a device to choose one of its existing role revisions."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, Request

from mile201.blueprints import chat_slot_id
from mile201.db import _utc_now
from mile201.device_auth import request_device_id
from mile201.roles import installed_public_manifest
from mile201.telegram_receipt import MANAGED_SLOT, Settings, unique_fields

HEADER = "X-Mile201-Telegram-Binding"
_CHANGED = "telegram_assignment_changed"
_EMPTY = "0" * 32


def _settings(request, device):
    directory = os.environ.get("MILE201_TELEGRAM_DIRECTORY")
    if not directory or not Path(directory).is_absolute():
        return None
    try:
        settings = Settings.load(Path(directory))
    except (OSError, ValueError, TypeError, RecursionError):
        return None
    server = request.scope.get("server")
    if (server and settings.port == server[1] and settings.device_id == device
            and settings.slot == MANAGED_SLOT and settings.permissions == ("chat",)):
        return settings
    return None


def _source(library):
    if not library or not library.workspace or library.exported:
        return None
    from mile201.telegram_service import _provider

    try:
        revision, manifest = installed_public_manifest(library.workspace, "connectors")
        slots = manifest.get("interface_slots")
        version = manifest.get("version")
        if (not isinstance(slots, list) or not all(isinstance(item, dict) for item in slots)
                or not isinstance(version, str) or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)):
            return None
        slot, = [item for item in slots if item.get("id") == MANAGED_SLOT]
        if (slot.get("surface") != "connector" or slot.get("allow_unassigned") is not True
                or slot.get("supports_fallbacks") is not False or slot.get("preoccupied_on_install", False) is not False):
            return None
        _provider()  # A passive availability check. Never connect, create credentials or send here.
        return {"module_id": "connectors", "commit": revision, "version": version}
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        return None


def _key(device):
    return "telegram.assignment." + hashlib.sha256(device.encode()).hexdigest()


def _seconds(value):
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None and stamp.timestamp() >= 1:
            return int(stamp.timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return None


def _saved(conn, key):
    row = conn.execute("SELECT value_json,updated_at FROM kv_state WHERE key=?", (key,)).fetchone()
    if row is None:
        return _EMPTY, None, None
    try:
        data = json.loads(row[0], object_pairs_hook=unique_fields)
        generation, selected = data["generation"], data["selected"]
        if re.fullmatch("[0-9a-f]{32}", generation) and (
            selected is None or re.fullmatch("[0-9a-f]{64}", selected)
        ):
            return generation, selected, _seconds(row[1])
    except (KeyError, ValueError, TypeError, RecursionError):
        pass
    raise HTTPException(503, "telegram_assignment_unavailable")


def _candidates(store, conn, settings, source, choice_type, active):
    from mile201.gui_chat import model_reason
    from mile201.role_composition import source_reason

    # Exclude an old materialized role as soon as its blueprint changes.
    rows = conn.execute(
        """SELECT p.* FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
           WHERE b.device_id=? AND b.deleted=0 AND p.blueprint_version=b.version ORDER BY p.blueprint_id""",
        (settings.device_id,),
    ).fetchall()
    # Share a fresh verification only inside this decision. Each delivery check starts over.
    checked = None
    for profile in rows:
        number, version = profile["blueprint_id"], profile["blueprint_version"]
        try:
            revision = store.revision(conn, number, version)
            snapshot = store.execution_snapshot(conn, settings.device_id, number, version)
            if not snapshot.get("verified_module_role_source"):
                continue
            if checked is None:
                checked = store.library.current(verify=True)
            if source_reason(checked, snapshot):
                continue
            execution = snapshot["contractus"].get("execution", {})
            if model_reason(execution, snapshot["persona_prompt"], active.config, active.module):
                continue
        except HTTPException:
            continue
        choice = choice_type(
            module_id="connectors", module_commit=source["commit"], interface_id=MANAGED_SLOT,
            owner_id=settings.device_id, consent_digest=settings.binding, agent_id=f"system-blueprint-{number}",
            profile_version=profile["profile_version"], role_version=version, role_digest=revision["snapshot_sha256"],
        )
        yield choice, {
            "fingerprint": choice.fingerprint, "agent_id": choice.agent_id,
            "name": profile["display_name"] or snapshot["title"], "role_version": version,
            "profile_version": choice.profile_version, "chat_slot_id": chat_slot_id(snapshot),
        }


def _parse(updates):
    action = updates.get("action")
    fields = {"action", "expected_generation", "confirmed"}
    if action == "assign":
        fields.add("choice")
    if (action not in ("assign", "clear") or set(updates) != fields or updates["confirmed"] is not True
            or not isinstance(updates["expected_generation"], str)
            or not re.fullmatch("[0-9a-f]{32}", updates["expected_generation"])
            or (action == "assign" and (not isinstance(updates["choice"], str)
                or not re.fullmatch("[0-9a-f]{64}", updates["choice"])))):
        raise HTTPException(422, "telegram_confirmation_required")
    return action


def assignment(request: Request, updates: dict | None = None) -> dict | None:
    """Refresh the source and ownership. Only a confirmed, current generation can be replaced."""
    store = getattr(request.app.state, "blueprints", None)
    device = request_device_id(request)
    writing = updates is not None
    if not device or not store:
        if writing:
            raise HTTPException(403, "telegram_device_required")
        return None
    action = _parse(updates) if writing else None
    key = _key(device)
    settings = _settings(request, device)
    source = _source(store.library) if settings else None
    if source:
        try:
            from agents_heart import AssignmentDenied
            from agents_heart.interfaces import InterfaceChoice, resolve_interface_choice
        except ImportError:
            source = None
    with store.transaction(write=writing) as conn:
        generation, selected, assigned_at = _saved(conn, key)
        if settings is None and selected is None:
            if writing:
                raise HTTPException(403, "telegram_device_required")
            return None
        if not conn.execute("SELECT 1 FROM device_credentials WHERE id=? AND revoked_at IS NULL", (device,)).fetchone():
            raise HTTPException(403, "telegram_device_required")
        active = request.app.state.interface_chat.active
        model_ready = bool(active.config and active.module and not active.unavailable)
        candidates = (
            list(_candidates(store, conn, settings, source, InterfaceChoice, active)) if source and model_ready else []
        )
        if writing and updates["expected_generation"] != generation:
            raise HTTPException(409, _CHANGED)
        if action == "assign":
            selected = updates["choice"]
        elif action == "clear":
            selected = None
        confirmed = None
        if source and selected and (writing or assigned_at is not None):
            try:
                confirmed = resolve_interface_choice((item for item, _ in candidates), selected, confirmed=True)
            except AssignmentDenied:
                pass
        if action == "assign" and (not confirmed or settings != _settings(request, device)):
            raise HTTPException(409, _CHANGED)
        if writing:
            generation = uuid4().hex
            saved_at = _utc_now()
            assigned_at = _seconds(saved_at)
            conn.execute(
                """INSERT INTO kv_state (key,value_json,updated_at) VALUES (?,?,?)
                   ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at""",
                (key, json.dumps({"generation": generation, "selected": selected}), saved_at),
            )
        state = "assigned" if confirmed else "paused" if selected else "unassigned" if source else "unavailable"
        reason = None
        if not settings:
            reason = "permission"
        elif not source:
            reason = "source"
        elif not model_ready:
            reason = "model"
        elif not candidates or state == "paused":
            reason = "role"
        result = {
            "schema": "mile201.telegram-assignment.v1", "state": state, "reason": reason,
            "generation": generation, "source": source, "choices": [card for _, card in candidates],
            "selected": confirmed.fingerprint if confirmed else None,
        }
        if HEADER in request.headers:
            supplied = request.headers[HEADER]
            result["target_verified"] = bool(
                settings and supplied.isascii() and hmac.compare_digest(supplied, settings.binding)
            )
            if result["target_verified"] and confirmed:
                result["assigned_at"] = assigned_at
        return result


def confirm_chat(request: Request, slot: str, generation: str) -> None:
    current = assignment(request)
    if (not current or not current.get("target_verified") or current["state"] != "assigned"
            or generation != current["generation"]):
        raise HTTPException(409, _CHANGED)
    choice = next((item for item in current["choices"] if item["fingerprint"] == current["selected"]), None)
    if not choice or choice["chat_slot_id"] != slot:
        raise HTTPException(409, _CHANGED)

    # Reopen the read snapshot after all potentially slow Git and role checks. A concurrent
    # withdrawal, replacement or profile edit must also stop a call waiting for the model.
    device = request_device_id(request)
    settings = _settings(request, device)
    if not settings or not hmac.compare_digest(settings.binding, request.headers[HEADER]):
        raise HTTPException(409, _CHANGED)
    store = request.app.state.blueprints
    with store.transaction() as conn:
        if _saved(conn, _key(device)) != (generation, current["selected"], current["assigned_at"]):
            raise HTTPException(409, _CHANGED)
        profile = conn.execute(
            """SELECT 1 FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
               JOIN device_credentials d ON d.id=b.device_id
               WHERE d.id=? AND d.revoked_at IS NULL AND b.id=? AND b.deleted=0
               AND p.blueprint_version=b.version AND b.version=? AND p.profile_version=?""",
            (device, int(choice["agent_id"].removeprefix("system-blueprint-")),
             choice["role_version"], choice["profile_version"]),
        ).fetchone()
        if not profile:
            raise HTTPException(409, _CHANGED)
