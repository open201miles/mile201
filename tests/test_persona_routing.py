"""The same installed role means the same thing across callers. A match never grants tools."""

import pytest

from mile201.persona_routing import build_map, preview


def template(key, *, module="tasks", skill=None, role=None):
    item = {
        "id": f"{module}:{key}", "module_id": module, "role_id": role or key, "label": key.upper(),
        "request": "Use this role", "prompt_text": "private instructions", "draft_available": True,
        "source_revision": "a" * 40, "source": "module_manifest_role",
    }
    if skill:
        item.update(source="skill_frontmatter_role", skill_id=skill, module_id=f"skill:{skill}",
                    id=f"skill:{skill}:{key}", component_id=f"tool:dev:{skill}")
    return item


def test_portable_routing_map_distinguishes_carriers_without_disclosing_prompts():
    roles = [template("pingpong"), template("pingpong", skill="pingpong"),
             {**template("missing"), "draft_available": False}]
    data = build_map(roles)
    assert data == build_map(list(reversed(roles)))
    assert data["schema"] == "semantic-persona-routing.map.v1"
    experts = data["roles"]["experts"]
    assert len({x["id"] for x in experts}) == 2
    assert "private instructions" not in str(data) and "missing" not in str(data)
    plain, skill = sorted(experts, key=lambda x: len(x["endpoint_skills"]))
    assert data["gaps"] == [{"expert": plain["id"], "reason": "no-verified-endpoint"}]
    assert skill["endpoint_skills"] == [{"skill": "pingpong", "resolution": "explicit"}]
    assert len(data["skills"]) == 1
    assert preview("PingPong", data)["parts"][0]["status"] == "clarify"
    part = preview("$pingpong", data)["parts"][0]
    assert part["source_ref"] == roles[1]["id"] and part["skill_id"] == "pingpong"
    assert part["authority"] == "none"
    assert preview("Sync", data, selected=roles[0]["id"])["parts"][0]["skill_id"] is None
    assert preview("Sync", data, selected="moved")["parts"][0]["status"] == "missing"


def test_explicit_relationships_and_style_do_not_expand_scope():
    source = template("editing", skill="copy-editor")
    data = build_map([source], coordinators={"office": [source["id"]]}, styles={"brief": [source["id"]]})
    assert data["roles"]["coordinators"][0]["description"]
    assert data["personas"][0]["display_name"] == "brief"
    assert build_map([{**source, "request": ""}])["roles"]["experts"][0]["description"]
    assert not build_map([template("legacy", skill="app.name")])["skills"]
    assert data["roles"]["coordinators"][0]["experts"] == [data["roles"]["experts"][0]["id"]]
    result = preview("check", data, selected=source["id"], coordinator="office", style="brief")
    part = result["parts"][0]
    assert part["status"] == "resolved" and part["skill_id"] == "copy-editor"
    assert part["authority"] == "none"
    for extra in ({"coordinator": "other"}, {"style": "unknown"}):
        assert preview("edit", data, selected=source["id"], **extra)["parts"][0]["status"] == "invalid"
    assert preview("@brief edit", data)["parts"][0]["status"] != "resolved"
    with pytest.raises(ValueError):
        build_map([source, source])


def test_one_missing_binding_never_selects_another_or_an_unverified_endpoint():
    roles = [template("taskwriter"), template("tasksolver")]
    data = build_map(roles)
    assert preview("Schreibe ein Ticket.", data)["parts"][0]["source_ref"] == "tasks:taskwriter"
    assert preview("Solve the next task", data)["parts"][0]["source_ref"] == "tasks:tasksolver"
    assert preview("TICKET", data)["parts"][0]["status"] == "clarify"
    assert preview("PingPong", data)["parts"][0]["status"] == "missing"
    assert preview("$tasksolver", data)["parts"][0]["status"] == "missing"
    assert preview("Wie immer", data)["parts"][0]["status"] == "clarify"
    assert preview("Wie immer", data, selected="tasks:tasksolver")["parts"][0]["reason"] == "explicit"
    assert preview("@tasks:tasksolver Wie immer", data)["parts"][0]["source_ref"] == "tasks:tasksolver"
    assert preview("NOTTASKSOLVER", data)["parts"][0]["status"] == "clarify"
    assert preview("Schreibe kein Ticket", data)["parts"][0]["status"] != "resolved"


def test_clearly_separate_intents_and_refuse_ambiguous_jobs():
    data = build_map([template("tasksolver"), template("taskwriter")])
    result = preview("Schreibe ein Ticket und löse dann die Aufgabe.", data)
    assert [p["source_ref"] for p in result["parts"]] == ["tasks:taskwriter", "tasks:tasksolver"]
    assert result["authority"] == "none" and result["status"] == "split"
    assert preview("taskwriter oder tasksolver", data)["parts"][0]["status"] == "clarify"
    assert preview("Bitte nicht den Taskwriter. Tasksolver", data)["parts"][0]["source_ref"] == "tasks:tasksolver"
    assert preview("Bitte das Ticket schreiben", build_map([]))["parts"][0]["status"] == "missing"


