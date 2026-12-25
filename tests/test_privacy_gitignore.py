"""Privacy and data-leak protection contract tests for .gitignore."""

from __future__ import annotations

import fnmatch
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GITIGNORE = ROOT / ".gitignore"

REQUIRED_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.secret",
    "*.token",
    "credentials",
    "id_rsa",
    "id_ed25519",
    "*.docx",
    "*.doc",
    "*.pdf",
    "*.xlsx",
    "*.pptx",
    "*.odt",
    "*.eml",
    "*.msg",
    "/user/",
    "/data/",
    "/exports/",
    "*conflicted copy*",
)

MUST_IGNORE_SAMPLES = (
    ".env",
    ".env.local",
    "config/.env",
    "certs/server.pem",
    "keys/private.key",
    "certs/client.p12",
    "certs/client.pfx",
    "auth/api.secret",
    "auth/session.token",
    "credentials",
    "credentials.json",
    "credentials_local.json",
    "secrets.json",
    "token.json",
    "id_rsa",
    "id_rsa.pub",
    "id_ed25519",
    "report.docx",
    "docs/draft.doc",
    "docs/template.docm",
    "docs/template.dotx",
    "exports/summary.pdf",
    "sheet.xlsx",
    "sheet.xls",
    "slides.pptx",
    "slides.ppt",
    "notes.odt",
    "sheet.ods",
    "slides.odp",
    "mail/inbox.eml",
    "mail/archive.msg",
    "mail/all.mbox",
    "user/profile.json",
    "data/runtime.json",
    "exports/dump.csv",
    "logs/run.log",
    "backups/snapshot.tar",
    "notes (conflicted copy).md",
    "notes (Konfliktkopie).txt",
    "config.sync-conflict-20260101.json",
)

FORBIDDEN_SUFFIXES = frozenset(
    {
        ".docx",
        ".doc",
        ".docm",
        ".dotx",
        ".pdf",
        ".xlsx",
        ".xls",
        ".xlsm",
        ".pptx",
        ".ppt",
        ".odt",
        ".ods",
        ".odp",
        ".eml",
        ".msg",
        ".mbox",
        ".env",
        ".pem",
        ".p12",
        ".pfx",
        ".key",
        ".secret",
        ".token",
    }
)

FORBIDDEN_NAMES = frozenset({"credentials", "id_rsa", "id_ed25519", "token.json"})
FORBIDDEN_TOP_DIRS = frozenset({"user", "data", "exports"})


def _has_git_repo() -> bool:
    return (ROOT / ".git").exists() and shutil.which("git") is not None


def _active_gitignore_patterns() -> list[str]:
    lines: list[str] = []
    for raw in GITIGNORE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        lines.append(line)
    return lines


def _matches_gitignore_fallback(rel_path: str, patterns: list[str]) -> bool:
    parts = rel_path.split("/")
    name = parts[-1]
    for pattern in patterns:
        if pattern.startswith("/") and pattern.endswith("/"):
            target_dir = pattern.strip("/")
            if len(parts) > 1 and parts[0] == target_dir:
                return True
        elif pattern.startswith("/"):
            anchored = pattern.lstrip("/")
            if fnmatch.fnmatchcase(rel_path, anchored):
                return True
        elif pattern.endswith("/"):
            target_dir = pattern.rstrip("/")
            if target_dir in parts[:-1]:
                return True
        else:
            if fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(rel_path, pattern):
                return True
    return False


def _tracked_files() -> list[str]:
    if _has_git_repo():
        result = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "-z"],
            capture_output=True,
            check=True,
        )
        return [entry.decode("utf-8") for entry in result.stdout.split(b"\0") if entry]
    skip_dirs = {".git", ".venv", "venv", "__pycache__", "dist", "build", ".pytest_cache", ".ruff_cache"}
    files: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in skip_dirs for part in rel.parts):
            continue
        files.append(rel.as_posix())
    return files


def test_gitignore_declares_required_privacy_patterns() -> None:
    patterns = set(_active_gitignore_patterns())
    missing = [pat for pat in REQUIRED_PATTERNS if pat not in patterns]
    assert not missing, f"Missing required privacy patterns in .gitignore: {missing}"


def test_gitignore_blocks_sensitive_paths() -> None:
    if _has_git_repo():
        # Use binary NUL-delimited stdin so Windows CRLF translation does not corrupt pathnames.
        payload = b"\0".join(sample.encode("utf-8") for sample in MUST_IGNORE_SAMPLES) + b"\0"
        result = subprocess.run(
            ["git", "-C", str(ROOT), "check-ignore", "--no-index", "--stdin", "-z"],
            input=payload,
            capture_output=True,
            check=False,
        )
        assert result.returncode in (0, 1), f"git check-ignore failed: {result.stderr.decode('utf-8', 'replace')}"
        ignored = {entry.decode("utf-8") for entry in result.stdout.split(b"\0") if entry}
        unignored = [sample for sample in MUST_IGNORE_SAMPLES if sample not in ignored]
    else:
        patterns = _active_gitignore_patterns()
        unignored = [sample for sample in MUST_IGNORE_SAMPLES if not _matches_gitignore_fallback(sample, patterns)]
    assert not unignored, f"Sensitive paths not ignored by .gitignore: {unignored}"


def test_no_sensitive_files_tracked_in_repo() -> None:
    violations: list[str] = []
    for rel_path in _tracked_files():
        parts = rel_path.split("/")
        name = parts[-1]
        lower_name = name.lower()
        suffix = Path(lower_name).suffix
        if (
            suffix in FORBIDDEN_SUFFIXES
            or lower_name in FORBIDDEN_NAMES
            or lower_name == ".env"
            or lower_name.startswith((".env.", "id_rsa.", "id_ed25519."))
            or (len(parts) > 1 and parts[0] in FORBIDDEN_TOP_DIRS)
        ):
            violations.append(rel_path)
    assert not violations, f"Forbidden sensitive files tracked in repo: {violations}"


def test_no_tracked_files_conflict_with_gitignore() -> None:
    if not _has_git_repo():
        return
    result = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "-i", "-c", "--exclude-standard", "-z"],
        capture_output=True,
        check=True,
    )
    ignored_tracked = [entry.decode("utf-8") for entry in result.stdout.split(b"\0") if entry]
    assert not ignored_tracked, f"Tracked files now match .gitignore rules: {ignored_tracked}"
