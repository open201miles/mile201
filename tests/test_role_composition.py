"""End-to-end proof of source choices on a disposable two-device workspace."""
from __future__ import annotations

import pytest
from test_agent_profiles import AGENTS, _setup
from test_agent_runs import _finished, _start, _task, model_server
from test_app import device_headers, local_client
from test_blueprints import BLUEPRINTS, _payload
from test_installed_skill_roles import PROMPT as SKILL_TEXT
from test_installed_skill_roles import _write
from test_role_chat import HISTORY, READY, _chat, _turn
from test_roles import LIBRARY, PROMPT

from mile201.app import create_app

PREVIEW = "/api/agent-studio/route-preview"


def choices(client, auth):
    templates = client.get(LIBRARY, headers=auth).json()["templates"]
    return [{"id": t["id"], "source_revision": t["source_revision"], "style": "brief"} for t in templates]


def payload(bindings, **changes):
    values = {"module_role_origin": None, "persona_prompt": "Check the facts.", "role_bindings": bindings,
              "title": "North", "persona_role": "expert_role"}
    return _payload(**{**values, **changes})


def test_role_preview_distinguishes_an_installed_skill_from_a_module_and_never_grants_execution(tmp_path, skill_receipt):
    _write(tmp_path, skill_receipt)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        auth = device_headers(c)
        both = choices(c, auth)
        assert c.post(PREVIEW, json={}).status_code == 401
        options = {"role_bindings": both, "text": "reviewer"}
        response = c.post(PREVIEW, headers=auth, json=options)
        assert response.status_code == 200 and response.json()["status"] == "clarify"
        for index, key in enumerate(("sample", None)):
            res = c.post(PREVIEW, headers=auth, json={**options, "selected": both[index]["id"]}).json()
            assert res["status"] == "resolved" and res["authority"] == "none"
            part = res["parts"][0]
            assert part["source_ref"] == both[index]["id"] and part["skill_id"] == key
            assert part["style"] == "brief" and "prompt" not in part
            assert part["chat_slot_id"].startswith("library-")
        for field in ("tools", "authorize", "coordinators", "signals", "grants"):
            assert c.post(PREVIEW, headers=auth, json={**options, field: True}).status_code == 422
        assert c.get(AGENTS, headers=auth).json()["agents"] == [] and calls == []


def test_composed_agent_retains_server_proofs_and_requires_exact_rebinding(tmp_path, skill_receipt):
    tx = skill_receipt
    _write(tmp_path, tx)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        owner, peer = device_headers(c), device_headers(c)
        both = choices(c, owner)
        for bad in ([], [None], [both[0], both[0]], [{**both[0], "style": "arbitrary"}],
                    [{**both[0], "grant": True}], [{"id": "not-a-role"}], {"id": 0}, [both[0]] * 17):
            assert c.post(BLUEPRINTS, headers=owner, json=payload(bad)).status_code == 422
        wrong = [{**both[0], "source_revision": "a" * 40}]
        assert c.post(BLUEPRINTS, headers=owner, json=payload(wrong)).status_code == 409
        saved = c.post(BLUEPRINTS, headers=owner, json=payload(both, verified_role_sources=["forged"])).json()
        key = saved["id"]
        url = f"{BLUEPRINTS}/{key}"
        item = c.get(url, headers=owner).json()
        assert item["role_bindings"] == both and len(item["verified_role_sources"]) == 2
        assert "forged" not in str(item)
        assert _setup(c, owner, key).status_code == 200
        assert c.get(url, headers=peer).status_code == 404
        assert c.get(AGENTS, headers=owner).json()["agents"][0]["role_bindings"] == both
        assert c.get(AGENTS, headers=peer).json()["agents"] == []
        assert c.post(BLUEPRINTS, headers=owner, json=payload(both[1:], expected_version=1)).status_code == 409
        changed = payload(both[1:], expected_version=1, confirm_role_change=item["content_sha256"])
        assert c.post(BLUEPRINTS, headers=owner, json=changed).json()["version"] == 2
        # The old active agent is distinct from the newly saved draft.
        tx["components"] = tx["components"][1:]
        _write(tmp_path, tx)
        agent = c.get(AGENTS, headers=owner).json()["agents"][0]
        assert agent["runtime_reason_code"] == "agent_role_source_removed"
        assert _setup(c, owner, key, expected=2).status_code == 200
        assert c.get(AGENTS, headers=owner).json()["agents"][0]["enabled"]
        assert calls == []


