"""Local command and delivery receipt for one explicitly selected Telegram consumer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from mile201.blueprints import ROLE_SLOT
from mile201.gui_chat import SLOT

MANAGED_SLOT = "telegram_inbox"
ACTIONS = ("chat", "create_task", "list_tasks")
_HEX = re.compile("[0-9a-f]{32}")


def unique_fields(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError("duplicate_field")
        values[key] = value
    return values


def _private_file(directory: Path, name: str) -> Path:
    path = directory / name
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("invalid_local_file")
    return path


@dataclass(frozen=True, repr=False)
class Settings:
    directory: Path
    port: int
    owner: str
    bot_id: int
    device_id: str
    slot: str
    permissions: tuple[str, ...]

    @classmethod
    def load(cls, directory: Path) -> Settings:
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("missing_directory")
        info = directory.stat()
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            raise ValueError("private_directory_required")
        data = json.loads(_private_file(directory, "settings.json").read_bytes(), object_pairs_hook=unique_fields)
        if not isinstance(data, dict) or set(data) != {"port", "owner", "bot_id", "device_id", "slot", "permissions"}:
            raise ValueError("invalid_settings")
        settings = cls(directory, **{**data, "permissions": tuple(data["permissions"])})
        rights = settings.permissions
        if not (
            type(settings.port) is int and 1 <= settings.port <= 65535
            and type(settings.bot_id) is int and 0 < settings.bot_id < 2**52
            and isinstance(settings.owner, str) and re.fullmatch("[1-9][0-9]{0,15}", settings.owner)
            and int(settings.owner) < 2**52 and _HEX.fullmatch(settings.device_id)
            and (settings.slot == SLOT or ROLE_SLOT.fullmatch(settings.slot)
                 or (settings.slot == MANAGED_SLOT and rights == ("chat",)))
            and isinstance(data["permissions"], list) and rights and len(set(rights)) == len(rights)
            and set(rights) <= set(ACTIONS)
        ):
            raise ValueError("invalid_settings")
        return settings

    @property
    def binding(self) -> str:
        value = json.dumps([self.port, self.bot_id, self.owner, self.device_id], separators=(",", ":"))
        return hashlib.sha256(value.encode()).hexdigest()

    def new_chat(self) -> str:
        return f"slot:{self.slot}:{uuid.uuid4().hex}"


@contextmanager
def exclusive(directory: Path):
    # This file represents process ownership only. SQLite releases the lock on exit.
    with closing(sqlite3.connect(_private_file(directory, "telegram.lock"), timeout=0)) as gate:
        gate.execute("BEGIN EXCLUSIVE")
        yield


def local_status(settings: Settings):
    if not _private_file(settings.directory, "telegram-receipt.sqlite3").exists():
        return {"state": "not_started"}
    with journal(settings) as receipt:
        return receipt.status()


@contextmanager
def journal(settings: Settings, *, create=False):
    """Keep the one delivery cursor outside the host database. Never store message content."""
    path = _private_file(settings.directory, "telegram-receipt.sqlite3")
    initialize = create and not path.exists()
    mode = "rwc" if initialize else "rw"
    with closing(sqlite3.connect(f"{path.absolute().as_uri()}?mode={mode}", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        if initialize:
            with db:
                db.execute(
                    "CREATE TABLE receipt (id INTEGER PRIMARY KEY CHECK(id=1), "
                    "binding TEXT NOT NULL, chat TEXT NOT NULL, last_update INTEGER NOT NULL, "
                    "action TEXT NOT NULL, pending TEXT NOT NULL)"
                )
                db.execute(
                    "INSERT INTO receipt VALUES (1, ?, ?, 0, '', '')",
                    (settings.binding, settings.new_chat()),
                )
        row = db.execute("SELECT * FROM receipt WHERE id=1").fetchone()
        if row is None or row["binding"] != settings.binding:
            raise ValueError("different_binding")
        if not (
            type(row["last_update"]) is int and 0 <= row["last_update"] < 2**52
            and row["action"] in (*ACTIONS, "new_chat", "help", "disabled", "skip", "assignment_time", "")
            and (row["pending"] == "" or _HEX.fullmatch(row["pending"]))
        ):
            raise ValueError("invalid_receipt")
        yield Receipt(db, settings)


class Receipt:
    def __init__(self, db: sqlite3.Connection, settings: Settings):
        self.db = db
        self.settings = settings

    def current(self):
        return self.db.execute("SELECT * FROM receipt WHERE id=1").fetchone()

    def status(self):
        row = self.current()
        if row["pending"]:
            return {"state": "pending", "receipt": row["pending"], "action": row["action"]}
        return {"state": "clear"}

    def begin(self, number: int, action: str) -> tuple[str, str]:
        row = self.current()
        chat = row["chat"]
        if action == "new_chat" or not re.fullmatch(f"slot:{self.settings.slot}:[0-9a-f]{{32}}", chat):
            chat = self.settings.new_chat()
        pending = uuid.uuid4().hex
        with self.db:
            saved = self.db.execute(
                "UPDATE receipt SET chat=?, last_update=?, action=?, pending=? WHERE id=1 AND pending=''",
                (chat, number, action, pending),
            )
            if saved.rowcount != 1:
                raise RuntimeError("unresolved_update")
        return chat, pending

    def finish(self, pending: str):
        if not _HEX.fullmatch(pending):
            raise ValueError("invalid_receipt")
        with self.db:
            saved = self.db.execute("UPDATE receipt SET pending='' WHERE id=1 AND pending=?", (pending,))
            if saved.rowcount != 1:
                raise ValueError("not_pending")
