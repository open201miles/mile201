"""Isolated test workspaces for the native agent and schedule scenarios."""

import shutil

import pytest


@pytest.fixture(scope="session")
def role_module_template(tmp_path_factory):
    # Build exactly the same repository once per pytest process. A local
    # import keeps unrelated tests independent of the role test helpers.
    from test_roles import _module

    template = tmp_path_factory.mktemp("initial-role")
    _module(template)
    return template / "modules"


@pytest.fixture
def role_workspace(tmp_path, role_module_template):
    # Include the Git directory without hard links, alternates or a shared index.
    shutil.copytree(role_module_template, tmp_path / "modules")
    return tmp_path


@pytest.fixture(scope="session")
def role_module_revision(role_module_template):
    from test_roles import MODULE, _git

    return _git(role_module_template / MODULE, "rev-parse", "HEAD")


@pytest.fixture
def skill_receipt(role_workspace, role_module_revision):
    """Build fresh skill files and a fresh receipt for this test's own module copy."""
    from test_installed_skill_roles import _prepare

    return _prepare(role_workspace.resolve(), module_commit=role_module_revision)
