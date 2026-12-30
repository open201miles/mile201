"""Report router over real HTTP with the example provider from report-forge. All data is invented."""

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from test_app import device_headers, local_client

from mile201.adapters import AdapterRegistry
from mile201.app import create_app

BASE = "/api/reports"
SUBJECT = "sub_" + "b" * 48


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("MILE201_REPORTS_ENABLED", raising=False)
    monkeypatch.delenv("MILE201_REPORT_PROVIDER", raising=False)
    monkeypatch.delenv("MILE201_REPORT_TIMEOUT", raising=False)

    def build(**env):
        for name, value in env.items():
            monkeypatch.setenv(f"MILE201_REPORT{name}", value)
        app = create_app(workspace=tmp_path / "ws", adapters=AdapterRegistry(profile="marker"))
        client = local_client(app).__enter__()
        client.headers.update(device_headers(client))
        clients.append(client)
        return client

    clients = []
    yield build
    for each in clients:
        each.__exit__(None, None, None)


def _register(monkeypatch, sample):
    """Make the sample look like an installed package."""
    from report_forge.host import provider

    class Entry:
        name = "example"

        def __init__(self, target):
            self.load = lambda: target

    factories = {
        provider.ENTRY_POINT_GROUP: sample.create_provider,
        provider.HOST_DEPENDENCIES_GROUP: lambda: sample.dependencies,
    }
    monkeypatch.setattr(provider, "_entry_points", lambda group: [Entry(factories[group])])


@pytest.fixture
def example(tmp_path, monkeypatch):
    """Register the example provider as if a package had installed it."""
    pytest.importorskip("report_forge.host")
    import report_example_provider as sample
    files = tmp_path / "artifacts"
    files.mkdir()
    dependencies = sample.create_host_dependencies(files)

    sample.dependencies = dependencies
    _register(monkeypatch, sample)
    sample.files = files
    sample.confirm = dependencies["operator_confirmation"].confirm
    return sample


def test_needs_a_device(client):
    api = client()
    del api.headers["Authorization"]
    assert api.get(f"{BASE}/capabilities").status_code == 401


@pytest.mark.parametrize("env, reason", [
    ({}, "reports_disabled"),
    ({"_PROVIDER": "example"}, "reports_disabled"),
    ({"S_ENABLED": "1"}, "provider_not_set"),
    ({"S_ENABLED": "1", "_PROVIDER": "nobody-installed-this"}, None),
])
def test_not_set_up_is_an_answer_not_an_error(client, env, reason):
    api = client(**env)
    capabilities = api.get(f"{BASE}/capabilities")
    assert capabilities.status_code == 200
    body = capabilities.json()
    assert (body["available"], body["status"]) == (False, "not_configured")
    # Without the package the last case names the package, with it the provider.
    assert body["reason_code"] == reason if reason else body["reason_code"] in {"provider_missing", "report_package_missing"}
    approval = {"run_id": "run_1", "approval": {}}
    for answer in (
        api.get(f"{BASE}/sources", params={"subject_ref": SUBJECT}),
        api.get(f"{BASE}/status", params={"run_id": "run_1"}),
        api.post(f"{BASE}/prepare", json={"mode": "local"}),
        api.post(f"{BASE}/finish", json=approval),
        api.post(f"{BASE}/cleanup", json=approval),
    ):
        assert (answer.status_code, answer.json()["status"]) == (409, "not_configured")


def _request(sample):
    from report_forge.host import ReportRequest

    request = {
        "schema": "ellmos.report-provider.v1", "request_id": "req_1", "subject_ref": SUBJECT,
        "source_refs": [sample.SOURCE_REF], "period_start": "2026-01-01", "period_end": "2026-03-31",
        "mode": "local", "template_id": sample.TEMPLATE_ID,
    }
    digest = ReportRequest(
        "req_1", SUBJECT, (sample.SOURCE_REF,), "2026-01-01", "2026-03-31", "local", sample.TEMPLATE_ID, {},
    ).digest
    request["mode_consent"] = {
        "mode": "local", "request_id": "req_1", "request_digest": digest, "approved": True,
        "consent_ref": sample.confirm({"action": "report.mode_consent", "request_digest": digest}),
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    }
    return request


def _prepare(api, sample):
    answer = api.post(f"{BASE}/prepare", json=_request(sample))
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "prepared", answer.text
    return answer.json()


def _finish(sample, prepared, consent_ref=None):
    run_id = prepared["run_id"]
    return {"run_id": run_id, "approval": {
        "approved": True, "preview_ref": prepared["preview_ref"],
        "consent_ref": consent_ref or sample.confirm({"action": "report.finish", "run_id": run_id}),
    }}