def test_role_choice_is_used_for_chat_and_worker_and_does_not_cross_devices(tmp_path, skill_receipt):
    pytest.importorskip("miles201_chat")
    tx = skill_receipt
    _write(tmp_path, tx)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        owner, peer = device_headers(c), device_headers(c)
        both = choices(c, owner)
        key = c.post(BLUEPRINTS, headers=owner, json=payload(both)).json()["id"]
        assert _setup(c, owner, key).status_code == 200
        private = _chat(f"module-role-{key}-v1")
        assert _turn(c, peer, private, "reviewer").status_code == 404
        assert _turn(c, owner, private, "reviewer").json()["detail"] == "agent_route_ambiguous"
        assert calls == []
        assert _turn(c, owner, private, "$sample Check logs").status_code == 200
        system = calls[-1]["messages"][0]["content"]
        assert SKILL_TEXT.strip() in system and PROMPT not in system and "Check the facts." in system
        assert "tools" not in calls[-1]
        _task(c, owner, "@" + both[1]["id"] + " Check logs", f"system-blueprint-{key}")
        done = _finished(c, owner, key, _start(c, owner, key))
        assert done["execution"]["state"] == "completed"
        assert PROMPT in calls[-1]["messages"][0]["content"] and SKILL_TEXT.strip() not in str(calls[-1])
        _task(c, owner, "reviewer", f"system-blueprint-{key}")
        blocked = _finished(c, owner, key, _start(c, owner, key, "s" * 32))
        assert blocked["execution"]["error_code"] == "agent_route_ambiguous" and len(calls) == 2
        tx["components"] = tx["components"][1:]
        _write(tmp_path, tx)
        assert _turn(c, owner, private, "@" + both[1]["id"]).status_code == 409
        assert len(calls) == 2


def test_dynamic_role_chat_does_not_create_agents_or_rebind_after_removal(tmp_path, skill_receipt):
    pytest.importorskip("miles201_chat")
    tx = skill_receipt
    _write(tmp_path, tx)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        owner, peer = device_headers(c), device_headers(c)
        both = choices(c, owner)
        result = c.post(PREVIEW, headers=owner, json={"role_bindings": both, "text": "$sample Read"}).json()
        slot = result["parts"][0]["chat_slot_id"]
        dynamic = _chat(slot)
        ready = c.get(READY, headers=owner, params={"chat_id": dynamic}).json()
        assert ready["role_context"] == {"title": "Documentation reviewer", "sources": [both[0]["id"]]}
        assert _turn(c, owner, dynamic, "Read").status_code == 200
        assert SKILL_TEXT.strip() in calls[-1]["messages"][0]["content"] and PROMPT not in str(calls[-1])
        assert c.get(AGENTS, headers=owner).json()["agents"] == []
        assert c.get(HISTORY, headers=peer, params={"chat_id": dynamic}).status_code == 404
        tx["components"] = tx["components"][1:]
        _write(tmp_path, tx)
        assert _turn(c, owner, dynamic, "Read again").status_code == 409
        assert c.get(HISTORY, headers=owner, params={"chat_id": dynamic}).status_code == 200
        assert len(calls) == 1

