"""Wave delivery contract: the harness, not the child, lands each finished child's commits on one
wave branch (``hermes-wave/<id>``), serially, without losing or silently dropping work.

- Children branch from the wave tip; a completed child's commits are rebased onto the current tip
  and the wave ref advances with an old-value check. The child branch and tree are then removed.
- A conflict aborts the rebase and is reported with the files; the wave tip does not move.
- Commits already on the wave (duplicate patches) are reported, never silently counted as delivered.
- Merge commits and uncommitted edits are refused, not flattened or lost.
- Parallel deliveries all land (no retry starvation) and the parent checkout is never touched.
"""

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import subagent_worktree as sw
from tools.subagent_wave import SubagentWave
from tools.delegate_tool_child_run import _ChildRun


def _git(args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=check)


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], repo)
    _git(["config", "user.email", "test@test"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / "shared.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    return repo


def _child(repo, wave, name, files, msg=None):
    info = sw.create_subagent_worktree(str(repo), name, wave=wave)
    assert info is not None
    wt = Path(info["path"])
    for rel, text in files.items():
        (wt / rel).write_text(text, encoding="utf-8")
    _git(["add", "-A"], wt)
    _git(["commit", "-q", "-m", msg or f"{name} work"], wt)
    return info


def _wave_files(repo, wave):
    return set(_git(["ls-tree", "-r", "--name-only", wave.ref], repo).stdout.split())


def test_children_branch_from_the_wave_and_both_deliver(repo):
    head = _git(["rev-parse", "HEAD"], repo).stdout.strip()
    wave = SubagentWave("w1")
    a = _child(repo, wave, "a", {"a.txt": "a\n"})
    b = _child(repo, wave, "b", {"b.txt": "b\n"})
    da, db = wave.deliver(a), wave.deliver(b)
    assert da["delivered"] is True and db["delivered"] is True
    assert db["wave_branch"] == "hermes-wave/w1" and db["commits"] == 1
    assert {"a.txt", "b.txt", "shared.txt"} <= _wave_files(repo, wave)
    # linear: b sits on top of a
    log = _git(["log", "--format=%s", wave.ref], repo).stdout.split("\n")
    assert log[:2] == ["b work", "a work"]
    # the parent checkout never moved
    assert _git(["rev-parse", "HEAD"], repo).stdout.strip() == head
    assert _git(["status", "--porcelain"], repo).stdout == ""


def test_conflict_aborts_and_keeps_the_wave_tip(repo):
    wave = SubagentWave("w2")
    a = _child(repo, wave, "a", {"shared.txt": "line1\nA\nline3\n"})
    b = _child(repo, wave, "b", {"shared.txt": "line1\nB\nline3\n"})
    assert wave.deliver(a)["delivered"] is True
    tip = _git(["rev-parse", wave.ref], repo).stdout.strip()
    res = wave.deliver(b)
    assert res["delivered"] is False
    assert res["conflict"] == ["shared.txt"]
    assert _git(["rev-parse", wave.ref], repo).stdout.strip() == tip
    # no rebase left half-done in the child tree; its commit is still on its branch
    wt = Path(b["path"])
    assert _git(["status", "--porcelain"], wt).stdout == ""
    assert _git(["log", "-1", "--format=%s"], wt).stdout.strip() == "b work"


def test_duplicate_patch_is_reported_not_counted(repo):
    wave = SubagentWave("w3")
    a = _child(repo, wave, "a", {"same.txt": "x\n"}, msg="a adds same")
    b = _child(repo, wave, "b", {"same.txt": "x\n"}, msg="b adds same")
    assert wave.deliver(a)["delivered"] is True
    res = wave.deliver(b)
    assert res["delivered"] is False
    assert res["dropped_as_redundant"] == 1
    assert "already on the wave" in res["reason"]


def test_merge_commits_are_refused(repo):
    wave = SubagentWave("w4")
    info = sw.create_subagent_worktree(str(repo), "m", wave=wave)
    wt = Path(info["path"])
    _git(["checkout", "-q", "-b", "side"], wt)
    (wt / "side.txt").write_text("s\n", encoding="utf-8")
    _git(["add", "-A"], wt)
    _git(["commit", "-q", "-m", "side"], wt)
    _git(["checkout", "-q", info["branch"]], wt)
    (wt / "main.txt").write_text("m\n", encoding="utf-8")
    _git(["add", "-A"], wt)
    _git(["commit", "-q", "-m", "main side"], wt)
    _git(["merge", "-q", "--no-ff", "-m", "merge side", "side"], wt)
    res = wave.deliver(info)
    assert res["delivered"] is False and "merge" in res["reason"]
    assert _git(["rev-parse", "--verify", "-q", wave.ref], repo, check=False).returncode != 0


def test_uncommitted_edits_are_refused(repo):
    wave = SubagentWave("w5")
    info = _child(repo, wave, "d", {"d.txt": "d\n"})
    (Path(info["path"]) / "loose.txt").write_text("not committed\n", encoding="utf-8")
    res = wave.deliver(info)
    assert res["delivered"] is False and "uncommitted" in res["reason"]


def test_parallel_deliveries_all_land(repo):
    wave = SubagentWave("w6")
    infos = [_child(repo, wave, f"p{i}", {f"p{i}.txt": f"{i}\n"}) for i in range(8)]
    results = [None] * len(infos)

    def run(i):
        results[i] = wave.deliver(infos[i])

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(infos))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(r["delivered"] for r in results), results
    assert {f"p{i}.txt" for i in range(8)} <= _wave_files(repo, wave)
    assert _git(["rev-list", "--merges", wave.ref], repo).stdout == ""


def test_completed_child_is_delivered_and_its_branch_pruned(repo):
    wave = SubagentWave("w7")
    info = _child(repo, wave, "c", {"c.txt": "c\n"})
    run = _ChildRun(SimpleNamespace(), SimpleNamespace(), 0, "goal", None, None)
    run.worktree_info, run.wave = info, wave
    entry = run.attach_worktree({"task_index": 0, "status": "completed"})
    assert entry["delivery"]["delivered"] is True
    assert entry["worktree"]["pruned"] is True
    assert _git(["branch", "--list", info["branch"]], repo).stdout.strip() == ""
    assert "c.txt" in _wave_files(repo, wave)
    assert wave.summary() == {"branch": "hermes-wave/w7", "tip": entry["delivery"]["tip"], "delivered": 1}


def test_failed_child_is_not_delivered(repo):
    wave = SubagentWave("w8")
    info = _child(repo, wave, "f", {"f.txt": "f\n"})
    run = _ChildRun(SimpleNamespace(), SimpleNamespace(), 0, "goal", None, None)
    run.worktree_info, run.wave = info, wave
    entry = run.attach_worktree({"task_index": 0, "status": "failed"})
    assert "delivery" not in entry
    assert _git(["rev-parse", "--verify", "-q", wave.ref], repo, check=False).returncode != 0
    assert entry["worktree"]["commits"] == 1  # kept for the parent to inspect


def test_wave_with_no_deliveries_leaves_no_ref(repo):
    wave = SubagentWave("w9")
    info = sw.create_subagent_worktree(str(repo), "idle", wave=wave)
    run = _ChildRun(SimpleNamespace(), SimpleNamespace(), 0, "goal", None, None)
    run.worktree_info, run.wave = info, wave
    run.attach_worktree({"task_index": 0, "status": "completed"})
    assert _git(["rev-parse", "--verify", "-q", wave.ref], repo, check=False).returncode != 0
    assert wave.summary() is None


def test_context_note_names_the_wave_and_forbids_history_edits(repo):
    wave = SubagentWave("w10")
    info = sw.create_subagent_worktree(str(repo), "n", wave=wave)
    note = sw.build_worktree_context_note(info)
    assert "hermes-wave/w10" in note
    assert "Do not rebase" in note


def test_ref_moved_outside_keeps_the_childs_work(repo):
    """If the wave ref cannot advance, nothing landed: the child's branch must survive finalize."""
    wave = SubagentWave("w11")
    info = _child(repo, wave, "x", {"x.txt": "x\n"})
    _git(["update-ref", wave.ref, "HEAD"], repo)  # someone else created the wave ref
    run = _ChildRun(SimpleNamespace(), SimpleNamespace(), 0, "goal", None, None)
    run.worktree_info, run.wave = info, wave
    entry = run.attach_worktree({"task_index": 0, "status": "completed"})
    assert entry["delivery"]["delivered"] is False
    assert "tip" not in entry["delivery"]
    assert entry["worktree"]["commits"] == 1
    assert _git(["log", "-1", "--format=%s", info["branch"]], repo).stdout.strip() == "x work"


def test_rebase_that_raises_is_aborted(repo, monkeypatch):
    """A rebase killed mid-way (timeout) must not leave the child's tree in a half-rebased state."""
    wave = SubagentWave("w12")
    a = _child(repo, wave, "a", {"shared.txt": "line1\nA\nline3\n"})
    b = _child(repo, wave, "b", {"shared.txt": "line1\nB\nline3\n"})
    assert wave.deliver(a)["delivered"] is True
    real = sw._run_git

    def killed(args, cwd, timeout=30, env=None):
        res = real(args, cwd, timeout=timeout, env=env)
        if args[0] == "rebase" and args[1] != "--abort":
            raise subprocess.TimeoutExpired(args, timeout)
        return res

    monkeypatch.setattr(sw, "_run_git", killed)
    res = wave.deliver(b)
    assert res["delivered"] is False and "delivery error" in res["reason"]
    wt = Path(b["path"])
    assert _git(["status", "--porcelain"], wt).stdout == ""
    assert _git(["log", "-1", "--format=%s"], wt).stdout.strip() == "b work"