def test_from_prepare_to_the_word_file_and_cleanup(client, example):
    from docx import Document

    api = client(S_ENABLED="1", _PROVIDER="example")
    capabilities = api.get(f"{BASE}/capabilities").json()
    assert capabilities["available"] is True and capabilities["modes"] == ["local"]
    listed = api.get(f"{BASE}/sources", params={"subject_ref": SUBJECT}).json()
    assert listed["complete"] is False  # The example provider offers no catalog.

    prepared = _prepare(api, example)
    run_id = prepared["run_id"]
    assert api.get(f"{BASE}/status", params={"run_id": run_id}).json()["status"] == "prepared"
    # A refused confirmation changes nothing, so the next attempt may run.
    assert api.post(f"{BASE}/finish", json=_finish(example, prepared, "made-up")).json()["status"] == "blocked"
    finished = api.post(f"{BASE}/finish", json=_finish(example, prepared)).json()
    assert finished["status"] == "draft", finished
    files = list(example.files.iterdir())
    assert [file.stem for file in files] == finished["artifact_refs"]
    text = " ".join(paragraph.text for paragraph in Document(files[0]).paragraphs)
    assert "Period: 2026-01-01 to 2026-03-31" in text and example.SOURCE_TEXT in text
    status = api.get(f"{BASE}/status", params={"run_id": run_id}).json()
    assert (status["status"], status["artifact_refs"]) == ("draft", finished["artifact_refs"])

    cleaned = api.post(f"{BASE}/cleanup", json={"run_id": run_id, "approval": {
        "run_id": run_id, "approved": True,
        "consent_ref": example.confirm({"action": "report.cleanup", "run_id": run_id}),
    }}).json()
    assert cleaned["status"] == "cleaned", cleaned
    assert not list(example.files.iterdir())


def test_a_slow_finish_is_still_running_and_writes_one_report(client, example, monkeypatch):
    gate, calls = threading.Event(), []

    class Slow(example.ExampleProvider):
        async def finish(self, run_id, approval):
            calls.append(run_id)
            # Nothing in this provider stops a second call while the first one waits here.
            await asyncio.to_thread(gate.wait, 20)
            return await super().finish(run_id, approval)

    monkeypatch.setattr(example, "create_provider", Slow)
    _register(monkeypatch, example)
    api = client(S_ENABLED="1", _PROVIDER="example", _TIMEOUT="1")
    prepared = _prepare(api, example)
    run_id = prepared["run_id"]
    try:
        for _ in range(2):
            answer = api.post(f"{BASE}/finish", json=_finish(example, prepared))
            assert answer.status_code == 202, answer.text
            assert (answer.json()["status"], answer.json()["effect"]) == ("running", "unknown")
        assert api.get(f"{BASE}/status", params={"run_id": run_id}).json()["status"] == "running"
        blocked = api.post(f"{BASE}/cleanup", json={"run_id": run_id, "approval": {}})
        assert (blocked.status_code, blocked.json()["detail"]) == (409, "report_finish_running")
    finally:
        gate.set()
    for _ in range(100):
        status = api.get(f"{BASE}/status", params={"run_id": run_id}).json()
        if status["status"] == "draft":
            break
        time.sleep(0.05)
    assert status["status"] == "draft", status
    late = api.post(f"{BASE}/finish", json=_finish(example, prepared)).json()
    assert late["artifact_refs"] == status["artifact_refs"]
    assert calls == [run_id] and len(list(example.files.iterdir())) == 1


@pytest.mark.parametrize("mode", ["cloud", "hybrid"])
def test_only_local_even_if_the_provider_offers_more(client, example, monkeypatch, mode):
    offered = {"available": True}

    class Generous(example.ExampleProvider):
        def capabilities(self):
            return {**super().capabilities(), "modes": ["local", "cloud", "hybrid"],
                    "mode_statuses": {"local": offered, "cloud": offered, "hybrid": offered}}

        async def prepare(self, request):
            raise AssertionError("must not be reached")

    monkeypatch.setattr(example, "create_provider", Generous)
    _register(monkeypatch, example)
    api = client(S_ENABLED="1", _PROVIDER="example")
    capabilities = api.get(f"{BASE}/capabilities").json()
    assert capabilities["modes"] == ["local"]
    assert capabilities["mode_statuses"][mode]["available"] is False
    answer = api.post(f"{BASE}/prepare", json={**_request(example), "mode": mode})
    assert (answer.status_code, answer.json()["detail"]) == (403, "report_local_mode_only")


def test_bad_input_is_rejected(client, example):
    api = client(S_ENABLED="1", _PROVIDER="example")
    assert api.get(f"{BASE}/status", params={"run_id": "../x"}).status_code == 422
    assert api.post(f"{BASE}/finish", json={"run_id": 5, "approval": {}}).status_code == 422
    for _ in range(2):  # A rejected approval must not be remembered as the run's finish.
        assert api.post(f"{BASE}/finish", json={"run_id": "run_1", "approval": {}}).status_code == 422
