"""Runs an agent a paired device set up: it works on one task assigned to it with the local chat model.

The agent gets no tools. It answers once with its saved role prompt. Answers based on protected context stay in
the owner's run receipt. The task then waits for a person in review. A run that dies with the host is marked interrupted on the next start and its
task is open again.

If the model or the host was not ready, a task the agent may start by itself is tried again after a growing pause
(`RETRY_DELAYS`). The plan is worked out from the receipts each time, so it survives a restart and cannot be forged
through the task. A stop by the owner ends it, and a run that began too long ago (`RETRY_MAX_AGE`) is not repeated.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import uuid
from concurrent.futures import TimeoutError as TurnTimeout
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Annotated, Callable

from fastapi import APIRouter, HTTPException, Path, Query, Request
from starlette.concurrency import run_in_threadpool

from mile201 import chat_handoffs, role_dispatch, run_causes, task_leases
from mile201.agent_memory import AgentMemory
from mile201.agent_profiles import _configuration_version
from mile201.blueprints import MAX_ID, BlueprintStore, DeviceID, PathID, _body, _expected
from mile201.db import TASK_DESCRIPTION_LIMIT, Mile201DB, _row_to_task, _utc_now
from mile201.gui_chat import ActiveChat, ChatProvider, LoopbackModel, ask_model, model_reason
from mile201.model_turns import WorkClass
from mile201.role_composition import compose

RUN_SCHEMA = "bach.worker-execution.v1"
RUNS_SCHEMA = "mile201.agent-runs.v1"
ROLES = frozenset({"hintergrund_worker", "task_worker", "boss_routing", "expert_role"})  # What a safe agent may be.
RUN_TIMEOUT_SECONDS = 300.0
SETTLEMENT_GRACE_SECONDS = 2.0
SETTLEMENT_RETRY_SECONDS = 0.1
RETRY_DELAYS = (60, 300, 1800, 7200, 21_600)  # Seconds after each failed attempt. After the last one the task is blocked.
RETRY_MAX_AGE = timedelta(hours=24)  # Counted from the start of the last run. After a long break a person decides.
# The model or the host was not ready, so the same task can succeed later. Every other reason needs a person.
TEMPORARY = frozenset({"agent_run_model_failed", "agent_run_timeout", "agent_run_interrupted", "agent_run_not_started"})
MAX_RESULT_CHARS = 100_000
PRIORITY_RANK = {"critical": 0, "high": 1, "normal": 2, "low": 3}
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
WORKSPACE_BUSY = "agent_run_workspace_busy: Dieser Host hält die Arbeitsbereichssperre nicht."
# The profile name or active title. A newer draft of the role stays with its owner.
AGENT_NAME = """COALESCE(p.display_name, (SELECT json_extract(v.snapshot_json, '$.title') FROM device_blueprint_revisions v
    WHERE v.blueprint_id=p.blueprint_id AND v.version=p.blueprint_version AND json_valid(v.snapshot_json)), b.name)"""
NO_TASK = ("agent_run_no_task_assigned: Keine offene Aufgabe zugewiesen. Wähle im Aufgabenbereich "
           "den Agenten mit der Kennung „{names}“ aus.")
log = logging.getLogger(__name__)


def _metadata(task: dict) -> dict:
    value = task["metadata"]
    return value if isinstance(value, dict) else {}


def _append(description: str, header: str, body: str) -> tuple[str, bool]:
    """Add the body to the description without ever cutting the description. Returns the text and whether the body was cut."""
    room = TASK_DESCRIPTION_LIMIT - len(description) - len(header)
    if room >= len(body):
        return description + header + body, False
    notice = "\n[… gekürzt, vollständig im Laufbeleg]"
    if room > len(notice) + 100:
        return description + header + body[: room - len(notice)] + notice, True
    return description, True


def _header(name: str) -> str:
    return f"\n\n--- {name} · {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC} ---\n"


class AmbiguousLegacyTaskList(ValueError):
    """The host cannot safely separate a historical task list from the user's instructions."""

    code = "agent_run_legacy_task_list_ambiguous"


@dataclass(frozen=True)
class _Claim:
    """The authority to check again when this exact worker reaches the model."""

    version: int
    automatic: bool = False
    schedule: tuple[str, int] | None = None

    @property
    def model_priority(self) -> WorkClass:
        if self.schedule is not None:
            return "scheduled"
        return "background" if self.automatic else "request"


