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


def receipt(row: sqlite3.Row) -> dict:
    if row["task_id"] is None:
        raise HTTPException(503, "gui_chat_handoff_unavailable")
    return {"agent_id": f"system-blueprint-{row['blueprint_id']}", "task_id": row["task_id"],
            "run": row["generation"], "state": row["state"], "reason_code": row["error_code"]}


def prior(conn: sqlite3.Connection, stored_id: str, body: Handoff, binding: str) -> dict | None:
    row = conn.execute(
        """SELECT t.binding, h.request_digest, h.generation, r.blueprint_id, r.task_id, r.state, r.error_code
           FROM gui_chat_turns t LEFT JOIN gui_chat_handoffs h USING(chat_id, sequence)
           LEFT JOIN device_agent_runs r ON r.generation=h.generation
           WHERE t.chat_id=? AND t.sequence=?""", (stored_id, body.sequence),
    ).fetchone()
    if row is None or row["binding"] != binding:
        raise HTTPException(404, "gui_chat_turn_not_found")
    if row["generation"] is None:
        return None
    if row["request_digest"] != body.digest():
        raise HTTPException(409, "gui_chat_turn_already_handed_off")
    return receipt(row)