def test_local_source_terms_need_an_independent_signal_and_exact_known_role():
    source = template("proof", skill="sample")
    data = build_map([source], signals={source["id"]: [["proof", "read"], ["korrekturlesen"]]})
    assert preview("Read a file", data)["status"] == "clarify"
    assert preview("Korrekturlesen", data)["parts"][0]["source_ref"] == source["id"]
    assert preview("proof read", data)["parts"][0]["skill_id"] == "sample"
    assert preview("No proof reading", data)["status"] == "clarify"
    assert preview("Korrekturlesen", build_map([template("other")]))["status"] == "clarify"


def test_mixed_selections_and_opaque_ids_do_not_collapse():
    a, b = template("QA-v2"), template("qa_v2")
    data = build_map([a, b])
    assert len({x["id"] for x in data["roles"]["experts"]}) == 2
    assert preview("Was?", data, selected=a["id"])["parts"][0]["source_ref"] == a["id"]
    assert preview("Was?", data, selected=b["id"])["parts"][0]["source_ref"] == b["id"]
    assert preview("unknown", data, selected="tasks:QA_V2")["status"] == "missing"

@pytest.mark.parametrize("text", ["$PingPong", "$PINGPONG prüfe", "$PingPong, bitte", "$pingpong:", "$pingpong."])
def test_skill_shorthand_is_ascii_case_insensitive_and_never_uses_the_module(text):
    skill = template("pingpong", skill="pingpong")
    both = build_map([template("pingpong"), skill])
    result = preview(text, both)
    part = result["parts"][0]
    assert result["status"] == "resolved" and part["reason"] == "explicit"
    assert part["source_ref"] == skill["id"] and part["authority"] == "none"
    assert preview(text, build_map([template("pingpong")]))["status"] == "missing"


def test_role_shorthand_is_case_insensitive_but_a_qualified_id_must_be_exact():
    first = template("QA-v2")
    other = template("qa-v2", module="tools")
    data = build_map([first, other])
    assert preview("@Qa-V2 draft", build_map([first]))["parts"][0]["source_ref"] == first["id"]
    for marker in ("@Qa-V2", "@QA-v2", "@qa-v2"):
        result = preview(marker, data)
        assert result["status"] == "clarify"
        assert result["parts"][0]["candidates"] == [first["id"], other["id"]]
    assert preview("@tasks:QA-v2 draft", data)["parts"][0]["source_ref"] == first["id"]
    assert preview("@tasks:qa-v2 draft", data)["status"] == "missing"
    assert preview("draft", data, selected="tasks:qa-v2")["status"] == "missing"


@pytest.mark.parametrize("marker", ["$gone,", "$gone/", "$gone#x", "@missing,", "$ſample", "@unknown!"])
def test_unknown_explicit_choice_is_not_replaced_by_a_keyword_or_typographic_alias(marker):
    data = build_map([template("taskwriter", skill="sample")])
    result = preview(marker + " write a task", data)
    assert result["status"] == "missing"
    assert result["parts"][0]["source_ref"] is None


def test_distinct_explicit_clauses_are_not_sent_to_the_first_role_alone():
    data = build_map([template("review", skill="sample"), template("taskwriter")])
    result = preview("$Sample check and @tasks:taskwriter write a task", data)
    assert result["status"] == "split"
    assert [part["source_ref"] for part in result["parts"]] == ["skill:sample:review", "tasks:taskwriter"]
    assert preview("$sample check and @gone draft", data)["status"] == "split"
    assert preview("$sample check and explain", data)["status"] == "resolved"
    assert preview("$sample check", build_map([
        template("first", skill="sample"), template("second", skill="sample")]))["status"] == "clarify"

def test_explicit_followup_is_not_lost_between_clauses_with_no_matching_keywords():
    data = build_map([template("review", skill="sample"), template("taskwriter")])
    result = preview("$sample read and explain and @taskwriter draft", data)
    assert result["status"] == "split"
    assert [part["status"] for part in result["parts"]] == ["resolved", "clarify", "resolved"]
    result = preview("check and $absent verify", data)
    assert result["status"] == "split" and result["parts"][-1]["status"] == "missing"
    assert preview("read and write a ticket", data)["status"] == "resolved"
    assert preview("review and @taskwriter draft", data, selected="tasks:taskwriter")["status"] == "resolved"

def test_missing_directions_stay_separate_even_when_their_status_is_identical():
    data = build_map([template("taskwriter")])
    result = preview("PingPong and $missing write a task", data)
    assert result["status"] == "split"
    assert [part["status"] for part in result["parts"]] == ["missing", "missing"]
    assert preview("write a ticket for someone@example.test", data)["status"] == "resolved"
    assert preview("please write a ticket", data, selected="tasks:taskwriter")["status"] == "resolved"


@pytest.mark.parametrize("lead", ["Und ", "Then ", "Danach ", "und danach ", "Anschließend ", "And then\n", "  ; "])
def test_leading_connective_keeps_the_first_directed_choice(lead):
    data = build_map([template("review", skill="sample"), template("taskwriter")])
    for request in ("$missing write a task", "@missing write a task", "$Sample check and write a task",
                    "@taskwriter draft", "$Sample check and @taskwriter draft", "$missing " + " and explain" * 10):
        assert preview(lead + request, data) == preview(request, data)
    assert preview(lead, data)["authority"] == "none"