class AgentRuns:
    def __init__(self, db: Mile201DB, store: BlueprintStore, chat: ChatProvider, memory: AgentMemory) -> None:
        self.db, self.store, self.chat, self.memory = db, store, chat, memory
        self.scheduled_context = None  # Routines supplies a checked renderer for actual appointments.
        self.enabled_triggers = set  # Routines supplies the schedules that are switched on.
        self.scheduler = None  # Also wired by Routines, before any scheduled claims.
        self.instance = uuid.uuid4().hex
        self._host: sqlite3.Connection | None = None
        self._closing = threading.Event()
        self._closed = threading.Event()
        self._handoff = threading.RLock()  # Never take _settling while holding a database write lock.
        self._settling = threading.Lock()  # A run ends once: by its own result or by a person who stops it.
        self._calls_lock = threading.Lock()
        self._calls: dict[str, tuple[int, str, str]] = {}
        self._storing = threading.Condition()
        self._unstored = 0  # Finished answers that wait to be stored. A stopped run may still have one.

    # -- one host per workspace ----------------------------------------------------------------------------
    def open(self) -> None:
        """Give back what a dead host left behind. While another host lives, its run is left alone."""
        if not self._claim():
            threading.Thread(target=self._wait_for_host, daemon=True).start()
            return
        try:
            self._recover()
        except sqlite3.OperationalError:  # Busy. The host starts all the same and recovers as soon as it can write.
            threading.Thread(target=self._until_written, args=(self._recover,), daemon=True).start()

    @property
    def holds_workspace(self) -> bool:
        with self._handoff:
            try:
                return self._host is not None and self._host.in_transaction
            except sqlite3.ProgrammingError:  # The lock connection was closed.
                return False

    def close(self) -> None:
        self._closing.set()
        self.chat.turns.withdraw()
        with self._storing:
            self._storing.wait_for(lambda: not self._unstored, SETTLEMENT_GRACE_SECONDS)
        self._closed.set()
        # Drain the final short SQLite attempt before releasing the workspace.
        with self._settling, self._handoff:
            if self._host:
                self._host.close()
                self._host = None

    def _claim(self) -> bool:
        """Hold an open transaction as the sign of life: the system ends it with the process, however that ends."""
        host = sqlite3.connect(self.db.path.with_name(self.db.path.name + ".host.lock"), timeout=0,
                               isolation_level=None, check_same_thread=False)
        try:
            host.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            host.close()
            return False
        with self._handoff:
            if self._closing.is_set():
                host.close()
                return False
            self._host = host
        return True

    def _wait_for_host(self) -> None:
        while not self._closed.wait(1):
            if self._claim():
                return self._until_written(self._recover)

    def _until_written(self, write, *args, retry_seconds: float = 1) -> None:
        """Repeat a write while the database is busy. Giving up would leave the run marked running for good."""
        while True:
            try:
                return write(*args)
            except sqlite3.OperationalError:
                if self._closed.wait(retry_seconds):
                    if self._closing.is_set():
                        log.warning("An agent run write was still blocked at shutdown.")
                    return

    def reason(self, snapshot: dict, *, active: ActiveChat | None = None) -> str | None:
        """Why this agent cannot run on this host, or None."""
        active = active or self.chat.active
        if active.unavailable:
            return active.unavailable
        if reason := self.store.source_reason(snapshot):
            return reason
        if snapshot["persona_role"] not in ROLES:
            return "agent_run_role_not_permitted"
        return model_reason({}, snapshot["persona_prompt"], active.config, active.module)

    # -- start ---------------------------------------------------------------------------------------------
    def start(self, device: str, blueprint_id: int, payload: dict) -> dict:
        expected = _expected(payload, creation_allowed=False)
        request_id = payload.get("start_request_id")
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise HTTPException(422, "invalid_start_request_id")
        # Legacy API clients request the next item without a preview. A preview is all or nothing.
        preview = None
        if "expected_task_id" in payload or "expected_task_version" in payload:
            preview = payload.get("expected_task_id"), payload.get("expected_task_version")
            if not all(type(value) is int and 1 <= value <= MAX_ID for value in preview):
                raise HTTPException(422, "invalid_expected_task")
        return self._start(device, blueprint_id, request_id, expected=(expected, payload.get("configuration_version")),
                           preview=preview)

    def start_chat_task(self, device: str, stored_id: str, binding: str, body: chat_handoffs.Handoff,
                        active: ActiveChat) -> dict:
        """Reserve the new task and record the per-turn receipt before launching its worker."""
        blueprint_id = body.blueprint_id
        with self.store.transaction(write=True) as conn:
            self.store.active_profile(conn, blueprint_id, device=device)
            saved = chat_handoffs.prior(conn, stored_id, body, binding)
            if saved is not None:
                return saved
            if self._closing.is_set() or not self.holds_workspace:
                raise HTTPException(409, WORKSPACE_BUSY)
            agents = self.store.agents(conn, device)
            agent = next((item for item in agents if item["blueprint_id"] == blueprint_id), None)
            if agent is None:
                raise HTTPException(404, "agent_not_set_up")
            if (body.configuration_version != _configuration_version(device, agents)
                    or body.blueprint_version != agent["blueprint_version"]):
                raise HTTPException(409, "agent_profile_configuration_conflict")
            if agent["runtime_reason_code"]:
                raise HTTPException(409, agent["runtime_reason_code"])
            self.chat.confirm_selection(active)
            # Only the two confirmed fields are shared. Neither the conversation ID
            # nor the transcript belongs in the task list or the worker prompt.
            task = self.db.insert_task(conn, title=body.title, description=body.description, priority="high",
                                       assignee=agent["id"], assignee_kind="agent")
            run = self._claim_run(conn, blueprint_id, uuid.uuid4().hex, task, cause=run_causes.plain("chat_handoff"))
            run["claim"] = _Claim(task["version"] + 1)
            conn.execute(
                """INSERT INTO gui_chat_handoffs(chat_id, sequence, generation, request_digest,
                                                  current_generation, profile_version, task_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (stored_id, body.sequence, run["generation"], body.digest(), run["generation"],
                 agent["profile_version"], task["version"] + 1),
            )
            if not self._commit_if_owner(conn):
                raise HTTPException(409, WORKSPACE_BUSY)
        self._launch(run, active, body.blueprint_version)
        # Thread startup itself can fail. Report what actually reached the ledger.
        with self.store.transaction() as conn:
            self.store.active_profile(conn, blueprint_id, device=device)
            saved = chat_handoffs.prior(conn, stored_id, body, binding)
            if saved is None:
                raise HTTPException(503, "gui_chat_handoff_unavailable")
            return saved

    def start_task(self, device: str, blueprint_id: int, request_id: str, task_id: int) -> dict:
        """Start the agent on the open task of one appointment."""
        return self._start(device, blueprint_id, request_id, task_id=task_id)

    def _start(self, device: str, blueprint_id: int, request_id: str, *, expected: tuple | None = None,
               task_id: int | None = None, preview: tuple[int, int] | None = None) -> dict:
        active = self.chat.active  # Do not silently switch a queued task to a different provider.
        with self.store.transaction(write=True) as conn:
            blueprint = self.store.find(conn, device, blueprint_id=blueprint_id)
            prior = conn.execute("SELECT * FROM device_agent_runs WHERE blueprint_id=? AND start_request_id=?",
                                 (blueprint_id, request_id)).fetchone()
            if prior:
                if preview and prior["task_id"] != preview[0]:
                    raise HTTPException(409, "agent_next_task_changed")
                return self._response(prior)
            if self._closing.is_set() or not self.holds_workspace:
                raise HTTPException(409, WORKSPACE_BUSY)
            agents = self.store.agents(conn, device)
            agent = next((item for item in agents if item["blueprint_id"] == blueprint_id), None)
            if agent is None:
                raise HTTPException(404, "agent_not_set_up")
            if expected and expected != (blueprint["version"], _configuration_version(device, agents)):
                raise HTTPException(409, "agent_profile_configuration_conflict")
            if agent["runtime_reason_code"]:
                raise HTTPException(409, agent["runtime_reason_code"])
            task = self.next_tasks(conn, agents).get(blueprint_id) if task_id is None else conn.execute(
                """SELECT t.id, t.version, a.trigger_id, a.occurrence, a.start_cause_json,
                          (SELECT count(*) FROM device_agent_runs r WHERE r.task_id=a.task_id) AS attempts
                   FROM tasks t JOIN device_agent_appointments a ON a.task_id=t.id
                   WHERE t.id=? AND t.status='open' AND a.blueprint_id=?
                   AND a.blueprint_version=? AND t.assignee_kind='agent' AND t.assignee='system-blueprint-' || a.blueprint_id""",
                (task_id, blueprint_id, agent["blueprint_version"]),
            ).fetchone()
            if task_id is not None and task is not None:
                attempts = task["attempts"]
                scheduled_id = f"{task['occurrence']}:{attempts}" if attempts else task["occurrence"]
                if scheduled_id != request_id or (attempts and task_id not in self.due(conn)):
                    task = None  # Stopped or changed since the schedule looked.
            # Compare inside the same write transaction as the claim. Do not select by a client-supplied ID.
            if preview and (task is None or preview != (task["id"], task["version"])):
                raise HTTPException(409, "agent_next_task_changed")
            if task is None:
                raise HTTPException(409, NO_TASK.format(names=f"system-blueprint-{blueprint_id}"))
            schedule = None
            if task_id is not None:
                item = self.scheduler and self.scheduler.active_trigger(task["trigger_id"], blueprint_id)
                if not item:
                    raise HTTPException(409, "agent_schedule_inactive")
                schedule = (task["trigger_id"], item["revision"])
            cause = (run_causes.scheduled(task["start_cause_json"], task["trigger_id"])
                     if schedule else run_causes.plain("manual"))
            run = self._claim_run(conn, blueprint_id, request_id, task, cause=cause)
            run["claim"] = _Claim(task["version"] + 1, schedule=schedule)
            if not self._commit_if_owner(conn):
                raise HTTPException(409, WORKSPACE_BUSY)
        return self._launch(run, active, agent["blueprint_version"])

    def attach_model_calls(self, conn: sqlite3.Connection, agents: list[dict]) -> None:
        """Expose only this device's outstanding model calls."""
        with self._calls_lock:
            calls = self._calls.copy()
        config = self.chat.active.config
        own = {item["blueprint_id"]: item for item in agents}
        for item in agents:
            item["active_execution"] = None
            item["next_execution"] = {"backend": config.backend, "model": config.model} if config else None
            item["model_source"] = "host"
            item["pending_replies"] = 0
            latest = item["last_run"]
            if latest and latest["state"] == "running":
                latest.update(self.chat.turns.phase(latest["generation"]))
        for generation, (agent, backend, model) in calls.items():
            item = own.get(agent)
            if item is None:
                continue
            latest = item["last_run"]
            if latest and latest["state"] == "running" and latest["generation"] == generation:
                item["active_execution"] = {"backend": backend, "model": model}
            elif conn.execute("SELECT 1 FROM device_agent_runs WHERE generation=? AND state='interrupted'",
                              (generation,)).fetchone():
                item["pending_replies"] += 1

    def slot_status(self, conn: sqlite3.Connection) -> str:
        if conn.execute("SELECT 1 FROM device_agent_runs WHERE state='running'").fetchone():
            return "running"
        return "free" if self.holds_workspace else "standby"

    def work_once(self, closing: threading.Event) -> None:
        """Claim one assigned task using the current profiles and the shared run slot."""
        self.expire()
        if closing.is_set() or not self.holds_workspace or self.chat.active.unavailable:
            return
        # WAL keeps the profile and task scan on a single read snapshot. SQLite only
        # upgrades it at the INSERT, and only if no other writer changed the snapshot.
        with self.store.transaction() as conn:
            if closing.is_set() or not self.holds_workspace or conn.execute(
                "SELECT 1 FROM device_agent_runs WHERE state='running'",
            ).fetchone():
                return
            agents = self._workers(conn)
            enabled = {agent["blueprint_id"]: agent["blueprint_version"] for agent in agents
                       if agent["auto_work"] and not self.memory.run_reason(agent["memory_mode"])}
            if not enabled:
                return
            active = self.chat.active
            for blueprint_id, task in self.next_tasks(conn, agents, autonomous=True).items():
                if blueprint_id not in enabled:
                    continue
                version = enabled[blueprint_id]
                if self.reason(self.store.revision(conn, blueprint_id, version)["snapshot"], active=active):
                    continue
                if closing.is_set() or not self.holds_workspace:
                    return
                try:
                    run = self._claim_run(conn, blueprint_id, uuid.uuid4().hex, task,
                                          cause=run_causes.plain("automatic"))
                    run["claim"] = _Claim(task["version"] + 1, automatic=True)
                    chat_handoffs.claim_retry(conn, run, task["version"])
                    if not self._commit_if_owner(conn, closing):
                        return
                except sqlite3.OperationalError as exc:
                    # SQLITE_BUSY or BUSY_SNAPSHOT: select afresh on the next poll.
                    # Python 3.10 does not expose sqlite_errorcode yet.
                    code = getattr(exc, "sqlite_errorcode", None)
                    if (code is not None and code & 255 == 5) or (code is None and str(exc) == "database is locked"):
                        conn.rollback()
                        return
                    raise
                break
            else:
                return
        self._launch(run, active, version)

    def _workers(self, conn) -> list[dict]:
        """The readable agents of every paired device."""
        rows = conn.execute(
            """SELECT p.blueprint_id, p.blueprint_version, p.auto_work, p.memory_mode
               FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
               JOIN device_credentials d ON d.id=b.device_id
               WHERE b.deleted=0 AND d.revoked_at IS NULL""",
        ).fetchall()
        return [{**dict(row), "id": f"system-blueprint-{row['blueprint_id']}"} for row in rows if self._readable(conn, row)]

    def _readable(self, conn, row) -> bool:
        """One damaged agent must not stop the others. Its owner sees the fault in the agent list."""
        try:
            self.store.revision(conn, row["blueprint_id"], row["blueprint_version"])
        except (HTTPException, ValueError):
            return False
        return True

    def _commit_if_owner(self, conn: sqlite3.Connection, closing: threading.Event | None = None) -> bool:
        """The next host must see the claim during recovery, or there must be no claim."""
        with self._handoff:
            if self._closing.is_set() or (closing is not None and closing.is_set()) or not self.holds_workspace:
                conn.rollback()
                return False
            conn.commit()
            return True

    def _claim_run(self, conn, blueprint_id: int, request_id: str, task, *, cause: str | None = None) -> dict:
        run = {"generation": uuid.uuid4().hex, "service_instance": self.instance, "blueprint_id": blueprint_id,
               "start_request_id": request_id, "task_id": task["id"], "state": "running", "error_code": None,
               "result": None, "started_at": _utc_now(), "finished_at": None, "assignment_json": None,
               "start_cause_json": cause}
        try:
            conn.execute(f"INSERT INTO device_agent_runs ({','.join(run)}) VALUES ({','.join('?' * len(run))})",
                         tuple(run.values()))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "agent_run_already_active: Auf diesem Host läuft schon ein Agent.") from exc
        claimed = conn.execute(
            "UPDATE tasks SET status='in_progress', version=version+1, updated_at=? WHERE id=? AND version=? AND status='open'",
            (_utc_now(), task["id"], task["version"]),
        ).rowcount
        if not claimed:
            raise HTTPException(409, "agent_run_task_changed")
        return run

    def _launch(self, run: dict, active: ActiveChat, version: int) -> dict:
        try:
            threading.Thread(target=self._execute, args=(run["generation"], active, version, run["claim"]), daemon=True).start()
        except RuntimeError:
            self._finish(run["generation"], "blocked", "agent_run_not_started", "Der Lauf konnte nicht gestartet werden.")
        return self._response(run)

    def _repeatable(self, conn, agents: list[dict] | None = None, *, ending: int | None = None) -> dict[int, sqlite3.Row]:
        """The last receipt of each open task the host may start again by itself, whatever their number and age.

        `ending` is a task whose run ends in this transaction. Only receipts, profiles and appointments count:
        any paired device can write the metadata of a task.
        """
        rows = conn.execute(  # SQLite takes the other columns of `r` from the row with the highest rowid.
            """SELECT t.id, t.assignee, t.updated_at, r.generation, r.blueprint_id, r.error_code, r.started_at, r.finished_at,
                      count(*) AS attempts, max(r.rowid),
                      a.blueprint_version=(SELECT p.blueprint_version FROM device_agent_profiles p
                                           WHERE p.blueprint_id=a.blueprint_id) AS same_role,
                      a.trigger_id, a.rowid=(SELECT max(n.rowid) FROM device_agent_appointments n
                                             WHERE n.trigger_id=a.trigger_id) AS latest
               FROM tasks t JOIN device_agent_runs r ON r.task_id=t.id
               LEFT JOIN device_agent_appointments a ON a.task_id=t.id
               WHERE t.assignee_kind='agent' AND (t.status='open' OR (t.id=? AND t.status='in_progress'))
               GROUP BY t.id""", (ending,),
        ).fetchall()
        rows = [row for row in rows if row["error_code"] in TEMPORARY]
        if not rows:
            return {}
        agents = self._workers(conn) if agents is None else agents
        auto_work = {agent["blueprint_id"]: agent["auto_work"] for agent in agents}
        repeatable = {}
        for row in rows:
            agent = row["blueprint_id"]
            if agent not in auto_work:
                continue
            if row["trigger_id"] is None:
                allowed = auto_work[agent] and row["assignee"] == f"system-blueprint-{agent}"
            else:
                allowed = (row["same_role"] and row["latest"] and row["assignee"] == f"system-blueprint-{agent}"
                           and row["trigger_id"] in self.enabled_triggers())
            if allowed:
                repeatable[row["id"]] = row
        return repeatable

    @staticmethod
    def _expired(row) -> bool:
        return datetime.now(timezone.utc) - datetime.fromisoformat(row["started_at"]) > RETRY_MAX_AGE

    def planned(self, conn, agents: list[dict] | None = None, *, ending: int | None = None) -> dict[int, dict]:
        """The open tasks the host starts again by itself, with the attempts so far and the earliest next one."""
        planned = {}
        for task, row in self._repeatable(conn, agents, ending=ending).items():
            if row["attempts"] <= len(RETRY_DELAYS) and not self._expired(row):
                at = datetime.fromisoformat(row["finished_at"]) + timedelta(seconds=RETRY_DELAYS[row["attempts"] - 1])
                planned[task] = {"attempt": row["attempts"], "next_attempt_at": at.isoformat()}
        return planned

    def _next_attempt(self, conn, task_id: int) -> tuple[dict, int]:
        """The plan for a task whose run ends now, or how many attempts were in vain once they are used up.

        Ending a run must never depend on planning the next one: any fault here means that nothing is repeated.
        """
        try:
            planned = self.planned(conn, ending=task_id).get(task_id)
            if planned:
                return planned, 0
            row = self._repeatable(conn, ending=task_id).get(task_id)
            return {}, row["attempts"] if row and row["attempts"] > len(RETRY_DELAYS) else 0
        except Exception:
            log.exception("The next attempt of an agent run could not be planned")
            return {}, 0

    def expire(self) -> None:
        """Hand tasks back to a person if their last run began too long ago to be repeated."""
        def expired(conn) -> list[sqlite3.Row]:
            # A person who changed the task after the run has seen it. It stays as they left it.
            return [row for row in self._repeatable(conn).values()
                    if row["attempts"] <= len(RETRY_DELAYS) and self._expired(row)
                    and datetime.fromisoformat(row["updated_at"])
                    <= datetime.fromisoformat(row["finished_at"]) + timedelta(minutes=1)]

        if not self.holds_workspace:
            return
        with self.store.transaction() as conn:
            if not expired(conn):
                return
        text = ("Der letzte Lauf ist länger als 24 Stunden her und wird nicht von selbst wiederholt. "
                "Öffne die Aufgabe wieder und starte den Agenten, um sie neu zu starten.")
        code = "agent_run_retry_expired"
        with self.store.transaction(write=True) as conn:
            for row in expired(conn):
                # The receipt changes too. Otherwise the task would be blocked again as soon as a person opens it.
                state, before = conn.execute("SELECT state, result FROM device_agent_runs WHERE generation=?",
                                             (row["generation"],)).fetchone()
                reason = f"{before} {text}".strip() if before else text  # Why it failed stays readable.
                conn.execute("UPDATE device_agent_runs SET error_code=?, result=? WHERE generation=?",
                             (code, reason, row["generation"]))
                note = {"run": row["generation"], "state": state, "error_code": code, "reason": reason}
                self._revise(conn, row["id"], row["blueprint_id"], lambda task, row=row, note=note: {
                    "status": "blocked", "description": self._blocked(conn, row["blueprint_id"], task, note["reason"]),
                    "metadata": {**_metadata(task), "agent_run": note}})
            self._commit_if_owner(conn)

    @staticmethod
    def _blocked(conn, blueprint_id: int, task: dict, text: str) -> str:
        """The task text with the reason below it, for a run that ends outside its own thread."""
        name = conn.execute(f"SELECT {AGENT_NAME} FROM device_blueprints b LEFT JOIN device_agent_profiles p "
                            "ON p.blueprint_id=b.id WHERE b.id=?", (blueprint_id,)).fetchone()[0]
        return _append(task["description"], _header(name), f"Blockiert: {text}")[0]

    def due(self, conn, agents: list[dict] | None = None) -> set[int]:
        """The planned tasks whose pause is over."""
        now = datetime.now(timezone.utc)
        return {task for task, plan in self.planned(conn, agents).items()
                if datetime.fromisoformat(plan["next_attempt_at"]) <= now}

    def next_tasks(self, conn, agents: list[dict], *, autonomous: bool = False) -> dict[int, sqlite3.Row]:
        """Per agent the oldest open task of the highest priority bound to its stable ID."""
        owners = {item["id"]: item["blueprint_id"] for item in agents}
        held: set[int] = set()
        query = ("SELECT id, version, title, priority, created_at, assignee FROM tasks "
                 "WHERE status='open' AND assignee_kind='agent'")
        if autonomous:
            # Schedules start their own tasks. A task with a receipt only starts again if that is planned and due.
            query += " AND id NOT IN (SELECT task_id FROM device_agent_appointments)"
            held = {row["task_id"] for row in conn.execute("SELECT task_id FROM device_agent_runs")} - self.due(conn, agents)
        rows = conn.execute(query).fetchall()
        tasks: dict[int, sqlite3.Row] = {}
        for row in sorted(rows, key=lambda row: (PRIORITY_RANK[row["priority"]], row["created_at"], row["id"])):
            owner = owners.get(row["assignee"])
            if owner is not None and row["id"] not in held:
                tasks.setdefault(owner, row)
        return tasks

    # -- the run -------------------------------------------------------------------------------------------
    def _check_claim(self, conn, run, claim: _Claim):
        profile = self.store.active_profile(conn, run["blueprint_id"])
        if claim.automatic and not profile["auto_work"]:
            raise HTTPException(409, "agent_run_auto_disabled")
        if claim.schedule is not None:
            trigger, revision = claim.schedule
            actual = self.scheduler and self.scheduler.active_trigger(trigger, run["blueprint_id"])
            if not actual or actual["revision"] != revision:
                raise HTTPException(409, "agent_schedule_inactive")
        task = conn.execute(
            """SELECT 1 FROM tasks WHERE id=? AND version=? AND status='in_progress'
               AND assignee_kind='agent' AND assignee=?""",
            (run["task_id"], claim.version, f"system-blueprint-{run['blueprint_id']}"),
        ).fetchone()
        if not task or task_leases.reserved(conn, run["task_id"]):
            raise HTTPException(409, "agent_run_task_changed")
        return profile

    def _execute(self, generation: str, active: ActiveChat, version: int, claim: _Claim) -> None:
        if self._closing.is_set():
            return
        deadline = monotonic() + RUN_TIMEOUT_SECONDS
        try:
            with self.chat.turns.worker(active, generation, RUN_TIMEOUT_SECONDS, category=claim.model_priority) as granted:
                if not granted or self._closing.is_set():
                    return
                result = self._run_turn(generation, active, version, claim, deadline)
        except TurnTimeout:
            result = ("blocked", "agent_run_model_wait_timeout", "Die Wartezeit auf das lokale Modell ist abgelaufen.")
        except Exception:
            result = ("blocked", "agent_run_model_wait_unavailable", "Der Modellzugriff ist fehlgeschlagen.")
        if result is not None:
            self._finish(generation, *result)

    def _run_turn(self, generation: str, active: ActiveChat, version: int, claim: _Claim, deadline: float):
        # Resolve task, role and private context only after admission. Nothing
        # from a previous turn or another device is cached across this wait.
        state, code, text = "blocked", "agent_run_failed", "Der Lauf ist an einem internen Fehler gescheitert."
        name, protected = "Agent", False
        try:
            with self.store.transaction() as conn:
                run = conn.execute("SELECT * FROM device_agent_runs WHERE generation=? AND state='running'",
                                   (generation,)).fetchone()
                if not run or not self.holds_workspace:
                    return
                profile = self._check_claim(conn, run, claim)
                if profile["blueprint_version"] != version:
                    raise HTTPException(409, "agent_profile_configuration_conflict")
                snapshot = self.store.execution_snapshot(conn, profile["device_id"], run["blueprint_id"], version)
                name = profile["display_name"] or snapshot["title"]
                task = _row_to_task(conn.execute("SELECT * FROM tasks WHERE id=?", (run["task_id"],)).fetchone())
                description, extra = task["description"], ""
                if self.scheduled_context:
                    description, extra = self.scheduled_context(conn, run, profile, description)
                notes = ""
                if profile["memory_mode"] != "none":
                    notes = self.memory.prompt(run["blueprint_id"], device=profile["device_id"], mode=profile["memory_mode"])
                protected = bool(notes or extra)
            prompt = f"{task['title']}\n\n{description}{extra}".strip()
            # Private context must never steer the choice of specialist or installed skill.
            dispatch_text = f"{task['title']}\n\n{description}"
            persona, route = compose(self.store.library, snapshot, dispatch_text)
            persona += notes
            runtime = active.module.ChatRuntime  # The task text is never cut to fit: too long is a reason to block.
            if len(prompt) > getattr(runtime, "MAX_MESSAGE_CHARS", 16_000) or len(persona) + len(prompt) + 2_000 > runtime.MAX_CONTEXT_CHARS:
                code, text = "agent_run_task_too_long", "Die Aufgabe ist für das Modell zu lang. Kürze den Text oder teile die Aufgabe."
            else:
                async def ask_if_running():
                    if self._closing.is_set():
                        return None
                    assignment = role_dispatch.appoint(
                        snapshot, route, active.config, dispatch_text, agent=f"system-blueprint-{run['blueprint_id']}",
                        task=run["task_id"], session=generation,
                    )
                    ending = "error"
                    try:
                        # Provider selection can take time. A stopped run or a revoked source must not reach the model.
                        if reason := self.store.source_reason(snapshot, verify=True):
                            raise HTTPException(409, reason)
                        # Reserve the writer before rechecking the run and its profile. A concurrent
                        # notice can otherwise invalidate the read snapshot before the receipt update.
                        with self.store.transaction(write=assignment is not None) as conn:
                            if self._closing.is_set() or not conn.execute(
                                "SELECT 1 FROM device_agent_runs WHERE generation=? AND state='running'", (generation,),
                            ).fetchone():
                                ending = "interrupted"
                                return None
                            current = self._check_claim(conn, run, claim)
                            for key in ("device_id", "blueprint_version", "memory_mode", "allow_task_context"):
                                if current[key] != profile[key]:
                                    raise HTTPException(409, "agent_profile_configuration_conflict")
                            if assignment:
                                conn.execute(
                                    "UPDATE device_agent_runs SET assignment_json=? WHERE generation=? AND state='running'",
                                    (json.dumps(assignment.evidence), generation),
                                )
                        if monotonic() >= deadline:
                            raise asyncio.TimeoutError
                        if self.chat.active is not active:
                            raise HTTPException(409, "agent_run_model_wait_unavailable")
                        self.chat.turns.confirm(generation)
                        with self._calls_lock:
                            self._calls[generation] = (run["blueprint_id"], active.config.backend, active.config.model)
                        try:
                            reply = await ask_model(active.module, LoopbackModel(active.config, None), persona, prompt, generation)
                        finally:
                            with self._calls_lock:
                                self._calls.pop(generation, None)
                        if assignment:
                            with self.store.transaction() as conn:
                                if self._closing.is_set() or not conn.execute(
                                    "SELECT 1 FROM device_agent_runs WHERE generation=? AND state='running'", (generation,),
                                ).fetchone():
                                    ending = "interrupted"
                                    return None
                        ending = "completed" if reply.ok else "error"
                        return reply
                    except asyncio.CancelledError:
                        ending = "interrupted"
                        raise
                    finally:
                        if assignment:
                            assignment.close(ending)

                result = asyncio.run(asyncio.wait_for(ask_if_running(), max(0.0, deadline - monotonic())))
                if result is None:
                    return
                if result.ok:
                    state, code, text = "completed", None, result.answer[:MAX_RESULT_CHARS]
                elif result.status == "input_limit":
                    code, text = "agent_run_task_too_long", "Die Aufgabe ist für das Modell zu lang. Kürze den Text oder teile die Aufgabe."
                elif result.status == "tool_limit":
                    code, text = "agent_run_model_requested_tools", "Das Modell wollte Werkzeuge nutzen. Agenten laufen ohne Werkzeuge."
                else:
                    code, text = "agent_run_model_failed", "Das lokale Modell hat nicht geantwortet."
        except AmbiguousLegacyTaskList:
            code = AmbiguousLegacyTaskList.code
            text = "Die frühere Aufgabenliste ist nicht eindeutig abgegrenzt. Prüfe den Auftrag vor dem Neustart."
        except asyncio.TimeoutError:
            code, text = "agent_run_timeout", "Das lokale Modell hat nicht rechtzeitig geantwortet."
        except HTTPException as exc:
            if exc.detail == "agent_run_model_wait_unavailable":
                code, text = exc.detail, "Das lokale Modell wurde geändert. Prüfe den Auftrag vor dem Neustart."
            if exc.detail == "agent_schedule_inactive":
                code, text = exc.detail, "Der Zeitplan wurde geändert oder pausiert. Prüfe den Auftrag."
            if exc.detail == "agent_run_auto_disabled":
                code, text = exc.detail, "Die automatische Bearbeitung wurde ausgeschaltet. Prüfe den Auftrag."
            if exc.detail in ("agent_profile_configuration_conflict", "blueprint_not_found"):
                code, text = "agent_run_binding_changed", "Das Gerät oder die Rolle ist nicht mehr gültig. Prüfe den Auftrag."
            if exc.detail == "agent_run_task_changed":
                code, text = exc.detail, "Die Aufgabe oder ihre Zuordnung hat sich geändert. Prüfe den Auftrag vor dem Neustart."
            if str(exc.detail).startswith("agent_role_source_"):
                code, text = exc.detail, "Prüfe die Quelle und Version der Rolle, bevor du den Agenten erneut startest."
            if exc.detail == "agent_role_dispatch_unavailable":
                code, text = exc.detail, "Die Rollensteuerung ist nicht verfügbar. Prüfe die installierten Komponenten."
            if str(exc.detail).startswith("agent_route_"):
                code, text = exc.detail, "Wähle die Fachrolle ausdrücklich oder teile die Aufgabe auf."
            if str(exc.detail).startswith("agent_memory_"):
                code, text = "agent_run_memory_unavailable", "Die Merksätze des Agenten waren nicht lesbar."
        except Exception:  # The run must end in a state a person can see, whatever went wrong.
            pass
        return state, code, text, name, protected

    def _finish(self, *result) -> None:
        def attempt() -> None:  # The lock is free between two attempts: a person can stop the run meanwhile.
            with self._settling:
                if not self._closed.is_set():
                    self._settle(*result)

        with self._storing:
            self._unstored += 1
        try:
            self._until_written(attempt, retry_seconds=SETTLEMENT_RETRY_SECONDS)
        finally:
            with self._storing:
                self._unstored -= 1
                self._storing.notify_all()

    def _settle(self, generation: str, state: str, code: str | None, text: str, name: str = "Agent",
                protected: bool = False) -> None:
        private = protected and state == "completed"

        def settle(task: dict) -> dict | None:
            if code in {"agent_run_task_changed", "agent_run_auto_disabled", "agent_schedule_inactive",
                        "agent_run_model_wait_timeout", "agent_run_model_wait_unavailable", "agent_run_binding_changed"}:
                # Never rewrite a new owner's task or append a response to a changed prompt.
                if task["status"] != "in_progress":
                    return None
                return {"status": "blocked"}
            body = text if state == "completed" else f"Blockiert: {text}"
            if private:  # The model can quote any part of its input. Never publish that answer on the shared board.
                body = "Die Antwort ist im Laufbeleg des Geräts verfügbar, das diesen Agenten eingerichtet hat."
            # Only the running DB record below can settle a run. Shared metadata is not a receipt.
            metadata = _metadata(task)
            changes = {}
            cut = False
            # Keep ambiguous text intact for the owner's inspection. A repeated task keeps its text too: it is the prompt.
            if code != AmbiguousLegacyTaskList.code and not retry:
                changes["description"], cut = _append(task["description"], _header(name), body)
            note = {"run": generation, "state": state, "error_code": code, "reason": None if state == "completed" else text,
                    "result_cut": cut, **retry}
            if private:
                note.update(result_private=True, worker_id=f"system-blueprint-{run['blueprint_id']}")
            changes["metadata"] = {**metadata, "agent_run": note}
            if task["status"] == "in_progress":  # A person who moved the task meanwhile keeps their status.
                changes["status"] = "review" if state == "completed" else "open" if retry else "blocked"
            return changes

        with self.db._connect(timeout=SETTLEMENT_RETRY_SECONDS) as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = conn.execute(
                """SELECT task_id, blueprint_id, (SELECT count(*) FROM device_agent_runs a WHERE a.task_id=r.task_id) AS attempts
                   FROM device_agent_runs r WHERE generation=? AND state='running'""", (generation,),
            ).fetchone()
            if run:
                if code in TEMPORARY and run["attempts"] > len(RETRY_DELAYS):
                    text = f"{text} {run['attempts']} Versuche."
                self._close(conn, generation, state, code, text)
                retry, _ = self._next_attempt(conn, run["task_id"])
                updated = self._revise(conn, run["task_id"], run["blueprint_id"], settle)
                if retry:
                    chat_handoffs.plan_retry(conn, generation, updated)
            if self._closed.is_set():
                conn.rollback()

    def _close(self, conn, generation: str, state: str, code: str | None, result: str) -> None:
        conn.execute("UPDATE device_agent_runs SET state=?, error_code=?, result=?, finished_at=? "
                     "WHERE generation=? AND state='running'", (state, code, result, _utc_now(), generation))

    def _revise(self, conn, task_id: int, blueprint_id: int, change) -> dict | None:
        # A run keeps its own receipt. A change of owner, even without a status
        # change, ends its right to edit the task on stop, recovery or settlement.
        row = conn.execute(
            "SELECT * FROM tasks WHERE id=? AND assignee_kind='agent' AND assignee=?",
            (task_id, f"system-blueprint-{blueprint_id}"),
        ).fetchone()
        if row is None or task_leases.reserved(conn, task_id):
            return
        changes = change(_row_to_task(row))
        if changes is not None:
            return self.db.update_task(task_id, _connection=conn, **changes)

    def _recover(self) -> None:
        """A run still marked running belongs to a host that died: mark it and give its task back."""
        with self.db._connect() as conn:
            stale = conn.execute("SELECT generation, blueprint_id, task_id FROM device_agent_runs WHERE state='running' AND service_instance<>?",
                                 (self.instance,)).fetchall()
        for row in stale:
            with self._settling:
                if self._closing.is_set():
                    return
                self._interrupt(row, "agent_run_interrupted", "Der Host wurde während des Laufs beendet.",
                                timeout=SETTLEMENT_RETRY_SECONDS)

    def _interrupt(self, run, code: str, text: str, *, timeout: float = 5.0) -> None:
        """End a run without a result and give its task back, unless a person has moved the task meanwhile.

        If this was the last attempt, the task is blocked, just as after an answer that did not come.
        """
        def reopen(task: dict) -> dict | None:
            if task["status"] != "in_progress":
                return None
            note = {"run": run["generation"], "state": "interrupted", "error_code": code, **retry}
            if not in_vain:
                return {"status": "open", "metadata": {**_metadata(task), "agent_run": note}}
            reason = f"{text} {in_vain} Versuche."
            return {"status": "blocked", "description": self._blocked(conn, run["blueprint_id"], task, reason),
                    "metadata": {**_metadata(task), "agent_run": {**note, "reason": reason}}}

        with self.db._connect(timeout=timeout) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM device_agent_runs WHERE generation=? AND state='running'",
                            (run["generation"],)).fetchone():
                self._close(conn, run["generation"], "interrupted", code, text)
                retry, in_vain = self._next_attempt(conn, run["task_id"])
                updated = self._revise(conn, run["task_id"], run["blueprint_id"], reopen)
                if retry:
                    chat_handoffs.plan_retry(conn, run["generation"], updated)

    def stop(self, device: str, blueprint_id: int, generation: str) -> dict:
        """End a run now and do not repeat it. The model may go on for a while, but its late answer is dropped."""
        with self._settling:
            run = {**self.read(device, blueprint_id, generation)["execution"], "blueprint_id": blueprint_id}
            if run["terminal"]:
                self._cancel_retry(run)
            elif not self._closing.is_set():
                self._interrupt(run, "agent_run_stopped", "Der Lauf wurde angehalten.")
                self.chat.turns.withdraw(generation)
        return self.read(device, blueprint_id, generation)

    def _cancel_retry(self, run) -> None:
        """A stop that comes after the end of the last run ends its next attempts, whether or not they can be planned now."""
        with self.store.transaction(write=True) as conn:
            changed = conn.execute(
                f"""UPDATE device_agent_runs SET state='interrupted', error_code='agent_run_stopped',
                           result=result || ' Weitere Versuche wurden angehalten.'
                    WHERE generation=? AND error_code IN ({",".join("?" * len(TEMPORARY))})
                    AND rowid=(SELECT max(rowid) FROM device_agent_runs WHERE task_id=?)
                    AND EXISTS (SELECT 1 FROM tasks WHERE id=? AND status='open')""",
                (run["generation"], *TEMPORARY, run["task_id"], run["task_id"])).rowcount
            if changed:
                note = {"run": run["generation"], "state": "interrupted", "error_code": "agent_run_stopped"}
                self._revise(conn, run["task_id"], run["blueprint_id"],
                             lambda task: {"metadata": {**_metadata(task), "agent_run": note}})

    # -- what the GUI reads --------------------------------------------------------------------------------
    def mark_runs(self, device: str | None, tasks: list[dict]) -> None:
        """Say which tasks an agent worked on, and link a private result only for its authenticated owner."""
        candidates = {}
        for task in tasks:
            note = _metadata(task).get("agent_run")
            if isinstance(note, dict):
                note.pop("result_available", None)  # Metadata can be supplied by any paired device.
                if note.get("result_private") is True and note.get("state") == "completed":
                    candidates[task["id"]] = note
        with self.store.transaction() as conn:
            rows = conn.execute(
                f"""SELECT r.task_id, r.generation, r.blueprint_id,
                           b.device_id=? AND r.state='completed' AND r.result IS NOT NULL AS available
                    FROM device_agent_runs r JOIN device_blueprints b ON b.id=r.blueprint_id
                    WHERE r.task_id IN ({",".join("?" for _ in tasks)})""",
                (device, *(task["id"] for task in tasks)),
            ).fetchall()
        worked_on = {row["task_id"] for row in rows}
        for task in tasks:
            task["has_agent_run"] = task["id"] in worked_on
        for row in rows:
            note = candidates.get(row["task_id"])
            if (row["available"] and note and note.get("run") == row["generation"]
                    and note.get("worker_id") == f"system-blueprint-{row['blueprint_id']}"):
                note["result_available"] = True

    def overview(self, device: str, limit: int, offset: int = 0, before: str | None = None, task_id: int | None = None) -> dict:
        """Every agent and run of this host, the newest run first, for any paired device.

        Only the fields named here leave the host: results, notes and role texts stay with the owner, and so does control.
        `before` continues after a run already read, so runs that start meanwhile neither shift nor repeat a page.
        `task_id` leaves only the runs of one task.
        """
        active = self.chat.active
        with self.store.transaction() as conn:
            if before and not conn.execute("SELECT 1 FROM device_agent_runs WHERE generation=?", (before,)).fetchone():
                raise HTTPException(404, "agent_run_not_found")
            profiles = conn.execute(
                f"""SELECT p.blueprint_id, p.blueprint_version, p.auto_work, p.memory_mode, {AGENT_NAME} AS agent_name,
                           b.device_id=? AS own, EXISTS (SELECT 1 FROM device_agent_runs r
                                                         WHERE r.blueprint_id=b.id AND r.state='running') AS running
                    FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
                    JOIN device_credentials d ON d.id=b.device_id
                    WHERE b.deleted=0 AND d.revoked_at IS NULL ORDER BY b.id""", (device,)).fetchall()
            rows = conn.execute(
                f"""SELECT r.generation, r.blueprint_id, r.task_id, r.state, r.error_code, r.started_at, r.finished_at,
                           r.assignment_json, r.start_cause_json,
                           {AGENT_NAME} AS agent_name, b.device_id=? AS own, t.title AS task_title, t.status AS task_status,
                           (SELECT count(*) FROM device_agent_runs e WHERE e.task_id=r.task_id AND e.rowid<=r.rowid) AS attempt
                    FROM device_agent_runs r JOIN device_blueprints b ON b.id=r.blueprint_id
                    LEFT JOIN device_agent_profiles p ON p.blueprint_id=b.id LEFT JOIN tasks t ON t.id=r.task_id
                    WHERE (? IS NULL OR r.rowid < (SELECT rowid FROM device_agent_runs WHERE generation=?))
                    AND (? IS NULL OR r.task_id=?)
                    ORDER BY r.rowid DESC LIMIT ? OFFSET ?""",
                (device, before, before, task_id, task_id, limit + 1, offset)).fetchall()
            planned = self.planned(conn)
            agents = [self._agent_entry(conn, row, active) for row in profiles]

        def next_attempt(row) -> str | None:
            plan = planned.get(row["task_id"])
            return plan["next_attempt_at"] if plan and plan["attempt"] == row["attempt"] else None

        return {"schema": RUNS_SCHEMA, "agents": agents, "runs": [{
            "run": row["generation"], "agent_id": f"system-blueprint-{row['blueprint_id']}",
            "agent_name": row["agent_name"], "own": bool(row["own"]), "task_id": row["task_id"],
            "task_title": row["task_title"], "task_status": row["task_status"], "state": row["state"],
            "reason_code": row["error_code"], "started_at": row["started_at"], "ended_at": row["finished_at"],
            "attempt": row["attempt"], "next_attempt_at": next_attempt(row),
            **(self.chat.turns.phase(row["generation"]) if row["state"] == "running" else {}),
            **(role_dispatch.receipt(row["assignment_json"]) if row["own"] else {}),
            **(run_causes.receipt(row["start_cause_json"]) if row["own"] else {}),
        } for row in rows[:limit]], "has_more": len(rows) > limit}

    def _agent_entry(self, conn, row, active: ActiveChat) -> dict:
        try:
            snapshot = self.store.revision(conn, row["blueprint_id"], row["blueprint_version"])["snapshot"]
            reason = self.reason(snapshot, active=active) or self.memory.run_reason(row["memory_mode"])
        except (HTTPException, ValueError):  # One damaged agent must not hide the others.
            reason = "blueprint_snapshot_unverified"
        return {"agent_id": f"system-blueprint-{row['blueprint_id']}", "agent_name": row["agent_name"],
                "status": "running" if row["running"] else "configured" if reason else "ready", "reason_code": reason,
                "auto_work": bool(row["auto_work"]), "own": bool(row["own"])}

    def _response(self, run) -> dict:
        terminal = run["state"] != "running"
        return {"success": True, "runtime_verified": True, "execution": {
            "schema": RUN_SCHEMA, "worker_id": f"system-blueprint-{run['blueprint_id']}",
            "start_request_id": run["start_request_id"], "service_instance": run["service_instance"],
            "generation": run["generation"], "state": run["state"], "error_code": run["error_code"],
            "task_id": run["task_id"], "terminal": terminal, "worker_thread_started": True,
            **({} if terminal else self.chat.turns.phase(run["generation"])),
        }}

    def read(self, device: str, blueprint_id: int, generation: str) -> dict:
        with self.store.transaction() as conn:
            self.store.find(conn, device, blueprint_id=blueprint_id, include_deleted=True)
            run = conn.execute("SELECT * FROM device_agent_runs WHERE generation=? AND blueprint_id=?",
                               (generation, blueprint_id)).fetchone()
            context = chat_handoffs.run_context(conn, generation) if run is not None else {}
        if run is None:
            raise HTTPException(404, "agent_run_not_found")
        return {**context, **self._response(run), "result": run["result"], "started_at": run["started_at"],
                "finished_at": run["finished_at"], **role_dispatch.receipt(run["assignment_json"])}


