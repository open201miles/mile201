"""Repository metadata, hygiene, and showroom contract tests."""

from __future__ import annotations

import json
import re
from pathlib import Path

from mile201 import __version__
from mile201.app import RUNTIME_VERSION

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

ROOT = Path(__file__).resolve().parent.parent
SELF_PATH = Path(__file__).resolve()

# Avoid writing the forbidden legacy brand literally in tests as a raw marker.
LEGACY_BRAND = "ell" + "mos"
MODULE_MANIFEST = ROOT / f"{LEGACY_BRAND}-module.v2.json"
MODULE_SCHEMA = f"{LEGACY_BRAND}.module.v2"
GUI_RELEASE_SCHEMA = f'"{LEGACY_BRAND}-system-gui.dist.v1"'
GUI_RELEASE_SCHEMA_FILES = {"src/mile201/gui_dist.py", "tests/test_app.py"}
PRIVATE_REPOS = ("within12miles", "sovereign-core", "credits-core", "foerderplaner")
LOCAL_PATH_MARKERS = ("C:" + "\\", "One" + "Drive", "_Local" + "_DEV")


def test_pyproject_pep639_license_and_no_legacy_brand() -> None:
    pyproject_path = ROOT / "pyproject.toml"
    text = pyproject_path.read_text(encoding="utf-8")
    data = tomllib.loads(text)

    assert data["project"]["name"] == "mile201"
    assert data["project"]["license"] == "MIT"
    classifiers = data["project"].get("classifiers", [])
    assert not any(c.startswith("License ::") for c in classifiers)
    assert LEGACY_BRAND not in text.lower()


def test_module_manifest_declares_the_public_runtime_package() -> None:
    manifest = json.loads(MODULE_MANIFEST.read_text(encoding="utf-8"))
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]

    assert manifest["schema"] == MODULE_SCHEMA
    assert manifest["id"] == manifest["package"] == project["name"] == "mile201"
    assert manifest["version"] == project["version"] == __version__ == RUNTIME_VERSION
    assert manifest["visibility"] == "public"
    assert manifest["kind"] == "runtime"
    assert manifest["provides"] == ["runtime.host"]
    assert manifest["requires"] == []
    assert manifest["state"] == {"ownership": "external", "location": "external"}
    assert manifest["surfaces"] == ["cli", "service"]
    assert manifest["source_of_truth"] == {
        "type": "git-repository",
        "path": ".",
        "repository": project["urls"]["Repository"].removesuffix(".git"),
    }
    assert manifest["entrypoints"] == {"cli": manifest["id"], "service": f"{manifest['id']} serve"}
    assert project["scripts"][manifest["entrypoints"]["cli"]] == "mile201.cli:main"
    assert manifest["languages"] == manifest["docs"]["languages"] == ["en", "de"]
    assert (manifest["docs"]["readme"], manifest["docs"]["doc_de"]) == ("README.md", "README_de.md")
    for key in ("entry", "readme", "doc_de", "skill_entry"):
        assert (ROOT / manifest["docs"][key]).is_file()


def test_public_files_contain_no_legacy_brand_private_urls_or_local_paths() -> None:
    public_files = [
        ROOT / "README.md",
        ROOT / "README_de.md",
        ROOT / "llms.txt",
        ROOT / "SKILL.md",
        ROOT / "TODO.md",
        ROOT / ".gitignore",
        MODULE_MANIFEST,
        ROOT / ".github" / "workflows" / "ci.yml",
        *(ROOT / "src").rglob("*.py"),
        *(p for p in (ROOT / "tests").rglob("*.py") if p.resolve() != SELF_PATH),
    ]
    for file_path in public_files:
        assert file_path.exists(), f"Missing expected public file: {file_path}"
        content = file_path.read_text(encoding="utf-8")
        low = content.lower()
        # The released GUI manifest uses this fixed wire value across rebrands.
        branded_text = low
        if file_path.relative_to(ROOT).as_posix() in GUI_RELEASE_SCHEMA_FILES:
            branded_text = branded_text.replace(GUI_RELEASE_SCHEMA, "")
        elif file_path == MODULE_MANIFEST:
            branded_text = branded_text.replace(f'"{MODULE_SCHEMA}"', "")
        assert LEGACY_BRAND not in branded_text, f"Legacy brand marker found in {file_path}"
        for priv in PRIVATE_REPOS:
            assert priv not in low, f"Private reference {priv!r} found in {file_path}"
        for marker in LOCAL_PATH_MARKERS:
            assert marker not in content, f"Local path marker {marker!r} found in {file_path}"
    assert LEGACY_BRAND not in SELF_PATH.read_text(encoding="utf-8").lower()


def test_showroom_documents_link_ecosystem_and_mermaid() -> None:
    required_links = (
        "open201miles/201miles-adaptive-installer",
        "open201miles/201miles-universal-gui",
        "open201miles/201miles-bundles",
        "github.com/13upto200",
        "marker",
    )
    for name in ("README.md", "README_de.md", "llms.txt", "SKILL.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        for needle in required_links:
            assert needle in text, f"{name} missing {needle!r}"

    for doc_name in ("README.md", "README_de.md"):
        doc = (ROOT / doc_name).read_text(encoding="utf-8")
        assert "assets/banner-201miles.png" in doc
        assert "```mermaid\nflowchart TD" in doc
        subgraphs = len(re.findall(r"(?m)^\s*subgraph\b", doc))
        ends = len(re.findall(r"(?m)^\s*end\b", doc))
        assert subgraphs >= 1 and subgraphs == ends
