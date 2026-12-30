"""A change in a test must not reach the next copy of the role repository."""

import pytest
from test_roles import MODULE, PROMPT, _git


@pytest.mark.parametrize("trial", [1, 2])
def test_each_role_workspace_has_its_own_files_and_git_metadata(role_workspace, role_module_template, trial):
    source = role_module_template / MODULE
    copy = role_workspace / "modules" / MODULE
    assert _git(copy, "rev-parse", "HEAD") == _git(source, "rev-parse", "HEAD")
    assert _git(copy, "status", "--porcelain") == ""
    assert _git(copy, "remote", "get-url", "origin") == _git(source, "remote", "get-url", "origin")
    assert not (copy / ".git" / "objects" / "info" / "alternates").exists()
    for path in source.rglob("*"):
        if path.is_file():
            assert not path.samefile(copy / path.relative_to(source))

    prompt = "prompts/review.md"
    (copy / prompt).write_text(f"trial {trial}", encoding="utf-8")
    _git(copy, "add", prompt)
    assert _git(copy, "diff", "--cached", "--name-only") == prompt
    assert (source / prompt).read_text(encoding="utf-8") == PROMPT
    assert _git(source, "status", "--porcelain") == ""
