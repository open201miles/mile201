"""Device-owned, versioned role drafts for the shared Blueprint Studio."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from difflib import unified_diff
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from starlette.concurrency import run_in_threadpool

from mile201.db import Mile201DB, _utc_now
from mile201.device_auth import request_device_id
from mile201.role_composition import bind, preview_choices, proof, source_reason
from mile201.roles import MAX_PROMPT_BYTES, RoleLibrary

REVISION_SCHEMA = "bach.blueprint-revisions.v1"
NAME = re.compile(r"[a-z0-9._-]{1,80}")
ROLE_SLOT = re.compile(r"module-role-([1-9][0-9]{0,9})-v([1-9][0-9]{0,9})")
RUNTIME_UNAVAILABLE = "agent_runtime_unavailable"
MAX_ID = 2**31 - 1
MAX_DRAFT_BYTES = 400 * 1024
MAX_DIFF_CHARS = 128 * 1024
PathID = Annotated[int, Path(ge=1, le=MAX_ID)]
QueryVersion = Annotated[int, Query(ge=1, le=MAX_ID)]


def _require_device(request: Request) -> str:
    device_id = request_device_id(request)
    if device_id is None:
        raise HTTPException(401, "device_credential_required")
    return device_id


DeviceID = Annotated[str, Depends(_require_device)]


def _json(value: dict, *, pretty: bool = False) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                      indent=2 if pretty else None, separators=None if pretty else (",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def chat_slot_id(snapshot: dict) -> str:
    return f"module-role-{snapshot['id']}-v{snapshot['version']}"


def _text(value, limit: int, *, required: bool = False) -> str:
    if not isinstance(value, str) or "\0" in value or (required and not value.strip()):
        raise HTTPException(422, "invalid_role_draft")
    try:
        if len(value.encode("utf-8")) <= limit:
            return value
    except UnicodeError:
        pass
    raise HTTPException(422, "invalid_role_draft")


def _name(payload: dict) -> str:
    name = payload.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise HTTPException(422, "invalid_blueprint_name")
    return name


def _expected(payload: dict, *, creation_allowed: bool = True) -> int:
    version = payload.get("expected_version")
    if type(version) is not int or not (0 if creation_allowed else 1) <= version < MAX_ID:
        raise HTTPException(422, "invalid_expected_version")
    return version


async def _body(request: Request) -> dict:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_DRAFT_BYTES:
            raise HTTPException(413, "role_draft_too_large")
        raw.extend(chunk)
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            _json(value).encode("utf-8")
            return value
    except (ValueError, RecursionError):
        pass
    raise HTTPException(422, "invalid_role_draft")


def _definition(payload: dict) -> dict:
    is_template = payload.get("is_template", 0)
    if payload.get("kind") != "role" or type(is_template) is not int or is_template != 0:
        raise HTTPException(422, "bound_module_role_required")
    definition = {
        "name": _name(payload), "title": _text(payload.get("title"), 480, required=True),
        "kind": "role", "is_template": 0, "draft_only": True,
        "persona_prompt": _text(payload.get("persona_prompt"), MAX_PROMPT_BYTES, required=True),
    }
    for field in ("description", "persona_role", "animus_type", "modus"):
        definition[field] = _text(payload.get(field, ""), 8192 if field == "description" else 320)
    for field, kind, default in (("skills", list, []), ("contractus", dict, {}), ("governance", dict, {})):
        data = payload.get(field, default)
        if not isinstance(data, kind):
            raise HTTPException(422, "invalid_role_draft")
        definition[field] = data
    if any(not isinstance(skill, str) for skill in definition["skills"]):
        raise HTTPException(422, "invalid_role_draft")
    tools = definition["governance"].get("tool_whitelist", [])
    if not isinstance(tools, list) or any(not isinstance(tool, str) for tool in tools):
        raise HTTPException(422, "invalid_role_draft")
    execution = definition["contractus"].get("execution", {})
    if not isinstance(execution, dict):
        raise HTTPException(422, "invalid_role_draft")
    for field in ("backend", "model", "avatar", "symbol"):
        if field in execution:
            _text(execution[field], MAX_DRAFT_BYTES if field == "avatar" else 480)
    return definition


def _role_source(library: RoleLibrary, payload: dict) -> dict:
    if payload.get("module_role_origin") is None:  # The user wrote this role. It may do no more than a module role.
        return {"module_role_origin": None, "verified_module_role_source": None}
    role = library.resolve(payload)
    # The shipped editor checks this envelope including its literal null revision.
    return proof(role, payload["module_role_origin"].get("source_revision"))


class BlueprintStore:
    def __init__(self, db: Mile201DB, library: RoleLibrary | None = None) -> None:
        self.db = db
        self.library = library
        self.runner = None  # Set where agents can run. Without it every agent reports that it cannot.

    def source_reason(self, snapshot: dict, *, verify: bool = False) -> str | None:
        if not (snapshot.get("module_role_origin") or snapshot.get("verified_module_role_source")
                or "role_bindings" in snapshot):
            return None
        if not self.library:
            return "agent_role_source_unavailable"
        return source_reason(self.library, snapshot, verify=verify)

    @contextmanager
    def transaction(self, *, write: bool = False):
        try:
            with self.db._connect() as conn:
                conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield conn
        except (sqlite3.Error, OSError) as exc:
            raise HTTPException(503, "blueprint_storage_unavailable") from exc

    def owned_revision(self, device: str, blueprint_id: int, version: int, *, include_deleted: bool = False) -> dict:
        with self.transaction() as conn:
            self.find(conn, device, blueprint_id=blueprint_id, include_deleted=include_deleted)
            return self.revision(conn, blueprint_id, version)

    @staticmethod
    def find(conn, device: str, *, blueprint_id: int | None = None, name: str | None = None,
             include_deleted: bool = False):
        if blueprint_id is None:
            row = conn.execute("SELECT * FROM device_blueprints WHERE device_id=? AND name=? AND deleted=0",
                               (device, name)).fetchone()
        else:
            row = conn.execute("SELECT * FROM device_blueprints WHERE device_id=? AND id=?",
                               (device, blueprint_id)).fetchone()
        if row is None or (row["deleted"] and not include_deleted):
            raise HTTPException(404, "blueprint_not_found")
        return row

    @staticmethod
    def active_profile(conn, blueprint_id: int, *, device: str | None = None):
        """Resolve the current bound role and its grants under a live device credential."""
        row = conn.execute(
            """SELECT p.*, b.device_id FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
               JOIN device_credentials d ON d.id=b.device_id
               WHERE b.id=? AND b.deleted=0 AND d.revoked_at IS NULL""", (blueprint_id,),
        ).fetchone()
        if row is None or (device is not None and row["device_id"] != device):
            raise HTTPException(404, "blueprint_not_found")
        return row

    @staticmethod
    def revision(conn, blueprint_id: int, version: int) -> dict:
        row = conn.execute("SELECT * FROM device_blueprint_revisions WHERE blueprint_id=? AND version=?",
                           (blueprint_id, version)).fetchone()
        if row is None:
            raise HTTPException(404, "blueprint_revision_not_found")
        raw = row["snapshot_json"]
        if _sha256(raw) != row["snapshot_sha256"]:
            raise HTTPException(503, "blueprint_snapshot_unverified")
        snapshot = json.loads(raw)
        if snapshot.get("id") != blueprint_id or snapshot.get("version") != version:
            raise HTTPException(503, "blueprint_snapshot_unverified")
        return {"schema": REVISION_SCHEMA, "blueprint_id": blueprint_id, "version": version,
                "snapshot": snapshot, "snapshot_sha256": row["snapshot_sha256"], "recorded_at": row["recorded_at"],
                "restored_from_version": row["restored_from_version"]}

    def execution_snapshot(self, conn, device: str, blueprint_id: int, version: int) -> dict:
        """Recover the exact origin for execution only. The copy keeps its own text and permissions."""
        snapshot = self.revision(conn, blueprint_id, version)["snapshot"]
        proof = snapshot.get("verified_module_role_source")
        if proof is None or snapshot.get("module_role_origin"):
            return snapshot
        current = snapshot
        # Copies reference earlier, immutable, device-owned revisions. A parent can have
        # been renamed, edited or deleted without changing the saved role of its copy.
        while not current.get("module_role_origin"):
            link = current.get("derived_from")
            if (not isinstance(link, dict) or type(link.get("blueprint_id")) is not int
                    or not 0 < link["blueprint_id"] < current["id"]
                    or type(link.get("version")) is not int or not 0 < link["version"] <= MAX_ID):
                raise HTTPException(409, "agent_role_source_unavailable")
            parent = link["blueprint_id"]
            self.find(conn, device, blueprint_id=parent, include_deleted=True)
            revision = self.revision(conn, parent, link["version"])
            current = revision["snapshot"]
            if (revision["snapshot_sha256"] != link.get("sha256")
                    or current.get("verified_module_role_source") != proof):
                raise HTTPException(409, "agent_role_source_changed")
        return {**snapshot, "module_role_origin": current["module_role_origin"]}

    def agents(self, conn, device: str) -> list[dict]:
        """Agents this device set up from a role, with what the host can really say about running them."""
        rows = conn.execute(
            """SELECT p.* FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
               WHERE b.device_id=? AND b.deleted=0 ORDER BY p.blueprint_id""", (device,),
        ).fetchall()
        config = self.runner.chat.active.config if self.runner else None  # The host's model, whatever it was at setup.
        runs = {row["blueprint_id"]: dict(row) for row in conn.execute(
            """SELECT r.blueprint_id, r.generation, r.state, r.error_code, r.started_at, r.finished_at, r.task_id,
                      t.title AS task_title, t.status AS task_status
               FROM device_agent_runs r LEFT JOIN tasks t ON t.id=r.task_id
               ORDER BY r.started_at, r.rowid""")}  # The last run of each agent wins.
        agents = []
        for row in rows:
            snapshot = self.revision(conn, row["blueprint_id"], row["blueprint_version"])["snapshot"]
            reason = self.runner.reason(snapshot) if self.runner else RUNTIME_UNAVAILABLE
            if self.runner and not reason:
                reason = self.runner.memory.run_reason(row["memory_mode"])
            last = runs.get(row["blueprint_id"])
            running = last is not None and last["state"] == "running"
            agents.append({
                **dict(row), **({"backend": config.backend, "model": config.model} if config else {}),
                "auto_work": bool(row["auto_work"]), "allow_task_context": row["allow_task_context"] == 1,
                "id": f"system-blueprint-{row['blueprint_id']}", "name": row["display_name"] or snapshot["title"],
                "description": snapshot["description"], "persona_role": snapshot["persona_role"],
                "chat_slot_id": chat_slot_id(snapshot), "model_fallbacks": [], "mode": "safe",
                **({"role_bindings": snapshot["role_bindings"]} if "role_bindings" in snapshot else {}),
                "status": "running" if running else "ready" if reason is None else "configured",
                "enabled": reason is None, "running": running if reason is None else None,
                "living": reason is None and not running or None, "deletable": not running,
                "runtime_verified": reason is None, "runtime_reason_code": reason, "last_run": last,
            })
        waiting = self.runner.next_tasks(conn, agents) if self.runner else {}
        for agent in agents:
            task = waiting.get(agent["blueprint_id"])
            agent["next_task"] = {key: task[key] for key in ("id", "title", "version")} if task else None
        if self.runner:
            self.runner.attach_model_calls(conn, agents)
        return agents

    def slots(self, device: str) -> dict[str, dict]:
        """The same agents in the shape of `/api/slots`, which the GUI lists on its agents page."""
        with self.transaction() as conn:
            return {agent["id"]: {key: agent[key] for key in ("name", "backend", "model", "mode", "enabled")}
                    for agent in self.agents(conn, device)}

    @staticmethod
    def record(conn, blueprint_id: int, version: int, definition: dict, *, restored_from: int | None = None) -> str:
        snapshot = _json({**definition, "id": blueprint_id, "version": version})
        digest = _sha256(snapshot)
        conn.execute("INSERT INTO device_blueprint_revisions VALUES (?, ?, ?, ?, ?, ?)",
                     (blueprint_id, version, snapshot, digest, _utc_now(), restored_from))
        return digest

    @staticmethod
    def source_from_existing(payload: dict, snapshot: dict) -> dict:
        origin = snapshot["module_role_origin"]
        verified = snapshot["verified_module_role_source"]
        if "module_role_origin" in payload and payload["module_role_origin"] != origin:
            raise HTTPException(409, "module_role_origin_invalid")
        source = {"module_role_origin": origin, "verified_module_role_source": verified}
        if "role_bindings" in snapshot:
            source.update({key: snapshot[key] for key in ("role_bindings", "verified_role_sources")})
        if "derived_from" in snapshot:
            source["derived_from"] = snapshot["derived_from"]
        return source

    def source_for_creation(self, conn, device: str, payload: dict) -> dict:
        if "derived_from" not in payload:
            return _role_source(self.library, payload)
        lineage = payload["derived_from"]
        if (
            not isinstance(lineage, dict) or type(lineage.get("blueprint_id")) is not int
            or not 1 <= lineage["blueprint_id"] <= MAX_ID or type(lineage.get("version")) is not int
        ):
            raise HTTPException(422, "invalid_blueprint_lineage")
        row = self.find(conn, device, blueprint_id=lineage["blueprint_id"])
        base = self.revision(conn, row["id"], row["version"])
        if lineage != {"blueprint_id": row["id"], "version": row["version"], "sha256": base["snapshot_sha256"]}:
            raise HTTPException(409, "blueprint_version_conflict")
        return {**self.source_from_existing(payload, base["snapshot"]),
                "module_role_origin": payload.get("module_role_origin"), "derived_from": lineage}

    def save(self, device: str, payload: dict) -> dict:
        expected = _expected(payload)
        definition = _definition(payload)
        name = definition["name"]
        with self.transaction(write=True) as conn:
            if expected:
                row = self.find(conn, device, name=name)
                if row["version"] != expected:
                    raise HTTPException(409, "blueprint_version_conflict")
                blueprint_id = row["id"]
                revision = self.revision(conn, blueprint_id, expected)
                current = revision["snapshot"]
                if ("role_bindings" in payload and payload["role_bindings"] != current.get("role_bindings")
                        and payload.get("confirm_role_change") != revision["snapshot_sha256"]):
                    raise HTTPException(409, "agent_role_change_unconfirmed")
                source = self.source_from_existing(payload, current)
                if "derived_from" in payload and payload["derived_from"] != source.get("derived_from"):
                    raise HTTPException(409, "invalid_blueprint_lineage")
                conn.execute("UPDATE device_blueprints SET version=? WHERE id=? AND device_id=?",
                             (expected + 1, blueprint_id, device))
            else:
                source = self.source_for_creation(conn, device, payload)
                cursor = conn.execute("INSERT OR IGNORE INTO device_blueprints (device_id, name, version) VALUES (?,?,1)",
                                      (device, name))
                if cursor.rowcount != 1:
                    raise HTTPException(409, "blueprint_name_conflict")
                blueprint_id = cursor.lastrowid
            if "role_bindings" in payload:
                if source["verified_module_role_source"] or source["module_role_origin"]:
                    raise HTTPException(422, "invalid_role_bindings")
                if "derived_from" in payload and payload["role_bindings"] != source.get("role_bindings"):
                    raise HTTPException(409, "invalid_blueprint_lineage")
                verified = bind(self.library, payload["role_bindings"])
                if (source.get("role_bindings") == payload["role_bindings"]
                        and source["verified_role_sources"] != verified["verified_role_sources"]):
                    raise HTTPException(409, "agent_role_source_changed")
                source.update(verified)
            digest = self.record(conn, blueprint_id, expected + 1, {**definition, **source})
        return {"success": True, "id": blueprint_id, "version": expected + 1, "status": "saved",
                "snapshot_sha256": digest}

    def preview(self, device: str, draft: dict) -> str:
        if draft.get("kind") != "role":
            raise HTTPException(422, "bound_module_role_required")
        text = _text(draft.get("persona_prompt"), MAX_PROMPT_BYTES, required=True)
        if "expected_version" in draft or "derived_from" in draft:
            expected = _expected(draft)
            if expected or "derived_from" in draft:
                with self.transaction() as conn:
                    if expected:
                        row = self.find(conn, device, name=_name(draft))
                        if row["version"] != expected:
                            raise HTTPException(409, "blueprint_version_conflict")
                        self.source_from_existing(draft, self.revision(conn, row["id"], expected)["snapshot"])
                    else:
                        self.source_for_creation(conn, device, draft)
                return text
        _role_source(self.library, draft)
        return text

    def restore(self, device: str, blueprint_id: int, version: int, expected: int) -> dict:
        with self.transaction(write=True) as conn:
            row = self.find(conn, device, blueprint_id=blueprint_id)
            if row["version"] != expected or version >= expected:
                raise HTTPException(409, "blueprint_version_conflict")
            snapshot = self.revision(conn, blueprint_id, version)["snapshot"]
            digest = self.record(conn, blueprint_id, expected + 1, snapshot, restored_from=version)
            conn.execute("UPDATE device_blueprints SET version=? WHERE id=? AND device_id=?",
                         (expected + 1, blueprint_id, device))
        return {"success": True, "id": blueprint_id, "version": expected + 1, "status": "saved",
                "snapshot_sha256": digest, "restored_from_version": version}


def build_blueprint_router(store: BlueprintStore) -> APIRouter:
    router = APIRouter(prefix="/api/agent-studio")

    def view(revision: dict, agents: list[dict]) -> dict:
        snapshot = revision["snapshot"]
        result = {**snapshot, "content_sha256": revision["snapshot_sha256"], "chat_slot_id": chat_slot_id(snapshot)}
        agent = next((item for item in agents if item["blueprint_id"] == snapshot["id"]), None)
        return {**result, "instance": agent} if agent else result

    @router.post("/route-preview")
    async def route_preview(request: Request, device: DeviceID) -> dict:
        return await run_in_threadpool(preview_choices, store.library, await _body(request))

    @router.post("/synthesize-prompt")
    async def preview(request: Request, device: DeviceID) -> dict:
        draft = (await _body(request)).get("blueprint")
        if not isinstance(draft, dict):
            raise HTTPException(422, "bound_module_role_required")
        text = await run_in_threadpool(store.preview, device, draft)
        return {"start_prompt": text, "draft_only": True, "worker_started": False, "runtime_prompt_composed": False}

    @router.get("/blueprints")
    def listing(device: DeviceID) -> dict:
        with store.transaction() as conn:
            rows = conn.execute("SELECT id, version FROM device_blueprints WHERE device_id=? AND deleted=0 ORDER BY id",
                                (device,)).fetchall()
            agents = store.agents(conn, device)
            blueprints = []
            for row in rows:
                revision = store.revision(conn, row["id"], row["version"])
                blueprints.append(view(revision, agents))
        return {"templates": [], "blueprints": blueprints, "blueprint_revision_contract": REVISION_SCHEMA}

    @router.post("/blueprints")
    async def save(request: Request, device: DeviceID) -> dict:
        return await run_in_threadpool(store.save, device, await _body(request))

    @router.get("/blueprints/{blueprint_id}")
    def get_blueprint(blueprint_id: PathID, device: DeviceID) -> dict:
        with store.transaction() as conn:
            row = store.find(conn, device, blueprint_id=blueprint_id)
            revision = store.revision(conn, blueprint_id, row["version"])
            return view(revision, store.agents(conn, device))

    @router.delete("/blueprints/{blueprint_id}")
    def delete_blueprint(blueprint_id: PathID, expected_version: QueryVersion, device: DeviceID) -> dict:
        with store.transaction(write=True) as conn:
            row = store.find(conn, device, blueprint_id=blueprint_id)
            if row["version"] != expected_version:
                raise HTTPException(409, "blueprint_version_conflict")
            if conn.execute("SELECT 1 FROM device_agent_runs WHERE blueprint_id=? AND state='running'",
                            (blueprint_id,)).fetchone():
                raise HTTPException(409, "agent_run_active")
            if store.runner:  # Before the role goes: a failure here must leave both, so the user can try again.
                store.runner.memory.clear(blueprint_id)
            conn.execute("UPDATE device_blueprints SET deleted=1 WHERE id=? AND device_id=?", (blueprint_id, device))
        return {"success": True, "status": "deleted"}

    @router.get("/blueprints/{blueprint_id}/revisions")
    def history(blueprint_id: PathID, device: DeviceID, limit: Annotated[int, Query(ge=1, le=25)] = 25,
                before_version: QueryVersion | None = None) -> dict:
        with store.transaction() as conn:
            row = store.find(conn, device, blueprint_id=blueprint_id, include_deleted=True)
            revisions = conn.execute(
                """SELECT version, snapshot_sha256, recorded_at, restored_from_version FROM device_blueprint_revisions
                   WHERE blueprint_id=? AND version<? ORDER BY version DESC LIMIT ?""",
                (blueprint_id, before_version or MAX_ID + 1, limit + 1),
            ).fetchall()
        return {"schema": REVISION_SCHEMA, "blueprint_id": blueprint_id, "storage_ready": True,
                "legacy_history_complete": False, "definition_deleted": bool(row["deleted"]),
                "current_version": None if row["deleted"] else row["version"],
                "revisions": [dict(item) for item in revisions[:limit]],
                "next_before_version": revisions[limit - 1]["version"] if len(revisions) > limit else None}

    @router.get("/blueprints/{blueprint_id}/revisions/diff")
    def compare(blueprint_id: PathID, from_version: QueryVersion, to_version: QueryVersion, device: DeviceID) -> dict:
        with store.transaction() as conn:
            store.find(conn, device, blueprint_id=blueprint_id, include_deleted=True)
            old = store.revision(conn, blueprint_id, from_version)
            new = store.revision(conn, blueprint_id, to_version)
        lhs, rhs = old["snapshot"], new["snapshot"]
        diff = "\n".join(unified_diff(_json(lhs, pretty=True).splitlines(), _json(rhs, pretty=True).splitlines(),
                                      str(from_version), str(to_version), lineterm=""))
        return {"schema": REVISION_SCHEMA, "blueprint_id": blueprint_id, "from_version": from_version,
                "to_version": to_version, "from_sha256": old["snapshot_sha256"], "to_sha256": new["snapshot_sha256"],
                "changed_fields": sorted(key for key in lhs.keys() | rhs.keys() if lhs.get(key) != rhs.get(key)),
                "diff": diff[:MAX_DIFF_CHARS], "truncated": len(diff) > MAX_DIFF_CHARS}

    @router.get("/blueprints/{blueprint_id}/revisions/{version}")
    def revision(blueprint_id: PathID, version: PathID, device: DeviceID) -> dict:
        with store.transaction() as conn:
            store.find(conn, device, blueprint_id=blueprint_id, include_deleted=True)
            return store.revision(conn, blueprint_id, version)

    @router.post("/blueprints/{blueprint_id}/revisions/{version}/restore")
    async def restore(blueprint_id: PathID, version: PathID, request: Request, device: DeviceID) -> dict:
        expected = _expected(await _body(request), creation_allowed=False)
        return await run_in_threadpool(store.restore, device, blueprint_id, version, expected)

    return router
