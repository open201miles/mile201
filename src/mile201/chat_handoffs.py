"""An explicit task for one agent, never the chat transcript or an inferred instruction."""

import hashlib
import json
import sqlite3

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

PATH = "/api/chat-control/handoffs"
TABLE = """CREATE TABLE gui_chat_handoffs (
    chat_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    generation TEXT NOT NULL UNIQUE REFERENCES device_agent_runs(generation),
    request_digest TEXT NOT NULL,
    current_generation TEXT NOT NULL UNIQUE REFERENCES device_agent_runs(generation),
    profile_version INTEGER NOT NULL,
    task_version INTEGER NOT NULL,
    retry_pending INTEGER NOT NULL DEFAULT 0 CHECK(retry_pending IN (0, 1)),
    PRIMARY KEY (chat_id, sequence),
    FOREIGN KEY (chat_id, sequence) REFERENCES gui_chat_turns(chat_id, sequence)
)"""


def check_schema(conn: sqlite3.Connection, version: int) -> bool:
    # Losing a receipt would make it possible to run the same handoff twice.
    entry = conn.execute("SELECT type, sql FROM sqlite_master WHERE name='gui_chat_handoffs'").fetchone()
    if entry is None:
        return version < 15
    if entry["type"] != "table" or entry["sql"] != TABLE:
        return False
    return version >= 15 or conn.execute("SELECT 1 FROM gui_chat_handoffs LIMIT 1").fetchone() is None


class Handoff(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    chat_id: str = Field(min_length=1, max_length=120)
    sequence: int = Field(ge=1, le=2_147_483_647)
    blueprint_id: int = Field(ge=1, le=2_147_483_647)
    blueprint_version: int = Field(ge=1, le=2_147_483_647)
    configuration_version: str = Field(pattern=r"^[a-f0-9]{64}$")
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(default="", max_length=12_000)
    confirm_shared_task: bool

    def digest(self) -> str:
        # A retry remains identifiable even after normal edits to the shared task.
        fields = [self.blueprint_id, self.blueprint_version, self.configuration_version, self.title.strip(), self.description]
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


# The original receipt never moves. A new execution can be associated with it
# only by the automatic worker taking an unchanged, explicitly scheduled retry.
COLUMNS = """h.generation, r.blueprint_id, r.task_id, r.state, r.error_code,
    h.current_generation, f.state AS follow_state, f.error_code AS follow_code,
    (h.retry_pending=1 AND tsk.status='open' AND tsk.version=h.task_version
     AND p.profile_version=h.profile_version AND p.auto_work=1) AS pending"""
JOINS = """LEFT JOIN device_agent_runs r ON r.generation=h.generation
    LEFT JOIN device_agent_runs f ON f.generation=h.current_generation
        AND f.task_id=r.task_id AND f.blueprint_id=r.blueprint_id
    LEFT JOIN device_agent_profiles p ON p.blueprint_id=r.blueprint_id
    LEFT JOIN tasks tsk ON tsk.id=r.task_id"""


def plan_retry(conn: sqlite3.Connection, generation: str, updated: dict | None) -> None:
    if updated is not None and updated["status"] == "open":
        conn.execute(
            """UPDATE gui_chat_handoffs SET retry_pending=1, task_version=?
               WHERE current_generation=? AND task_version=? AND retry_pending=0""",
            (updated["version"], generation, updated["version"] - 1),
        )


def claim_retry(conn: sqlite3.Connection, run: dict, task_version: int) -> None:
    """Only an uninterrupted chain of the same task and profile can return to this chat."""
    conn.execute(
        """UPDATE gui_chat_handoffs SET retry_pending=0, task_version=?, current_generation=?
           WHERE retry_pending=1 AND task_version=? AND current_generation IN (
             SELECT r.generation FROM device_agent_runs r JOIN device_agent_profiles p USING(blueprint_id)
             WHERE r.task_id=? AND r.blueprint_id=? AND r.state IN ('blocked','interrupted')
               AND p.auto_work=1 AND p.profile_version=gui_chat_handoffs.profile_version
           )""",
        (task_version + 1, run["generation"], task_version, run["task_id"], run["blueprint_id"]),
    )


def progress(row: sqlite3.Row) -> dict:
    if row["task_id"] is None or row["follow_state"] is None:
        raise HTTPException(503, "gui_chat_handoff_unavailable")
    extra = {"retry_pending": True} if row["pending"] else {}
    if row["current_generation"] != row["generation"]:
        extra["follow_up"] = {
            "agent_id": f"system-blueprint-{row['blueprint_id']}", "task_id": row["task_id"],
            "run": row["current_generation"], "state": row["follow_state"], "reason_code": row["follow_code"],
        }
    return extra


def run_context(conn: sqlite3.Connection, generation: str) -> dict:
    row = conn.execute(
        f"""SELECT {COLUMNS} FROM gui_chat_handoffs h {JOINS}
            WHERE h.generation=? OR h.current_generation=?""", (generation, generation),
    ).fetchone()
    if row is None:
        return {}
    if row["generation"] != generation:
        return {"handoff_origin": row["generation"]}
    return progress(row)


def receipt(row: sqlite3.Row) -> dict:
    return {"agent_id": f"system-blueprint-{row['blueprint_id']}", "task_id": row["task_id"],
            "run": row["generation"], "state": row["state"], "reason_code": row["error_code"], **progress(row)}


def prior(conn: sqlite3.Connection, stored_id: str, body: Handoff, binding: str) -> dict | None:
    row = conn.execute(
        f"""SELECT t.binding, h.request_digest, {COLUMNS}
           FROM gui_chat_turns t LEFT JOIN gui_chat_handoffs h USING(chat_id, sequence)
           {JOINS}
           WHERE t.chat_id=? AND t.sequence=?""", (stored_id, body.sequence),
    ).fetchone()
    if row is None or row["binding"] != binding:
        raise HTTPException(404, "gui_chat_turn_not_found")
    if row["generation"] is None:
        return None
    if row["request_digest"] != body.digest():
        raise HTTPException(409, "gui_chat_turn_already_handed_off")
    return receipt(row)
