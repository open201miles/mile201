"""Resolve an assignment exactly once, under the writer lock of its task."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3

AGENT_ID = re.compile(r"system-blueprint-[0-9]+")


class AgentDirectory:
    """An ID is global. Alias matching includes every paired device in the workspace."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.ids: set[str] = set()
        self.aliases: dict[str, set[str]] = {}
        self.complete = True
        for row in conn.execute(
            """SELECT p.blueprint_id, p.blueprint_version, p.display_name, r.snapshot_json, r.snapshot_sha256
               FROM device_agent_profiles p JOIN device_blueprints b ON b.id=p.blueprint_id
               JOIN device_credentials d ON d.id=b.device_id
               LEFT JOIN device_blueprint_revisions r
                 ON r.blueprint_id=p.blueprint_id AND r.version=p.blueprint_version
               WHERE b.deleted=0 AND d.revoked_at IS NULL"""
        ):
            key = f"system-blueprint-{row['blueprint_id']}"
            self.ids.add(key)
            raw = row["snapshot_json"]
            try:
                valid = isinstance(raw, str) and hashlib.sha256(raw.encode()).hexdigest() == row["snapshot_sha256"]
                data = json.loads(raw) if valid else {}
                if (not isinstance(data, dict) or data.get("id") != row["blueprint_id"]
                        or data.get("version") != row["blueprint_version"]
                        or not all(isinstance(data.get(k), str) and data[k].strip() for k in ("name", "title"))):
                    self.complete = False
                    continue
            except (ValueError, RecursionError):
                self.complete = False
                continue
            labels = (row["display_name"],) if row["display_name"] else (data["name"], data["title"])
            for label in labels:
                alias = label.strip().casefold()
                if not AGENT_ID.fullmatch(alias):
                    self.aliases.setdefault(alias, set()).add(key)

    def bind(self, label: str, kind: str | None = None) -> tuple[str, str]:
        if kind == "text":
            return label, kind
        if kind == "agent":
            if label not in self.ids:
                raise ValueError("agent_assignment_id_required")
            return label, kind
        if kind is not None:
            raise ValueError("agent_assignment_kind_invalid")
        # Pre-kind clients supplied either an ID or free text. Never resolve a free label
        # a second time, even if a different device later registers or removes an agent.
        normalized = label.casefold()
        if normalized in self.ids:
            return normalized, "agent"
        matches = self.aliases.get(normalized)
        if not matches:
            return label, "text"
        if len(matches) != 1 or not self.complete:
            return label, "ambiguous"
        return next(iter(matches)), "agent"


def migrate_assignments(conn: sqlite3.Connection, now: str) -> None:
    conn.execute("""ALTER TABLE tasks ADD COLUMN assignee_kind TEXT NOT NULL DEFAULT 'text'
                    CHECK(assignee_kind IN ('text', 'agent', 'ambiguous'))""")
    directory = AgentDirectory(conn)
    rows = conn.execute("""SELECT id, assignee FROM tasks
                           WHERE status NOT IN ('done', 'cancelled') AND assignee != ''""").fetchall()
    for row in rows:
        bound, kind = directory.bind(row["assignee"].strip())
        if kind == "text":
            continue
        if bound == row["assignee"]:
            conn.execute("UPDATE tasks SET assignee_kind=? WHERE id=?", (kind, row["id"]))
        else:
            conn.execute("""UPDATE tasks SET assignee=?, assignee_kind=?, version=version+1, updated_at=?
                            WHERE id=?""", (bound, kind, now, row["id"]))
