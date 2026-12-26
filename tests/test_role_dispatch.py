"""An installed controller never expands the host's local, tool-free authority."""

import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from mile201 import role_dispatch as control

KEY = "skill:sample:reviewer"
REV = "f" * 40
SNAPSHOT = {"role_bindings": [{"id": KEY, "source_revision": REV, "style": "steps"}]}
ROUTE = {"status": "resolved", "source_ref": KEY, "source_revision": REV, "reason": "explicit", "authority": "none"}
CONFIG = SimpleNamespace(backend="ollama", model="selected")
ARGS = {"agent": "system-blueprint-9", "task": 3, "session": "local-session"}


def test_default_controller_keeps_private_content_out_of_receipts(monkeypatch):
    monkeypatch.delenv("MILE201_ROLE_DISPATCH", raising=False)
    assert control.appoint({}, None, CONFIG, "private", **ARGS) is None
    active = control.appoint(SNAPSHOT, ROUTE, CONFIG, "private", **ARGS)
    assert active.evidence["selector"] == active.evidence["controller"] == "host"
    assert active.evidence["source_ref"] == KEY and active.evidence["source_revision"] == REV
    assert "private" not in repr(active.evidence) and "local-session" not in repr(active.evidence)
    assert control.assignment_view(json.dumps(active.evidence)) == active.evidence
    for invalid in [None, "[]", "{", "{}", json.dumps({**active.evidence, "prompt": "private"})]:
        assert control.assignment_view(invalid) is None
    active.close("completed")


def test_fixed_and_direct_sources_are_distinct(monkeypatch):
    monkeypatch.delenv("MILE201_ROLE_DISPATCH", raising=False)
    pinned = {"module_role_origin": {"module_id": "skill:sample", "role_id": "reviewer", "source_revision": REV},
              "verified_module_role_source": {"skill_id": "sample", "source_revision": REV}}
    fixed = control.appoint(pinned, None, CONFIG, "private", **ARGS)
    direct = control.appoint({**pinned, "direct_source": KEY}, None, CONFIG, "private", **ARGS)
    assert fixed.evidence["reason"] == "fixed_role" and direct.evidence["reason"] == "explicit"
    assert direct.evidence["source_ref"] == KEY == fixed.evidence["source_ref"]
    assert fixed.evidence["id"] != direct.evidence["id"]


@pytest.mark.parametrize("route", [None, {**ROUTE, "source_ref": "x:y"}, {**ROUTE, "source_revision": "a" * 40},
                                   {**ROUTE, "status": "clarify"}, {**ROUTE, "authority": "tools"}])
def test_unbound_selection_is_never_an_assignment(route):
    with pytest.raises(HTTPException) as exc:
        control.appoint(SNAPSHOT, route, CONFIG, "", **ARGS)
    assert exc.value.detail == "agent_role_dispatch_unavailable"


@pytest.mark.parametrize("value", ["missing", "installed"])
def test_missing_or_unrecognized_operator_configuration_is_not_a_fallback(value, monkeypatch):
    monkeypatch.setenv("MILE201_ROLE_DISPATCH", value)
    monkeypatch.setitem(sys.modules, "agents_heart", None)
    with pytest.raises(HTTPException) as exc:
        control.appoint(SNAPSHOT, ROUTE, CONFIG, "", **ARGS)
    assert exc.value.status_code == 503


def test_controller_matches_both_receipts_and_completes_only_once(monkeypatch):
    events = []
    code = str(uuid4())

    def begin(*, event_recorder, **values):
        assert values.pop("mode") == "safe"
        event = dict(values, event="assignment.started", status="started", assignment_id=code)
        event_recorder(event)
        events.append(event)
        return SimpleNamespace(assignment_id=code)

    def finish(*, event_recorder, assignment, status):
        event = dict(event="assignment.ended", status=status, assignment_id=assignment.assignment_id)
        event_recorder(event)
        events.append(event)

    monkeypatch.setenv("MILE201_ROLE_DISPATCH", "installed")
    monkeypatch.setitem(sys.modules, "agents_heart", SimpleNamespace(begin_assignment=begin, finish_assignment=finish))
    monkeypatch.setattr(control, "_installed_choice", lambda config, text: None)
    item = control.appoint(SNAPSHOT, ROUTE, CONFIG, "private", **ARGS)
    assert item.evidence["controller"] == "agents-heart" and item.evidence["selector"] == "clutch"
    item.close("interrupted")
    item.close("completed")
    assert [event["status"] for event in events] == ["started", "interrupted"]
    assert all(event["assignment_id"] == code for event in events)
    assert "private" not in str(events)


@pytest.mark.parametrize("field,new", [("provider", "remote"), ("model_id", "not-chosen"), ("name", "extra"),
                                       ("ist_erkundung", True), ("alternativen", ["remote"])])
def test_selector_cannot_add_providers_or_fallbacks(field, new, monkeypatch):
    choice = SimpleNamespace(gang=SimpleNamespace(provider="ollama", model_id="selected", name="active"),
                             ist_erkundung=False, alternativen=[])
    setattr(choice if field in {"ist_erkundung", "alternativen"} else choice.gang, field, new)
    selector = SimpleNamespace(set_erkundungsrate=lambda n: None, override=lambda *a: None,
                               einlegen=lambda *args, **kwargs: choice)
    module = SimpleNamespace(
        Gang=lambda *a: None, Getriebe=lambda **kw: SimpleNamespace(registriere_gang=lambda gear: None),
        Kupplung=lambda *a, **kw: selector,
        StreckenAnalyse=lambda: SimpleNamespace(analysiere=lambda text: SimpleNamespace(typ=SimpleNamespace(value="a"))),
    )
    monkeypatch.setitem(sys.modules, "clutch", module)
    with pytest.raises(ValueError, match="unapproved_model"):
        control._installed_choice(CONFIG, "private")


@pytest.mark.parametrize("field", ["source_ref", "model", "id", "reason", "selector"])
def test_duplicate_fields_do_not_produce_assignments(monkeypatch, field):
    monkeypatch.delenv("MILE201_ROLE_DISPATCH", raising=False)
    item = control.appoint(SNAPSHOT, ROUTE, CONFIG, "test", **ARGS)
    raw = json.dumps(item.evidence)
    assert control.assignment_view(raw) == item.evidence
    for value in ("old", item.evidence[field]):
        duplicate = "{" + json.dumps(field) + ": " + json.dumps(value) + ", " + raw[1:]
        assert control.assignment_view(duplicate) is None
        assert control.receipt(duplicate) == {}
    item.close("completed")


def test_an_old_unidentified_copy_does_not_dispatch_as_a_personal_role(monkeypatch):
    monkeypatch.delenv("MILE201_ROLE_DISPATCH", raising=False)
    for extra in ({}, {"skill_id": "sample"}):
        proof = {"source_revision": REV, "prompt_path": "same.md", **extra}
        draft = {"module_role_origin": None, "verified_module_role_source": proof}
        with pytest.raises(HTTPException) as exc:
            control.appoint(draft, None, CONFIG, "read", **ARGS)
        assert exc.value.detail == "agent_role_dispatch_unavailable"
