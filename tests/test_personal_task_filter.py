"""Personal tasks are a filtered view of shared workspace tasks, not an agent alias."""

from test_app import device_headers, local_client

from mile201.app import create_app


def test_personal_filter_before_pagination(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)

        def create(name, person, status="open"):
            response = client.post("/api/tasks", headers=auth, json={
                "title": name, "status": status, "assignee": person, "assignee_kind": "text",
            })
            assert response.status_code == 201
            return response.json()["task"]

        first = create("older", "user")
        newer = create("newer", "user", "done")
        create("another label", "User")
        create("a team", "user group")
        create("unassigned", "")
        for offset, expected in ((0, newer), (1, first)):
            result = client.get("/api/tasks", headers=auth,
                                params={"assigned_to": "user", "limit": 1, "offset": offset})
            assert result.status_code == 200
            assert [item["id"] for item in result.json()["tasks"]] == [expected["id"]]
        result = client.get("/api/tasks?assigned_to=user&status=open&priority=normal", headers=auth)
        assert [item["id"] for item in result.json()["tasks"]] == [first["id"]]
        assert len(client.get("/api/tasks", headers=auth).json()["tasks"]) == 5
        assert client.get("/api/tasks?assigned_to=other", headers=auth).status_code == 422
        assert client.get("/api/tasks?assigned_to=user&assigned_to=other", headers=auth).status_code == 422


def test_personal_filter_capability_and_reassignment(tmp_path):
    with local_client(create_app(workspace=tmp_path)) as client:
        auth = device_headers(client)
        endpoints = client.get("/api/gui/capabilities", headers=auth).json()["endpoints"]
        listing, = [e for e in endpoints if e["method"] == "GET" and e["path"] == "/api/tasks"]
        assert listing.get("assigned_to_filters") == ["user"]
        task = client.post("/api/tasks", headers=auth, json={
            "title": "Check the list", "assignee": "user", "assignee_kind": "text",
        }).json()["task"]
        assert client.patch(f"/api/tasks/{task['id']}", headers=auth, json={
            "expected_version": task["version"], "assignee": "team", "assignee_kind": "text",
        }).status_code == 200
        assert not client.get("/api/tasks?assigned_to=user", headers=auth).json()["tasks"]
