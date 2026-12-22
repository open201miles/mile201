"""Read aggregate counts only from a local, static migration snapshot."""

import sqlite3
import stat
from contextlib import closing
from pathlib import Path


def _snapshot_stamp(snapshot: Path) -> tuple[int, ...] | None:
    info = snapshot.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size < 512
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or snapshot.parent.resolve(strict=True) != snapshot.parent):
        return None
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            Path(f"{snapshot}{suffix}").lstat()  # A dangling symlink is also a sidecar.
        except FileNotFoundError:
            continue
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def personal_counts(state: Path) -> dict[str, int] | None:
    snapshot = state / "persoenliches.db"
    try:
        before = _snapshot_stamp(snapshot)
        if before is None:
            return None
        # immutable=1 ignores a live exclusive lock. Normal WAL readers can create sidecars
        # even with mode=ro. Avoid shared memory before touching the database, and reject WAL.
        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro", uri=True, timeout=0)) as db:
            if db.execute("PRAGMA locking_mode = EXCLUSIVE").fetchone() != ("exclusive",):
                return None
            db.execute("PRAGMA trusted_schema = OFF")
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                return None
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            if pages * db.execute("PRAGMA page_size").fetchone()[0] != before[2]:
                return None
            tables = db.execute(
                "SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN ('contacts','abo_subscriptions','steuer_dokumente')"
                " AND sql LIKE 'CREATE TABLE %'"
            ).fetchone()[0]
            if tables != 3:
                return None
            contacts, subscriptions, tax_documents = db.execute(
                "SELECT (SELECT count(*) FROM contacts), (SELECT count(*) FROM abo_subscriptions), "
                "(SELECT count(*) FROM steuer_dokumente)"
            ).fetchone()
            if _snapshot_stamp(snapshot) != before:
                return None
            return {"contacts": contacts, "subscriptions": subscriptions, "tax_documents": tax_documents}
    except (OSError, RuntimeError, sqlite3.Error):
        return None
