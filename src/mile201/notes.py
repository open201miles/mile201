"""Device-local notes using the public llm-note library."""

from __future__ import annotations

import json
import re
import sqlite3
import stat
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from threading import Lock
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import Path as ApiPath
from starlette.concurrency import run_in_threadpool

from mile201.adapters import AdapterRegistry
from mile201.device_auth import request_device_id

MODULE_ID = "llm-note"
SUPPORTED_VERSION = "1.0.5"
DEVICE_ID = re.compile(r"[a-f0-9]{32}")
MAX_LIMIT = 200
MAX_CONTENT = 16_000
MAX_ID = 2**53 - 1
NoteType = Literal["note", "logbook"]


class NotesUnavailable(RuntimeError):
    """A bounded reason safe to expose to an authenticated client."""


def _is_local_path(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected_type(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        or (not directory and info.st_nlink != 1)
    ):
        raise NotesUnavailable("notes_store_not_local")
    return True


class DeviceNotes:
    def __init__(self, database_path: Path, adapters: AdapterRegistry) -> None:
        self.root = database_path.with_name(database_path.name + ".notes")
        self.module = adapters.get_loaded_module(MODULE_ID)
        self._initialize_lock = Lock()
        if self.module is None:
            self.reason_code = "notes_module_unavailable"
        elif getattr(self.module, "__version__", None) != SUPPORTED_VERSION or not callable(
            getattr(self.module, "NoteStore", None)
        ):
            self.reason_code = "notes_module_incompatible"
        else:
            self.reason_code = None

    def store_for(self, device_id: str, *, create: bool = False):
        if self.reason_code:
            raise NotesUnavailable(self.reason_code)
        if not DEVICE_ID.fullmatch(device_id):
            raise NotesUnavailable("notes_device_scope_invalid")
        device_dir = self.root / device_id
        database = device_dir / "notes.db"
        with self._initialize_lock:
            root_exists = _is_local_path(self.root, directory=True)
            device_exists = root_exists and _is_local_path(device_dir, directory=True)
            if not device_exists:
                if not create:
                    return None
                self.root.mkdir(mode=0o700, exist_ok=True)
                _is_local_path(self.root, directory=True)
                # Finish the store aside, then rename it. A crash on the way leaves a stray draft folder,
                # never a half-made store that would look like lost notes.
                draft = Path(mkdtemp(prefix=f".{device_id}.", dir=self.root))
                try:
                    (draft / database.name).touch(mode=0o600, exist_ok=False)
                    self.module.NoteStore(draft / database.name)
                    draft.rename(device_dir)
                except OSError:
                    if not _is_local_path(device_dir, directory=True):  # Otherwise another process was first.
                        raise
                finally:
                    rmtree(draft, ignore_errors=True)
            if not _is_local_path(database, directory=False):
                raise NotesUnavailable("notes_store_missing")
            # The library constructor provisions a file. Confirm an existing store
            # belongs to this provider before allowing that constructor to open it.
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
                conn.execute("SELECT 1 FROM note_entries LIMIT 1").fetchone()
        return self.module.NoteStore(database)


@contextmanager
def _notes_store():
    try:
        yield
    except NotesUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "notes_store_unavailable") from exc
    except KeyError as exc:
        raise HTTPException(404, "note_not_found") from exc


def _device(request: Request) -> str:
    device_id = request_device_id(request)
    if device_id is None:
        raise HTTPException(401, "device_credential_required")
    return device_id


def _entry(note) -> dict:
    return {
        "id": note.id, "entry_type": note.entry_type, "title": note.title, "content": note.content,
        "category": note.category, "created_at": note.created_at, "is_archived": note.is_archived,
        "source": note.source, "archived_at": note.archived_at, "archived_reason": note.archived_reason,
    }


def _text(value, *, limit: int, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise HTTPException(422, "invalid_note_fields")
    value = value.strip()
    permitted_whitespace = "\n\r\t" if multiline else ""
    if not value or len(value) > limit or any(
        (ord(char) < 32 and char not in permitted_whitespace) or 0x7F <= ord(char) <= 0x9F
        or 0xD800 <= ord(char) <= 0xDFFF for char in value
    ):
        raise HTTPException(422, "invalid_note_fields")
    return value


async def _payload(request: Request, fields: set[str], *, max_bytes: int = 200_000) -> dict:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "notes_json_required")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > max_bytes:
            raise HTTPException(413, "notes_payload_too_large")
        raw.extend(chunk)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "invalid_note_payload") from exc
    if not isinstance(value, dict) or set(value) - fields:
        raise HTTPException(422, "invalid_note_fields")
    return value


def build_notes_router(notes: DeviceNotes) -> APIRouter:
    router = APIRouter(prefix="/api/notes")

    @router.get("")
    def list_notes(
        request: Request,
        entry_type: NoteType | None = None,
        search: str = Query(default="", max_length=200),
        include_archived: bool = False,
        limit: int = Query(default=MAX_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> dict:
        device_id = _device(request)
        filters = {"entry_type": entry_type, "include_archived": include_archived, "limit": limit}
        with _notes_store():
            native = notes.store_for(device_id)
            if native is None:
                entries, stats = [], {"total": 0, "logbook": 0, "archived": 0}
            else:
                entries = native.search(search.strip(), **filters) if search.strip() else native.list_entries(**filters)
                stats = native.stats()
        categories = Counter(note.category for note in entries)
        return {
            "backend": MODULE_ID,
            "entries": [_entry(note) for note in entries],
            "count": len(entries),
            "stats": {key: stats[key] for key in ("total", "logbook", "archived")},
            "categories": [{"name": name, "count": count} for name, count in sorted(categories.items())],
            "pending_migration": False,
            "pending_count": 0,
        }

    @router.post("", status_code=201)
    async def create_note(request: Request) -> dict:
        device_id = _device(request)
        body = await _payload(request, {"entry_type", "category", "title", "content", "source"})
        entry_type = body.get("entry_type", "note")
        if entry_type not in ("note", "logbook") or body.get("source", "web") != "web":
            raise HTTPException(422, "invalid_note_fields")
        title = _text(body.get("title"), limit=240)
        content = _text(body.get("content"), limit=MAX_CONTENT, multiline=True)
        category = _text(body.get("category", "note"), limit=80)

        def persist() -> dict:
            with _notes_store():
                entry = notes.store_for(device_id, create=True).write(
                    content, entry_type=entry_type, category=category, title=title, source="web",
                )
            return {"ok": True, "entry": _entry(entry)}

        return await run_in_threadpool(persist)

    def update_archive(device_id: str, note_id: int, reason: str | None) -> dict:
        with _notes_store():
            store = notes.store_for(device_id)
            if store is None:
                raise KeyError(note_id)
            entry = store.archive(note_id, reason) if reason is not None else store.unarchive(note_id)
        return {"ok": True, "entry": _entry(entry)}

    @router.post("/{note_id}/archive")
    async def archive(request: Request, note_id: int = ApiPath(ge=1, le=MAX_ID)) -> dict:
        device_id = _device(request)
        body = await _payload(request, {"reason"}, max_bytes=4096)
        reason = _text(body.get("reason", "archiviert"), limit=200)
        return await run_in_threadpool(update_archive, device_id, note_id, reason)

    @router.post("/{note_id}/unarchive")
    async def unarchive(request: Request, note_id: int = ApiPath(ge=1, le=MAX_ID)) -> dict:
        device_id = _device(request)
        await _payload(request, set(), max_bytes=4096)
        return await run_in_threadpool(update_archive, device_id, note_id, None)

    return router
