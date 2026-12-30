"""Read the latest snapshot receipts for an explicitly selected local workspace."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

BACKUP_MISSING = "backup_provider_not_configured"
_LIMIT = 8192
_MAX_AGE = timedelta(hours=48)


def _unique(pairs):
    document = {}
    for key, value in pairs:
        if key in document:
            raise ValueError
        document[key] = value
    return document


def _plain(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError
    return info


def _timestamp(root: Path, source: Path, now: datetime) -> datetime:
    receipt = root / (source.stem + ".heartbeat.json")
    before = _plain(receipt)
    if not 0 < before.st_size <= _LIMIT:
        raise ValueError
    with receipt.open("rb") as stream:
        current = os.fstat(stream.fileno())
        if not os.path.samestat(before, current) or current.st_size != before.st_size:
            raise ValueError
        raw = stream.read(_LIMIT + 1)
    if len(raw) != before.st_size or not os.path.samestat(before, _plain(receipt)):
        raise ValueError
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if (not isinstance(data, dict) or set(data) != {"name", "db", "integrity", "bytes", "snapshot", "utc"}
            or data["name"] != source.stem or data["db"] != str(source) or data["integrity"] != "ok"
            or type(data["bytes"]) is not int or data["bytes"] <= 0):
        raise ValueError
    match = re.fullmatch(re.escape(source.stem) + r"\.(\d{8}T\d{6}Z)\.db", data["snapshot"])
    if not match or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", data["utc"]):
        raise ValueError
    started = datetime.strptime(match[1], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    finished = datetime.fromisoformat(data["utc"])
    if (not started <= finished <= now or finished - started > timedelta(hours=24)
            or _plain(root / data["snapshot"]).st_size != data["bytes"]):
        raise ValueError
    return finished


def backup_configuration(database: Path | None) -> tuple[tuple[Path, list[str]] | None, str | None]:
    """Check configuration without accessing the directory or any data."""
    location = os.environ.get("MILE201_BACKUP_DIR")
    if not location:
        return None, BACKUP_MISSING
    if not database:
        return None, "backup_configuration_invalid"
    root = Path(location)
    names = os.environ.get("MILE201_BACKUP_DATABASES", database.name).split(",")
    if (not root.is_absolute() or location.startswith(("\\\\", "//")) or ".." in root.parts
            or not 1 <= len(names) <= 16 or len(set(n.casefold() for n in names)) != len(names)
            or database.name not in names
            or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,100}\.db", n) for n in names)):
        return None, "backup_configuration_invalid"
    return (root, names), None


def snapshot_status(database: Path | None) -> tuple[dict | None, str | None]:
    """Never scan a directory or open a database. Show complete, fresh sets only."""
    configured, reason = backup_configuration(database)
    if configured is None:
        return None, reason
    root, names = configured
    try:
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError
        now = datetime.now(timezone.utc)
        checked = [_timestamp(root, database.with_name(name), now) for name in names]
    except FileNotFoundError:
        return None, "backup_receipt_missing"
    except (OSError, RuntimeError, TypeError, ValueError, OverflowError):
        return None, "backup_receipt_invalid"
    if now - min(checked) > _MAX_AGE:
        return None, "backup_receipt_stale"
    return {
        "source": "snapshot_heartbeat", "backup_count": len(checked),
        "last_backup": max(checked).isoformat(), "oldest_backup": min(checked).isoformat(),
    }, None
