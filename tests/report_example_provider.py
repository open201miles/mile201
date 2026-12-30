"""Copy of examples/example_report_provider.py from open201miles/report-forge (MIT), which the package does not ship.

It shows the whole contract without a model or a network: ``prepare`` checks the
operator's mode consent, ``finish`` checks the confirmation and renders a Word
file through the host's template port, ``status`` and ``cleanup`` follow the run.
It keeps runs in memory and is not meant for real reports.

A real package registers two entry points under the same name::

    [project.entry-points."ellmos.report_providers"]
    example = "my_package:create_provider"
    [project.entry-points."ellmos.report_host_dependencies"]
    example = "my_package:create_host_dependencies"
"""
from __future__ import annotations

import hashlib
import io
import secrets
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from docx import Document
from report_forge.host import SCHEMA

TEMPLATE_ID = "example-template"
SOURCE_REF = "src_" + "a" * 48
SOURCE_TEXT = "The invented garden group planted twelve invented herbs."
SOURCE_REVISION = hashlib.sha256(SOURCE_TEXT.encode("utf-8")).hexdigest()
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _template() -> bytes:
    document = Document()
    document.add_heading("Invented activity report", level=1)
    document.add_paragraph("Period: {{PERIOD}}")
    document.add_paragraph("{{SUMMARY}}")
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


TEMPLATE = _template()
TEMPLATE_REVISION = hashlib.sha256(TEMPLATE).hexdigest()


