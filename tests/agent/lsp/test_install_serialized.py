"""Installs of different packages never overlap.

Every npm/pnpm/yarn recipe writes the same ``<HERMES_HOME>/lsp`` prefix, so two installers
running at once race on package.json / the lockfile / node_modules. ``build_spawn`` runs off
the LSP loop in worker threads, so ``try_install`` must serialize installs process-wide, not
per package, and ``hermes lsp install`` runs in its own process, so host-wide as well.
"""

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

from agent.lsp import install


def test_different_packages_install_one_at_a_time(monkeypatch):
    monkeypatch.setattr(install, "_install_results", {})
    active = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def fake_do_install(pkg):
        with guard:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        time.sleep(0.05)
        with guard:
            active["now"] -= 1
        return f"/bin/{pkg}"

    monkeypatch.setattr(install, "_do_install", fake_do_install)
    pkgs = ["pkg-a", "pkg-b", "pkg-c", "pkg-a"]
    results = {}
    threads = [threading.Thread(target=lambda p=p: results.setdefault(p, install.try_install(p)))
               for p in pkgs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert active["peak"] == 1
    assert results == {"pkg-a": "/bin/pkg-a", "pkg-b": "/bin/pkg-b", "pkg-c": "/bin/pkg-c"}


def test_a_package_is_installed_once(monkeypatch):
    monkeypatch.setattr(install, "_install_results", {})
    calls = []
    monkeypatch.setattr(install, "_do_install", lambda pkg: calls.append(pkg) or f"/bin/{pkg}")
    threads = [threading.Thread(target=install.try_install, args=("pkg-a",)) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert calls == ["pkg-a"]


_CHILD = textwrap.dedent("""
    import os, sys, time
    from pathlib import Path
    from agent.lsp import install

    run = Path(sys.argv[1])

    def fake_do_install(pkg):
        try:
            os.close(os.open(run / "inside", os.O_CREAT | os.O_EXCL))
        except FileExistsError:
            (run / f"overlap-{os.getpid()}").touch()
            return None
        time.sleep(0.3)
        os.unlink(run / "inside")
        return "/bin/" + pkg

    install._do_install = fake_do_install
    (run / f"ready-{os.getpid()}").touch()
    while not (run / "go").exists():
        time.sleep(0.01)
    print(install.try_install(sys.argv[2]))
""")


def test_installs_in_two_processes_never_overlap(tmp_path):
    """`hermes lsp install` and a gateway are different processes sharing one prefix."""
    run = tmp_path / "run"
    run.mkdir()
    repo = Path(__file__).resolve().parents[3]
    env = {**os.environ, "HERMES_HOME": str(tmp_path / "home"), "PYTHONPATH": str(repo)}
    children = [subprocess.Popen([sys.executable, "-c", _CHILD, str(run), pkg], cwd=repo, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for pkg in ("pkg-a", "pkg-b")]
    try:
        deadline = time.monotonic() + 60
        while len(list(run.glob("ready-*"))) < 2:
            assert time.monotonic() < deadline, "children never got ready"
            assert all(c.poll() is None for c in children), [c.communicate() for c in children]
            time.sleep(0.02)
        (run / "go").touch()
        outputs = [c.communicate(timeout=60) for c in children]
    finally:
        for c in children:
            c.kill()
    assert [c.returncode for c in children] == [0, 0], outputs
    assert not list(run.glob("overlap-*")), "two processes were inside _do_install at once"
    assert sorted(out.strip() for out, _err in outputs) == ["/bin/pkg-a", "/bin/pkg-b"]
    assert (tmp_path / "home" / "lsp" / ".install.lock").exists()