def test_explicit_skill_route_survives_case_but_never_falls_back_to_the_only_role(tmp_path, skill_receipt):
    _write(tmp_path, skill_receipt)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        auth = device_headers(c)
        both = choices(c, auth)
        replies = [c.post(PREVIEW, headers=auth, json={"role_bindings": both, "text": text}).json()
                   for text in ("$Sample check", "$sample check")]
        assert replies[0] == replies[1]
        assert replies[0]["parts"][0]["skill_id"] == "sample"
        for text in ("$missing, reviewer", "@missing/ reviewer", "$sample reviewer"):
            reply = c.post(PREVIEW, headers=auth, json={"role_bindings": both[1:], "text": text}).json()
            assert reply["status"] == "missing" and "chat_slot_id" not in reply["parts"][0]
        assert c.get(AGENTS, headers=auth).json()["agents"] == [] and calls == []

@pytest.mark.parametrize("separator", [
    " and then ", " und danach ", " anschließend ", "; ", "\n", ". ", ", ", " and explain" * 8 + " and ",
])
@pytest.mark.parametrize("single", [False, True])
def test_directed_followups_cannot_reach_the_model_unreviewed(tmp_path, skill_receipt, separator, single):
    pytest.importorskip("miles201_chat")
    _write(tmp_path, skill_receipt)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        auth = device_headers(c)
        both = choices(c, auth)
        bindings = both[1:] if single else both
        text = ("read" + separator + "$missing check" if single else
                "$Sample check" + separator + "@" + both[1]["id"] + " draft")
        result = c.post(PREVIEW, headers=auth, json={"role_bindings": bindings, "text": text}).json()
        assert result["status"] in {"split", "clarify"}, result
        assert result["authority"] == "none"
        if result["status"] == "clarify":
            assert result["parts"][0]["reason"] == "multiple_roles"
            assert not result["parts"][0]["source_ref"]
        else:
            last = result["parts"][-1]
            assert last["source_ref"] == (both[1]["id"] if len(bindings) == 2 else None)
            assert last["status"] == ("resolved" if len(bindings) == 2 else "missing")
        key = c.post(BLUEPRINTS, headers=auth, json=payload(bindings)).json()["id"]
        assert _setup(c, auth, key).status_code == 200
        private = _chat(f"module-role-{key}-v1")
        assert _turn(c, auth, private, text).status_code == 409
        if separator == " and then ":
            _task(c, auth, text, f"system-blueprint-{key}")
            done = _finished(c, auth, key, _start(c, auth, key))
            assert done["execution"]["error_code"] == "agent_route_split"
        assert not calls


def test_leading_connective_blocks_an_unknown_target_in_chat_and_worker(tmp_path, skill_receipt):
    pytest.importorskip("miles201_chat")
    _write(tmp_path, skill_receipt)
    with model_server() as (config, calls, _), local_client(create_app(workspace=tmp_path, gui_chat_config=config)) as c:
        auth = device_headers(c)
        both = choices(c, auth)
        key = c.post(BLUEPRINTS, headers=auth, json=payload(both[1:])).json()["id"]
        assert _setup(c, auth, key).status_code == 200
        private = _chat(f"module-role-{key}-v1")
        for text in ("Und $missing check", "Then $missing check", "Danach @missing lesen",
                     "und danach $missing reviewer", "Anschließend $missing reviewer",
                     "Und $Sample check", "Then $Sample check", "Und danach $Sample check and explain",
                     "And then @doc-fixture:REVIEWER check"):
            reply = _turn(c, auth, private, text)
            assert reply.status_code == 409 and reply.json()["detail"] == "agent_route_missing"
        _task(c, auth, "Und $missing check", f"system-blueprint-{key}")
        done = _finished(c, auth, key, _start(c, auth, key))
        assert done["execution"]["error_code"] == "agent_route_missing" and not calls
        answer = c.post(PREVIEW, headers=auth, json={"role_bindings": both, "text": "Und $Sample check"}).json()
        assert answer["parts"][0]["skill_id"] == "sample" and answer["status"] == "resolved"
