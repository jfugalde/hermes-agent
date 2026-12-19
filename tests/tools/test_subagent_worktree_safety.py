"""Safety contracts for subagent worktree isolation before it is switched on.

- Creating a child worktree must leave the parent checkout clean: the ``.worktrees/`` ignore rule
  lives in the repo's local exclude file, not the tracked ``.gitignore``.
- Only top-level children get a worktree; a nested child works in its parent child's tree
  (a worktree inside a worktree leaves the ancestor permanently dirty).
- A timed-out worker that is still running keeps its tree untouched: inspecting or archiving it
  would race a live writer.
- When isolation is enabled but skipped, the result entry says so and why.
"""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tools import subagent_worktree as sw
from tools.delegate_tool_child_run import _ChildRun, _create_isolated_worktree


def _git(args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q"], repo)
    _git(["config", "user.email", "test@test"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    return repo


def _isolation_on(parent_cwd):
    return (patch("tools.delegate_tool._get_worktree_isolation", return_value=True),
            patch("tools.subagent_worktree.local_backend_active", return_value=True),
            patch("tools.terminal_tool.get_session_cwd", return_value=str(parent_cwd)))


def test_creating_a_worktree_leaves_the_parent_checkout_clean(repo):
    info = sw.create_subagent_worktree(str(repo), "clean-parent")
    assert info is not None
    assert _git(["status", "--porcelain"], repo).stdout == ""
    assert not (repo / ".gitignore").exists()
    exclude = Path(_git(["rev-parse", "--git-common-dir"], repo).stdout.strip())
    exclude = (exclude if exclude.is_absolute() else repo / exclude) / "info" / "exclude"
    assert ".worktrees/" in exclude.read_text(encoding="utf-8").splitlines()


def test_top_level_child_gets_a_worktree(repo):
    parent = SimpleNamespace(_delegate_depth=0)
    a, b, c = _isolation_on(repo)
    with a, b, c:
        info = _create_isolated_worktree(parent, "parent-task", "top")
    assert info is not None and Path(info["path"]).is_dir()


def test_nested_child_shares_its_parents_tree_and_reports_why(repo):
    parent = SimpleNamespace(_delegate_depth=1)
    skipped = []
    a, b, c = _isolation_on(repo)
    with a, b, c:
        info = _create_isolated_worktree(parent, "parent-task", "nested", on_skip=skipped.append)
    assert info is None
    assert not (repo / ".worktrees").exists()
    assert len(skipped) == 1 and "nested" in skipped[0]


def test_isolation_skipped_outside_git_is_reported(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    skipped = []
    a, b, c = _isolation_on(plain)
    with a, b, c:
        info = _create_isolated_worktree(SimpleNamespace(_delegate_depth=0), "t", "nogit", on_skip=skipped.append)
    assert info is None and len(skipped) == 1 and "git" in skipped[0]


def test_isolation_off_is_visible_on_the_result_entry():
    run = _ChildRun(SimpleNamespace(), SimpleNamespace(), 0, "goal", None, None)
    run.isolation_skipped = "nested subagent (depth 2)"
    entry = run.attach_worktree({"task_index": 0, "status": "completed"})
    assert entry["isolation"] == {"enabled": False, "reason": "nested subagent (depth 2)"}


def test_running_worker_keeps_its_tree_uninspected(repo):
    info = sw.create_subagent_worktree(str(repo), "still-running")
    assert info is not None
    wt = Path(info["path"])
    (wt / "half-written.txt").write_text("in progress\n", encoding="utf-8")
    run = _ChildRun(SimpleNamespace(), SimpleNamespace(), 0, "goal", None, None)
    run.worktree_info = info
    with patch.object(sw, "finalize_subagent_worktree") as finalize:
        entry = run.attach_worktree({"task_index": 0, "status": "timeout"}, worker_running=True)
    finalize.assert_not_called()
    assert (wt / "half-written.txt").exists()
    assert entry["worktree"]["pruned"] is False
    assert entry["worktree"]["inspection_failed"] is True
    assert str(wt) in entry["worktree"]["note"]
