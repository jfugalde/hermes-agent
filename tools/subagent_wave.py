"""Wave delivery for isolated subagents: the harness lands each finished child's commits on one
wave branch, ``hermes-wave/<id>``, so the parent reviews and ships one branch per batch.

One ``SubagentWave`` per ``delegate_task`` call (shared by its async units). Children branch from
the wave tip; ``deliver`` runs under the wave's lock: rebase the child's own commits onto the
current tip (in the child's worktree), then advance the wave ref with an old-value check. The ref
is checked out nowhere, so the parent checkout never moves, and it exists only once something
landed. Children never touch it: conflicts, merge commits, uncommitted edits and duplicate patches
are reported, never resolved or flattened by the harness.
"""

from __future__ import annotations

import logging
import subprocess
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

WAVE_BRANCH_PREFIX = "hermes-wave/"
_REBASE_TIMEOUT = 120
_ZERO_OID = "0" * 40


class SubagentWave:
    """Integration branch for one delegation batch; thread-safe."""

    def __init__(self, wave_id: str) -> None:
        self.branch = WAVE_BRANCH_PREFIX + wave_id.replace("/", "-")
        self.ref = "refs/heads/" + self.branch
        self.repo_root: Optional[str] = None
        self._base: Optional[str] = None
        self._lock = threading.Lock()
        self._delivered = 0
        self._tip: Optional[str] = None

    def start_point(self, repo_root: str) -> Optional[str]:
        """Commit a new child branches from: the current wave tip (the repo's HEAD until something
        lands). None when *repo_root* is not this wave's repository (that child is not delivered)."""
        from tools.subagent_worktree import _run_git
        with self._lock:
            if self.repo_root is None:
                head = _run_git(["rev-parse", "HEAD"], cwd=repo_root)
                if head.returncode != 0:
                    return None
                self.repo_root, self._base = repo_root, head.stdout.strip()
            if repo_root != self.repo_root:
                return None
            return self._tip or self._base

    def summary(self) -> Optional[dict[str, Any]]:
        """``{branch, tip, delivered}`` once at least one child landed, else None."""
        if not self._delivered:
            return None
        return {"branch": self.branch, "tip": self._tip, "delivered": self._delivered}

    def deliver(self, info: dict[str, str]) -> dict[str, Any]:
        """Land the child's commits on the wave. Never raises; the result says what happened."""
        result: dict[str, Any] = {"wave_branch": self.branch, "delivered": False}
        try:
            with self._lock:
                return self._deliver_locked(info, result)
        except Exception as exc:  # a delivery failure must not lose the child's result entry
            logger.warning("subagent wave: delivery of %s failed: %s", info.get("branch"), exc, exc_info=True)
            result["reason"] = f"delivery error: {exc}"
            return result

    def _deliver_locked(self, info: dict[str, str], result: dict[str, Any]) -> dict[str, Any]:
        from hermes_cli._subprocess_compat import noninteractive_repo_git_env
        from tools.subagent_worktree import _run_git
        path = info.get("path", "")
        env = noninteractive_repo_git_env(path)
        if env is None:
            result["reason"] = "git filter discovery failed"
            return result

        def git(*args: str, timeout: int = 30):
            return _run_git(list(args), cwd=path, env=env, timeout=timeout)

        tip = self._tip or self._base or ""
        refusal = self._precheck(git, tip)
        if refusal:
            result["reason"] = refusal
            return result
        before = int(git("rev-list", "--count", f"{tip}..HEAD").stdout.strip() or 0)
        if before == 0:
            result["reason"] = "no commits to deliver"
            return result
        ident = git("log", "-1", "--format=%cn%x00%ce", "HEAD").stdout.strip().split("\x00")
        rebase_env = dict(env, GIT_COMMITTER_NAME=ident[0], GIT_COMMITTER_EMAIL=ident[-1])
        try:
            rebased = _run_git(["rebase", "--no-autosquash", tip], cwd=path, env=rebase_env, timeout=_REBASE_TIMEOUT)
        except subprocess.TimeoutExpired:
            git("rebase", "--abort")  # a killed rebase must not leave the tree half-rebased
            raise
        if rebased.returncode != 0:
            conflicted = git("diff", "--name-only", "--diff-filter=U").stdout.split()
            git("rebase", "--abort")
            result["conflict"] = sorted(conflicted)
            result["reason"] = ("rebase onto the wave tip conflicted; the child's branch is unchanged"
                                if conflicted else f"rebase failed: {rebased.stderr.strip()[:200]}")
            return result
        return self._advance(git, tip, before, result)

    @staticmethod
    def _precheck(git, tip: str) -> Optional[str]:
        """Reason to refuse delivery before touching history, or None."""
        if git("status", "--porcelain", "--untracked-files=normal").stdout.strip():
            return "uncommitted changes in the worktree; only committed work is delivered"
        if git("rev-list", "--merges", f"{tip}..HEAD").stdout.strip():
            return "merge commits are not delivered (rebasing would flatten them); keep history linear"
        return None

    def _advance(self, git, tip: str, before: int, result: dict[str, Any]) -> dict[str, Any]:
        new = git("rev-parse", "HEAD").stdout.strip()
        after = int(git("rev-list", "--count", f"{tip}..HEAD").stdout.strip() or 0)
        if before != after:
            result["dropped_as_redundant"] = before - after
        if after == 0:
            # HEAD now equals the wave tip: nothing of the child's is missing from the wave.
            result["tip"] = new
            result["reason"] = "every commit was already on the wave (identical patches)"
            return result
        old = self._tip or _ZERO_OID
        moved = git("update-ref", "-m", f"hermes wave: deliver {after} commit(s)", self.ref, new, old)
        if moved.returncode != 0:
            # No ``tip``: the commits landed nowhere, so the caller must keep the child's branch.
            result["reason"] = f"wave ref moved outside the harness: {moved.stderr.strip()[:200]}"
            return result
        self._tip, self._delivered = new, self._delivered + 1
        result.update(delivered=True, commits=after, tip=new)
        logger.info("subagent wave: delivered %d commit(s) to %s @ %s", after, self.branch, new[:12])
        return result