def build_agent_run_router(runs: AgentRuns | Callable[[], AgentRuns]) -> APIRouter:
    # A restarted app supplies a fresh worker to its existing routes.
    def current() -> AgentRuns:
        return runs() if callable(runs) else runs

    router = APIRouter(prefix="/api/agent-studio")

    @router.post("/blueprints/{blueprint_id}/start")
    async def start(blueprint_id: PathID, request: Request, device: DeviceID) -> dict:
        return await run_in_threadpool(current().start, device, blueprint_id, await _body(request))

    @router.get("/runs")
    def overview(device: DeviceID, limit: Annotated[int, Query(ge=1, le=50)] = 20,
                 offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
                 before: Annotated[str | None, Query(pattern="^[a-f0-9]{32}$")] = None,
                 task_id: Annotated[int | None, Query(ge=1, le=MAX_ID)] = None) -> dict:
        return current().overview(device, limit, offset, before, task_id)

    @router.get("/blueprints/{blueprint_id}/runs/{generation}")
    def read(blueprint_id: PathID, generation: Annotated[str, Path(pattern="^[a-f0-9]{32}$")], device: DeviceID) -> dict:
        return current().read(device, blueprint_id, generation)

    @router.post("/blueprints/{blueprint_id}/runs/{generation}/stop")
    def stop(blueprint_id: PathID, generation: Annotated[str, Path(pattern="^[a-f0-9]{32}$")], device: DeviceID) -> dict:
        return current().stop(device, blueprint_id, generation)

    return router