class ArtifactStore:
    """Opaque references to files in one directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    def path(self, artifact_ref: str) -> Path:
        return self.directory / f"{artifact_ref}.docx"

    def put(self, run_id: str, content: bytes, media_type: str) -> dict[str, str]:
        artifact_ref = f"art_{secrets.token_hex(16)}"
        self.path(artifact_ref).write_bytes(content)
        return {"artifact_ref": artifact_ref, "content_sha256": hashlib.sha256(content).hexdigest()}

    def delete(self, run_id: str, artifact_ref: str) -> bool:
        self.path(artifact_ref).unlink(missing_ok=True)
        return True


class Confirmations:
    """Stands in for the operator: a confirmation is good once, for exactly one binding."""

    def __init__(self) -> None:
        self._issued: dict[str, dict] = {}

    def confirm(self, binding: dict) -> str:
        """In a real provider only an operator-facing path may call this."""
        ref = f"ok_{secrets.token_hex(16)}"
        self._issued[ref] = dict(binding)
        return ref

    def verify_confirmation(self, ref: str, binding: dict) -> dict:
        issued = self._issued.pop(ref, None)
        ok = issued is not None and all(binding.get(key) == value for key, value in issued.items())
        expiry = binding.get("expires_at") or (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        return {
            "verified": ok, "operator_confirmed": ok, "binding": binding,
            "proof_ref": ref, "expires_at": expiry,
        }


class _Templates:
    def resolve(self, template_id: str, *, expected_revision: str) -> dict:
        return {
            "available": template_id == TEMPLATE_ID, "content": TEMPLATE,
            "revision": TEMPLATE_REVISION, "media_type": DOCX,
        }


class ExampleProvider:
    def __init__(self, ports: dict) -> None:
        self._word = ports.get("word_template")
        self._confirm = ports.get("operator_confirmation")
        self._runs: dict[str, dict] = {}
        if self._word is not None:
            self._word.bind_resolver(_Templates())

    @property
    def _ready(self) -> bool:
        return self._word is not None and self._confirm is not None

    def capabilities(self) -> dict:
        local = {"available": True} if self._ready else {"available": False, "reason_code": "provider_not_configured"}
        closed = {"available": False, "reason_code": "provider_route_unverified"}
        return {
            "schema": SCHEMA, "available": self._ready, "modes": ["local"] if self._ready else [],
            "watcher_available": False,
            "mode_statuses": {"local": local, "cloud": closed, "hybrid": closed},
        }

    def _blocked(self, request: dict, reason: str) -> dict:
        fields = dict.fromkeys(("run_id", "preview_ref", "expires_at", "source_revision", "template_revision"))
        return {
            **fields, "schema": SCHEMA, "status": "blocked", "source_count": 0, "reason_code": reason,
            "request_digest": request["mode_consent"]["request_digest"],
        }

    async def prepare(self, request: dict) -> dict:
        consent = request["mode_consent"]
        if not self._ready or request["mode"] != "local":
            return self._blocked(request, "provider_not_configured")
        if request["source_refs"] != [SOURCE_REF] or request["template_id"] != TEMPLATE_ID:
            return self._blocked(request, "provider_source_unavailable")
        try:
            await self._confirm.verify_confirmation(consent["consent_ref"], {
                "action": "report.mode_consent", "request_id": request["request_id"],
                "request_digest": consent["request_digest"], "subject_ref": request["subject_ref"],
                "mode": request["mode"], "template_id": request["template_id"],
                "expires_at": consent["expires_at"],
            })
        except RuntimeError:
            return self._blocked(request, "provider_consent_denied")
        run_id = f"run_{secrets.token_hex(12)}"
        self._runs[run_id] = {
            "digest": consent["request_digest"], "preview": f"pre_{secrets.token_hex(12)}",
            "period": f"{request['period_start']} to {request['period_end']}", "refs": [],
            "status": "prepared",
        }
        return {
            "schema": SCHEMA, "run_id": run_id, "status": "prepared",
            "preview_ref": self._runs[run_id]["preview"],
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
            "request_digest": consent["request_digest"], "source_revision": SOURCE_REVISION,
            "template_revision": TEMPLATE_REVISION, "source_count": 1, "reason_code": None,
        }

    def _result(self, run_id: str, status: str, reason: str, refs: list) -> dict:
        return {
            "schema": SCHEMA, "run_id": run_id, "status": status,
            "effect": "completed" if status == "draft" else "none", "reason_code": reason,
            "artifact_refs": list(refs), "review_required": True,
        }

    async def finish(self, run_id: str, approval: dict) -> dict:
        run = self._runs.get(run_id)
        if run is None or run["status"] != "prepared" or approval["preview_ref"] != run["preview"]:
            return self._result(run_id, "blocked", "provider_run_not_found", [])
        try:
            await self._confirm.verify_confirmation(approval["consent_ref"], {
                "action": "report.finish", "run_id": run_id, "preview_ref": run["preview"],
                "request_digest": run["digest"], "mode": "local",
            })
            drafted = await self._word.render_draft(
                "example.report.v1", {"PERIOD": run["period"], "SUMMARY": SOURCE_TEXT},
                TEMPLATE_ID, TEMPLATE_REVISION, run_id=run_id,
            )
        except RuntimeError:
            return self._result(run_id, "blocked", "provider_finish_denied", [])
        run.update(status="draft", refs=[drafted["artifact_ref"]])
        return self._result(run_id, "draft", "draft_created", run["refs"])

    def status(self, run_id: str) -> dict:
        run = self._runs.get(run_id)
        result = {"schema": SCHEMA, "run_id": run_id, "status": run["status"] if run else "unknown",
                  "review_required": True}
        if run and run["status"] == "draft":
            result["artifact_refs"] = list(run["refs"])
        return result

    async def cleanup(self, run_id: str, approval: dict) -> dict:
        run = self._runs.get(run_id)
        blocked = {"schema": SCHEMA, "run_id": run_id, "status": "blocked",
                   "reason_code": "provider_cleanup_denied", "sources_retained": True}
        if run is None:
            return blocked
        try:
            await self._confirm.verify_confirmation(approval["consent_ref"], {
                "action": "report.cleanup", "run_id": run_id, "request_digest": run["digest"],
                "delete_sources": False,
            })
        except RuntimeError:
            return blocked
        done = await self._word.delete_run_artifacts(run_id, run["refs"])
        run.update(status="cleaned" if done["complete"] else "cleanup_failed", refs=[])
        return {"schema": SCHEMA, "run_id": run_id, "status": run["status"], "sources_retained": True}


def create_provider(ports: dict) -> ExampleProvider:
    return ExampleProvider(ports)


def create_host_dependencies(directory: Path | None = None) -> dict:
    target = Path(directory) if directory else Path(tempfile.mkdtemp(prefix="report-example-"))
    return {"word_template": {"artifact_store": ArtifactStore(target)}, "operator_confirmation": Confirmations()}
