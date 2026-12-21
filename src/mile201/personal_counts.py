"""Read aggregate counts only from a local, static migration snapshot."""

import sqlite3
from contextlib import closing
from pathlib import Path


def personal_counts(state: Path) -> dict[str, int] | None:
    snapshot = state / "persoenliches.db"
    try:
        if not snapshot.is_file() or snapshot.is_symlink():
            return None
        if any(Path(f"{snapshot}{suffix}").exists() for suffix in ("-wal", "-journal")):
            return None
        with closing(sqlite3.connect(f"{snapshot.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA trusted_schema = OFF")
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
            return {"contacts": contacts, "subscriptions": subscriptions, "tax_documents": tax_documents}
    except (OSError, sqlite3.Error):
        return None
