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
