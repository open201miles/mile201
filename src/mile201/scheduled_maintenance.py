"""Opt-in local checks from a verified installation. A declaration cannot install executable code."""

from __future__ import annotations

import json
import re
from pathlib import Path

from mile201.roles import SHA, installed_public_manifest
from mile201.snapshot_status import backup_configuration, snapshot_status

EXECUTOR = "maintenance"
MODULE = "mile201"
ACTION = "backup-receipts"
VERSION = re.compile(r"[0-9][a-zA-Z0-9.+-]{0,62}")
FIELDS = {"module_id", "action", "source_version", "source_revision", "confirm"}
UNAVAILABLE = "maintenance_source_unavailable"


def valid_order(config: dict) -> bool:
    """Validate persisted settings independently of availability, so a missing source remains manageable."""
    payload = config.get("payload")
    return bool(
        config.get("executor") == EXECUTOR and config.get("agent_id") == f"module:{MODULE}"
        and config.get("authorities", []) == [] and isinstance(payload, dict) and payload.keys() == FIELDS
        and payload["module_id"] == MODULE and payload["action"] == ACTION and payload["confirm"] is True
        and isinstance(payload["source_version"], str) and VERSION.fullmatch(payload["source_version"])
        and isinstance(payload["source_revision"], str) and SHA.fullmatch(payload["source_revision"])
    )


def _receipt_action(item: dict) -> bool:
    # Each supported entrypoint has an explicit local implementation. Never import or run a supplied name.
    return (
        item.keys() == {"id", "label", "class", "trigger", "interval_ref", "entrypoint",
                        "requires_model", "difficulty", "requirements"}
        and item["id"] == ACTION and item["entrypoint"] == "snapshot.status"
        and item["class"] == "job" and item["requires_model"] is False
        and item["trigger"] == "recurring" and item["interval_ref"] == "routine:daily"
        and item["difficulty"] == "low" and item["requirements"] == ["local-backup-receipts"]
        and isinstance(item["label"], str) and 0 < len(item["label"].strip()) <= 120
    )


def _declaration(database: Path) -> dict | None:
    if database.parent.name != "state":
        return None
    try:
        revision, manifest = installed_public_manifest(database.parent.parent, MODULE)
    except (ValueError, OSError, TypeError, RuntimeError, OverflowError):
        return None
    version = manifest.get("version")
    items = manifest.get("maintenance")
    if not isinstance(version, str) or not VERSION.fullmatch(version) or not isinstance(items, list) or len(items) > 64:
        return None
    actions = [item for item in items if isinstance(item, dict) and item.get("id") == ACTION]
    if len(actions) != 1 or not _receipt_action(actions[0]):
        return None
    return {
        **{key: value for key, value in actions[0].items() if key != "entrypoint"},
        "module_id": MODULE, "source_version": version, "source_revision": revision,
        "reason_code": backup_configuration(database)[1],
    }


def _reason(config: dict, offer: dict | None) -> str | None:
    if (not offer or not valid_order(config)
            or any(config["payload"][field] != offer[field] for field in ("source_version", "source_revision"))):
        return UNAVAILABLE
    return offer["reason_code"]


def bound_jobs(store) -> dict[str, tuple[str, int]]:
    """Only jobs materialized for this definition and revision belong to the user's confirmation."""
    with store.read_connection() as conn:
        return {key: (identifier, revision) for key, identifier, revision in conn.execute(
            "SELECT job_id, definition_id, revision FROM agent_trigger_jobs"
        )}


def _confirmed(item, job, payload, links) -> bool:
    return bool(
        item and job and job["executor"] == EXECUTOR and item["enabled"] and not item["deleted"]
        and links.get(job["id"]) == (item["id"], item["revision"])
        and _matches(item, payload) and json.loads(job["schedule_json"]) == item["schedule"]
        and json.loads(job["authorities_json"]) == []
    )


class ScheduledMaintenance:
    def __init__(self, path: Path, module, store) -> None:
        self.database, self.module, self.store = path, module, store
        # A newer host revision has to be loaded before it can provide any new actions.
        self._loaded = _declaration(path)
        if self._loaded:
            self._loaded.pop("reason_code")

    def offer(self) -> dict | None:
        if self._loaded:
            current = _declaration(self.database)
            if current and all(current[key] == value for key, value in self._loaded.items()):
                return current
        return None

    def reason(self, config: dict) -> str | None:
        return _reason(config, self.offer())

    def _pause(self, triggers, item: dict) -> None:
        try:
            triggers.update(item["id"], expected_version=item["version"], changes={"enabled": False})
        except self.module.DefinitionConflict:
            pass  # A newer decision wins. The old definition still cannot run in this round.

    def runnable(self, store, jobs: list[dict]) -> list[dict]:
        """Retain the user's schedule on uninstall. Only the current confirmed revision may run."""
        triggers = self.module.AgentTriggers(store)
        selected = {t["id"]: t for t in triggers.list() if t["executor"] == EXECUTOR and t["enabled"]}
        if not selected:
            return []
        offer = self.offer()
        allowed = {}
        for identifier, item in selected.items():
            if _reason(item, offer):
                self._pause(triggers, item)
            else:
                allowed[identifier] = item
        ready = []
        links = bound_jobs(store)
        for job in jobs:
            payload = json.loads(job["payload_json"])
            trigger = payload.get("_agent_trigger") if isinstance(payload, dict) else None
            if isinstance(trigger, dict) and isinstance(trigger.get("id"), str):
                item = allowed.get(trigger["id"])
                if _confirmed(item, job, payload, links):
                    ready.append(job)
        return ready

    def execute(self, payload: dict, _timeout: int, context):
        """Check consent and the installed source again at dispatch, even after a successful selection."""
        result = self.module.ExecutionResult
        store = self.store()
        triggers = self.module.AgentTriggers(store)
        links = bound_jobs(store)
        identifier = links.get(context.job_id, (None, None))[0]
        selected = next((item for item in triggers.list() if item["id"] == identifier), None)
        job = next((j for j in store.list_jobs() if j["id"] == context.job_id), None)
        if not _confirmed(selected, job, payload, links) or json.loads(job["payload_json"]) != payload:
            return result("failed", error="maintenance_not_confirmed")
        reason = self.reason(selected)
        if reason:
            self._pause(triggers, selected)
            return result("failed", error=reason)
        _, reason = snapshot_status(self.database)
        if reason:
            return result("failed", error=reason)
        return result("succeeded", output='{"checked":true}')


def _matches(item: dict, payload: dict) -> bool:
    return valid_order(item) and payload == {
        **item["payload"], "agent_id": item["agent_id"],
        "_agent_trigger": {"id": item["id"], "revision": item["revision"], "kind": item["schedule"]["kind"]},
    }
