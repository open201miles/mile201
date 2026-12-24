import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_app import local_client

from mile201.app import create_app
from mile201.device_dashboard_texts import TEXTS


def test_dashboard_has_an_accessible_local_pairing_path(tmp_path):
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        page = client.get("/token-dashboard")
        assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
        assert "script-src 'self'" in page.headers["content-security-policy"]
        assert "form-action 'none'" in page.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        assert 'id="code" type="password"' in page.text and 'for="code"' in page.text
        assert 'aria-describedby="code-hint"' in page.text and 'for="label"' in page.text
        assert "zehn Minuten" in page.text and "mile201 devices pair" in page.text
        assert 'id="home" href="/"' in page.text and 'id="retry"' in page.text
        assert 'role="status"' in page.text
        assert "https://" not in page.text and "http://" not in page.text


def test_dashboard_tab_changes_and_late_responses(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("Device dashboard interaction tests require Node.js")
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        script = client.get("/token-dashboard.js")
        assert script.status_code == 200 and script.headers["cache-control"] == "no-store"
    run = subprocess.run(
        [node, str(Path(__file__).with_name("device-dashboard.test.mjs"))],
        input=script.content, capture_output=True, timeout=30,
    )
    assert run.returncode == 0, (run.stdout + run.stderr).decode("utf-8", errors="replace")


def test_every_language_has_every_text_with_its_placeholders(tmp_path):
    with local_client(create_app(workspace=tmp_path, device_auth=True)) as client:
        page = client.get("/token-dashboard").text
        script = client.get("/token-dashboard.js").text
    german = TEXTS["de"]
    assert set(TEXTS) == {"de", "en", "es", "fr", "zh", "ja", "ru", "ar", "pt", "hi"}
    for language, texts in TEXTS.items():
        assert set(texts) == set(german), language
        for key, value in texts.items():
            assert value.strip(), (language, key)
            assert re.findall(r"{\w+}", value) == re.findall(r"{\w+}", german[key]), (language, key)
    used = set(re.findall(r'data-text="(\w+)"', page)) | set(re.findall(r"text\('(\w+)'", script)) | {"where_text"}
    assert used == set(german)
