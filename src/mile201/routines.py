"""Poll schedules and opted-in agents. An appointment becomes one task for its agent.

Each appointment creates its task once, also after a crash or a restart. Of several missed appointments only the last
one is made up for, and none from before the schedule was last changed. While the task of an earlier appointment waits
or runs, the next one is skipped. That includes a task that is tried again because the model or the host was not ready;
see `agent_runs.RETRY_DELAYS`. Only the host that holds the workspace does any of this.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from mile201.agent_runs import PRIORITY_RANK, AgentRuns, AmbiguousLegacyTaskList
from mile201.db import _utc_now
from mile201.scheduled_maintenance import EXECUTOR as MAINTENANCE_EXECUTOR
from mile201.scheduled_maintenance import bound_jobs
from mile201.scheduler import AGENT_EXECUTOR, SchedulerConfiguration, SchedulerUnavailable

POLL_SECONDS = 10.0
CATCH_UP_STEPS = 500  # Missed appointments looked at per round. The rest follows in the next round.
MAX_LISTED_TASKS = 40
AGENT_ID = re.compile(r"system-blueprint-([1-9][0-9]{0,9})")
REASON = re.compile(r"[a-z_]{1,60}")
WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
PRIORITIES = {"critical": "kritisch", "high": "hoch", "normal": "normal", "low": "niedrig"}
STATES = {"open": "offen", "in_progress": "in Arbeit", "blocked": "blockiert", "review": "wartet auf Prüfung"}

log = logging.getLogger(__name__)


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


# Schema 7/8 embedded this exact, bounded section in an appointment's task description.
# Keep the old format independent of changes to the current renderer.
_LEGACY_HEADER = re.compile(r"Offene Aufgaben \((0|[1-9][0-9]{0,18})\):")
_LEGACY_ITEM = re.compile(
    r"- .{0,120} \(Priorität (?:kritisch|hoch|normal|niedrig), "
    r"(?:offen|in Arbeit|blockiert|wartet auf Prüfung), seit [0-9]{2}\.[0-9]{2}\.[0-9]{4}\)"
)
_LEGACY_OVERFLOW = re.compile(r"- … und [0-9]+ weitere")
_LEGACY_BREAKS = re.compile(r"(?:\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]){1,2}\Z")


def _without_legacy_task_list(description: str) -> str:
    """Remove only a verified historical list from model input. Never rewrite the saved task."""
    raw = description.splitlines(keepends=True)
    lines = [line.strip() for line in raw]
    starts = [i for i, line in enumerate(lines) if line.startswith("Offene Aufgaben (") and line.endswith("):")]

    def contains_rows(items: list[str]) -> bool:
        return any(_LEGACY_ITEM.fullmatch(line) or _LEGACY_OVERFLOW.fullmatch(line) for line in items)

    if not starts:
        if contains_rows(lines):  # A damaged or missing header cannot make old list entries usable again.
            raise AmbiguousLegacyTaskList
        return description
    header = _LEGACY_HEADER.fullmatch(lines[starts[0]])
    if len(starts) != 1 or not header:
        raise AmbiguousLegacyTaskList
    start = starts[0]
    count = int(header[1])
    end = start + 1

    def next_line() -> str:
        nonlocal end
        while end < len(lines) and not lines[end]:
            end += 1
        if end == len(lines):
            raise AmbiguousLegacyTaskList
        end += 1
        return lines[end - 1]

    if count == 0 and next_line() != "- keine":
        raise AmbiguousLegacyTaskList
    for _ in range(min(count, 40)):
        if not _LEGACY_ITEM.fullmatch(next_line()):
            raise AmbiguousLegacyTaskList
    if count > 40 and next_line() != f"- … und {count - 40} weitere":
        raise AmbiguousLegacyTaskList
    if contains_rows(lines[:start]) or contains_rows(lines[end:]):
        raise AmbiguousLegacyTaskList
    # The historic renderer prefixed the header with two breaks and appended no final break.
    # Preserve the user's line endings and all free text before and after the verified block.
    before = _LEGACY_BREAKS.sub("", "".join(raw[:start]))
    last = raw[end - 1]
    return before + last[len(last.rstrip()):] + "".join(raw[end:])


class Routines:
    def __init__(self, scheduler: SchedulerConfiguration, runs: AgentRuns) -> None:
        self.scheduler, self.runs, self.db = scheduler, runs, runs.db
        self.failed = False  # Whether the last round broke off. The status shows it.
        self._closed = threading.Event()
        # A change must not come between the claim of an appointment and its start: the claim would then hold up
        # the schedule for 15 minutes.
        self.changing = threading.Lock()
        self.notices = None
        self._thread: threading.Thread | None = None
        if scheduler.module_reason is None:
            registry = scheduler.module.ExecutorRegistry(include_standard=False)
            registry.register_contextual(AGENT_EXECUTOR, self._appoint)
            registry.register_contextual(MAINTENANCE_EXECUTOR, scheduler.maintenance.execute)
            self._registry = registry
        scheduler.routines = self
        runs.scheduler = scheduler
        self._migrate_task_context()
        runs.scheduled_context = self._scheduled_context
        runs.enabled_triggers = self._enabled_triggers

    def _migrate_task_context(self) -> None:
        """Only legacy agents with a verified active task-list schedule keep that opt-in."""
        def verified_opt_ins() -> set[str]:
            if self.scheduler.module_reason is not None:
                return set()
            try:
                triggers = self.scheduler._project(self.scheduler.store(), "list")["triggers"]
                return {item["agent_id"] for item in triggers if item["executor"] == AGENT_EXECUTOR
                        and item["enabled"] is True and not item.get("deleted")
                        and item["payload"].get("include_tasks") is True}
            except (SchedulerUnavailable, self.scheduler.module.TriggerProjectionError, sqlite3.Error):
                return set()  # No verifiable opt-in. The device can grant it later.

        self.db.migrate_task_context(verified_opt_ins)

    def _enabled_triggers(self) -> set[str]:
        """The schedules that are switched on. If they cannot be read, none counts and nothing is repeated."""
        if self.scheduler.module_reason is not None:
            return set()
        try:
            return {item["id"] for item in self.scheduler.module.AgentTriggers(self.scheduler.store()).list() if item["enabled"]}
        except Exception:  # One damaged entry must not keep a run from ending or the host from starting. `_loop` logs it.
            return set()

    def _scheduled_context(self, conn, run, profile, description: str) -> tuple[str, str]:
        """Resolve both grants at execution. Task metadata is never evidence of a schedule."""
        appointment = conn.execute(
            "SELECT * FROM device_agent_appointments WHERE task_id=?", (run["task_id"],),
        ).fetchone()
        if not appointment:
            return description, ""
        if appointment["include_tasks"] is None:
            return _without_legacy_task_list(description), ""
        if (profile["allow_task_context"] != 1 or appointment["include_tasks"] != 1
                or appointment["blueprint_id"] != run["blueprint_id"]
                or appointment["blueprint_version"] != profile["blueprint_version"]):
            return description, ""
        trigger = self.scheduler.active_trigger(appointment["trigger_id"], run["blueprint_id"])
        if trigger and trigger["payload"].get("include_tasks") is True:
            return description, self._open_tasks(conn)
        return description, ""

    def open(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._closed.set()
        if self.notices:
            self.notices.close()
        if self._thread:
            self._thread.join(timeout=10)

    def _loop(self) -> None:
        worker_failed = False
        while not self._closed.is_set():
            if self.runs.holds_workspace:
                try:  # Schedules have their own status, even when both use the same polling loop.
                    if self.scheduler.module_reason is None:
                        self.tick()
                    self.failed = False
                except Exception:
                    if not self.failed:
                        log.exception("Schedules could not be processed")
                    self.failed = True
                try:
                    self.runs.work_once(self._closed)
                    worker_failed = False
                except Exception:
                    if not worker_failed:
                        log.exception("Assigned tasks could not be processed")
                    worker_failed = True
                if self.notices:
                    self.notices.advance()
            self._closed.wait(POLL_SECONDS)

    @staticmethod
    def check_agent(conn, device: str, agent_id: str) -> None:
        """Only the device that set up an agent may put it on a schedule."""
        match = AGENT_ID.fullmatch(agent_id) if isinstance(agent_id, str) else None
        if match and conn.execute(
            """SELECT 1 FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
               JOIN device_credentials d ON d.id=b.device_id
               WHERE b.id=? AND b.device_id=? AND b.deleted=0 AND d.revoked_at IS NULL""", (int(match[1]), device),
        ).fetchone():
            return
        raise HTTPException(422, {"schema": "bach.agent-triggers.error.v1", "state": "invalid",
                                  "reason_code": "schedule_agent_not_set_up"})

    # -- one round -----------------------------------------------------------------------------------------
    def tick(self, now: datetime | None = None) -> None:
        """Turn due appointments into tasks, then start the oldest task that waits."""
        self.runs.expire()  # Before a newer appointment replaces the task.
        store = self.scheduler.store()
        with self.changing:
            self._appoint_due(store, now)
        self._start_next(store)

    def before_change(self, store) -> None:
        """Turn what is due by now into tasks. A change drops every earlier appointment. The caller holds `changing`."""
        if self.runs.holds_workspace:
            try:
                self._appoint_due(store)
            except Exception:  # The change itself does not depend on it.
                log.exception("Due appointments could not be processed before a change")

    def _appoint_due(self, store, now: datetime | None = None) -> None:
        available = store.list_jobs()
        jobs = [job for job in available if job["executor"] == AGENT_EXECUTOR]
        checks = [job for job in available if job["executor"] == MAINTENANCE_EXECUTOR]
        if checks:
            jobs.extend(self.scheduler.maintenance.runnable(store, checks))
        for job in jobs:
            if json.loads(job["schedule_json"])["kind"] == "interval" and job["misfire_policy"] == "replay":
                store.set_misfire_policy(job["id"], "coalesce_latest", expected_generation=job["generation"],
                                         expected_policy="replay")
        if jobs:
            service = self.scheduler.module.SchedulerService(store, f"mile201-{self.runs.instance}", self._registry)
            for _ in range(CATCH_UP_STEPS):
                if self._closed.is_set() or not service.tick(now=now, job_ids=[job["id"] for job in jobs]):
                    break

    def _appoint(self, payload: dict, _timeout: int, context):
        """Runs inside the scheduler's round. A failure here loses the appointment, so a busy database is waited for."""
        result = self.scheduler.module.ExecutionResult
        for _ in range(10):
            try:
                outcome = self._make_task(payload, context)
            except (HTTPException, sqlite3.Error):  # The first is how the store reports a database it cannot use.
                if self._closed.wait(1):
                    break
            else:
                return (result("failed", error=outcome["failed"]) if "failed" in outcome
                        else result("succeeded", output=json.dumps(outcome)))
        return result("failed", error="task_not_saved")

    def _make_task(self, payload: dict, context) -> dict:
        """Once per appointment. A retry after a crash finds the task the first attempt made."""
        with self.runs.store.transaction() as conn:
            made = conn.execute("SELECT task_id FROM device_agent_appointments WHERE occurrence=?",
                                (context.occurrence_id,)).fetchone()
        if made:
            return {"task_id": made["task_id"]}
        trigger = payload["_agent_trigger"]["id"]
        store = self.scheduler.store()
        job = next(item for item in store.list_jobs() if item["id"] == context.job_id)
        started = _moment(context.started_at)
        if not job["exhausted"] and _moment(job["next_due_at"]) <= started:
            return {"skipped": "later_appointment_due"}
        blueprint_id = int(AGENT_ID.fullmatch(payload["agent_id"])[1])
        schedule = json.loads(job["schedule_json"])
        local = started.astimezone(ZoneInfo(schedule["timezone"]) if "timezone" in schedule else None)
        with self.runs.store.transaction(write=True) as conn:
            profile = conn.execute(
                """SELECT p.blueprint_version FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
                   JOIN device_credentials d ON d.id=b.device_id
                   WHERE b.id=? AND b.deleted=0 AND d.revoked_at IS NULL""", (blueprint_id,),
            ).fetchone()
            if not profile:
                return {"failed": "agent_missing"}
            with store.read_connection() as schedules:
                current = schedules.execute(
                    "SELECT updated_at, enabled, deleted, revision FROM agent_trigger_definitions WHERE id=?", (trigger,),
                ).fetchone()
            if (not current or not current["enabled"] or current["deleted"]
                    or current["revision"] != payload["_agent_trigger"]["revision"]):
                return {"skipped": "schedule_changed"}
            if _moment(context.scheduled_for) < _moment(current["updated_at"]):
                return {"skipped": "before_last_change"}
            version = profile["blueprint_version"]
            revision = self.runs.store.revision(conn, blueprint_id, version)
            if reason := self.runs.store.source_reason(revision["snapshot"], verify=True):
                return {"skipped": reason}
            planned = self.runs.planned(conn)
            if conn.execute(f"""SELECT 1 FROM device_agent_appointments a JOIN tasks t ON t.id=a.task_id WHERE a.trigger_id=?
                               AND a.blueprint_id=? AND a.blueprint_version=?
                               AND (EXISTS (SELECT 1 FROM device_agent_runs r WHERE r.task_id=t.id AND r.state='running')
                                    OR t.id IN ({','.join('?' * len(planned))})
                                    OR t.status='open' AND NOT EXISTS
                                       (SELECT 1 FROM device_agent_runs r WHERE r.task_id=t.id))""",
                            (trigger, blueprint_id, version, *planned)).fetchone():
                return {"skipped": "previous_task_unfinished"}
            text = (f"{payload['text'].strip()}\n\nHeute ist {WEEKDAYS[local.weekday()]}, {local:%d.%m.%Y}, "
                    f"{local:%H:%M} Uhr.")
            task_id = conn.execute(
                """INSERT INTO tasks (title, description, status, priority, assignee, assignee_kind, tags_json, metadata_json, version,
                                      created_at, updated_at) VALUES (?, ?, 'open', 'normal', ?, 'agent', ?, ?, 1, ?, ?)""",
                (f"{payload['title'].strip()} · {local:%d.%m.%Y}", text, payload["agent_id"],
                 json.dumps(["Zeitplan"]), json.dumps({"schedule": trigger}), _utc_now(), _utc_now())).lastrowid
            conn.execute("""INSERT INTO device_agent_appointments
                            (occurrence, trigger_id, blueprint_id, task_id, created_at, include_tasks, blueprint_version)
                            VALUES (?, ?, ?, ?, ?, ?, ?)""",
                         (context.occurrence_id, trigger, blueprint_id, task_id, _utc_now(),
                          payload.get("include_tasks") is True, version))
        if self.notices:
            self.notices.appointed(trigger, payload["_agent_trigger"]["revision"], _moment(context.scheduled_for),
                                   context.occurrence_id, task_id, blueprint_id, version)
        return {"task_id": task_id}

    @staticmethod
    def _open_tasks(conn) -> str:
        """Render a bounded list for the model only. Earlier scheduled tasks are left out."""
        rows = conn.execute("""SELECT title, status, priority, created_at FROM tasks WHERE status NOT IN ('done', 'cancelled')
                               AND id NOT IN (SELECT task_id FROM device_agent_appointments)""").fetchall()
        rows.sort(key=lambda row: (PRIORITY_RANK[row["priority"]], row["created_at"]))
        lines = [f"- {' '.join(row['title'].split())[:120]} (Priorität {PRIORITIES[row['priority']]}, {STATES[row['status']]}, "
                 f"seit {_moment(row['created_at']).astimezone():%d.%m.%Y})" for row in rows[:MAX_LISTED_TASKS]]
        if len(rows) > MAX_LISTED_TASKS:
            lines.append(f"- … und {len(rows) - MAX_LISTED_TASKS} weitere")
        return f"\n\nOffene Aufgaben ({len(rows)}):\n" + ("\n".join(lines) or "- keine")

    def _start_next(self, store) -> None:
        """Start one waiting task. It stays open while its agent cannot run or another agent is at work."""
        enabled = {item["id"] for item in self.scheduler.module.AgentTriggers(store).list() if item["enabled"]}
        with self.runs.store.transaction() as conn:
            waiting = conn.execute(
                """SELECT a.*, b.device_id, (SELECT count(*) FROM device_agent_runs r WHERE r.task_id=a.task_id) AS attempts
                   FROM device_agent_appointments a JOIN tasks t ON t.id=a.task_id
                   JOIN device_blueprints b ON b.id=a.blueprint_id JOIN device_credentials d ON d.id=b.device_id
                   JOIN device_agent_profiles p ON p.blueprint_id=a.blueprint_id AND p.blueprint_version=a.blueprint_version
                   WHERE t.status='open' AND t.assignee_kind='agent' AND t.assignee='system-blueprint-' || a.blueprint_id AND d.revoked_at IS NULL
                   ORDER BY a.created_at, a.rowid""").fetchall()
            due = self.runs.due(conn)
        for row in waiting:
            if self._closed.is_set():
                return
            if row["trigger_id"] not in enabled or (row["attempts"] and row["task_id"] not in due):
                continue
            # Each attempt has one fixed ID. A second start with the same ID only returns its receipt.
            request_id = f"{row['occurrence']}:{row['attempts']}" if row["attempts"] else row["occurrence"]
            try:
                self.runs.start_task(row["device_id"], row["blueprint_id"], request_id, row["task_id"])
                return
            except HTTPException as exc:
                if str(exc.detail).startswith("agent_run_already_active"):
                    return

    # -- what the GUI reads --------------------------------------------------------------------------------
    def overview(self, store) -> dict[str, dict]:
        """Per schedule the next appointment and what came of the last one."""
        found: dict[str, tuple[int, dict]] = {}
        links = None
        for job in store.list_jobs():
            payload = json.loads(job["payload_json"])
            trigger = payload.get("_agent_trigger") if isinstance(payload, dict) else None
            if job["executor"] == MAINTENANCE_EXECUTOR:
                if links is None:
                    links = bound_jobs(store)
                if (not isinstance(trigger, dict)
                        or links.get(job["id"]) != (trigger.get("id"), trigger.get("revision"))):
                    continue
            elif job["executor"] != AGENT_EXECUTOR or not trigger:
                continue
            if trigger["revision"] > found.get(trigger["id"], (0, {}))[0]:
                found[trigger["id"]] = (trigger["revision"], job)
        result = {}
        for identifier, (_, job) in found.items():
            with store.read_connection() as conn:
                run = conn.execute("SELECT * FROM runs WHERE job_id=? ORDER BY scheduled_for DESC, attempt DESC LIMIT 1",
                                   (job["id"],)).fetchone()
            outcome = json.loads(run["output"]) if run and run["status"] == "succeeded" else {}
            check = job["executor"] == MAINTENANCE_EXECUTOR
            task = self.db.get_task(outcome["task_id"]) if not check and "task_id" in outcome else None
            reason = outcome.get("skipped")
            if run and run["status"] == "failed":
                reason = run["error"] if REASON.fullmatch(run["error"] or "") else "appointment_failed"
            if check and run:
                result[identifier] = {
                    "next_due_at": None if job["exhausted"] else job["next_due_at"],
                    "last": {"due_at": run["scheduled_for"], "task_id": None, "task_status": None,
                             "checked": outcome.get("checked") is True and not reason, "reason_code": reason},
                }
                continue
            result[identifier] = {
                "next_due_at": None if job["exhausted"] else job["next_due_at"],
                "last": {"due_at": run["scheduled_for"], "task_id": outcome.get("task_id"),
                         "task_status": task["status"] if task else None, "reason_code": reason} if run else None,
            }
        return result
