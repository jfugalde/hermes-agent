"""Behaviour of ``lsp.shared``'s tri-state, end to end through ``LSPService.create_from_config``.

The contract: ``auto`` (the default — key absent, ``null`` or the literal ``"auto"``) attaches to
the host broker **iff** a broker socket exists at the endpoint the client would use; ``true``
always tries the broker (warning + private fallback when it is unreachable); ``false`` never uses
it.  These tests drive the real config loader against a temp ``HERMES_HOME``, the real
:class:`agent.lsp.manager.LSPService` (its own thread + event loop), the real broker over a unix
socket, and the mock language server as a subprocess — no source-text inspection.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

from agent.lsp.broker import LSPBroker
from agent.lsp.manager import LSPService, resolve_shared
from agent.lsp.servers import SERVERS, ServerContext, ServerDef, SpawnSpec

pytestmark = pytest.mark.platforms("linux")

MOCK_SERVER = str(Path(__file__).with_name("_mock_lsp_server.py"))


@contextlib.asynccontextmanager
async def running_broker(tmp_path: Path):
    """A real in-process broker on a short unix-socket path (same shape as ``test_broker.py``).

    AF_UNIX caps a socket path at ~108 bytes and pytest's basetemp can be deeper than that, so
    the socket lives under ``/tmp`` while the state file stays in ``tmp_path``.
    """
    broker = LSPBroker(
        socket_path=Path("/tmp") / f"hlsp-{uuid.uuid4().hex[:12]}.sock",
        state_path=tmp_path / "broker-state.json", idle_timeout=600.0,
    )
    await broker.start()
    task = asyncio.create_task(broker.serve_forever())
    try:
        yield broker
    finally:
        broker.close()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(task, timeout=20)


async def wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.fixture
def mock_pyright(monkeypatch):
    """Route ``.py`` files to the mock language server, as ``pyright`` would be routed."""
    target_index = next(i for i, s in enumerate(SERVERS) if s.server_id == "pyright")
    original = SERVERS[target_index]

    def _spawn(root: str, ctx: ServerContext) -> SpawnSpec:
        return SpawnSpec(
            command=[sys.executable, MOCK_SERVER], workspace_root=root, cwd=root,
            env={"MOCK_LSP_SCRIPT": "errors"}, initialization_options={},
        )

    SERVERS[target_index] = ServerDef(
        server_id="pyright", extensions=original.extensions, resolve_root=lambda fp, ws: ws,
        build_spawn=_spawn, seed_first_push=False, description="mock pyright",
    )
    try:
        yield
    finally:
        SERVERS[target_index] = original


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A trusted git workspace holding one ``.py`` file (cwd = operator root ⇒ trusted)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "pyproject.toml").write_text("", encoding="utf-8")
    (repo / "x.py").write_text("print('hi')\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    return repo


def write_lsp_config(body: str) -> None:
    """Persist a config.yaml under the test's ``HERMES_HOME`` (``""`` = present but empty)."""
    Path(os.environ["HERMES_HOME"], "config.yaml").write_text(body, encoding="utf-8")


def only_client(svc: LSPService):
    clients = list(svc._clients.values())
    assert len(clients) == 1, clients
    return clients[0]


# ---- tri-state resolution --------------------------------------------------


def test_resolve_shared_tristate(tmp_path: Path) -> None:
    """``auto`` keys on socket existence; explicit booleans are honored unconditionally."""
    sock = tmp_path / "broker.sock"
    sock.write_text("", encoding="utf-8")  # only existence is probed, not the socket type
    missing = str(tmp_path / "nope.sock")

    assert resolve_shared(None, str(sock)) is True
    assert resolve_shared("auto", str(sock)) is True
    assert resolve_shared("AUTO", str(sock)) is True
    assert resolve_shared(None, missing) is False
    assert resolve_shared("auto", missing) is False
    # Explicit opt-in always tries the broker (the client falls back with a warning).
    assert resolve_shared(True, missing) is True
    assert resolve_shared("true", missing) is True
    # ... and explicit opt-out never does, even when a live socket exists.
    assert resolve_shared(False, str(sock)) is False
    assert resolve_shared("false", str(sock)) is False
    # A malformed value degrades to auto instead of silently choosing a side.
    assert resolve_shared("maybe", str(sock)) is True
    assert resolve_shared("maybe", missing) is False


# ---- behaviour through the service ----------------------------------------


@pytest.mark.asyncio
async def test_auto_shared_attaches_when_a_broker_socket_exists(tmp_path, workspace, mock_pyright, monkeypatch):
    """No ``lsp`` block at all + a live broker ⇒ the service's clients attach to it."""
    async with running_broker(tmp_path) as broker:
        monkeypatch.setenv("HERMES_LSP_BROKER_SOCKET", str(broker.socket_path))
        svc = LSPService.create_from_config()
        assert svc is not None
        try:
            diags = await asyncio.to_thread(svc.get_diagnostics_sync, str(workspace / "x.py"))
            assert svc.get_status()["shared"] is True
            client = only_client(svc)
            assert client.attach_info is not None, "client never got a hermes/attach reply"
            assert client._proc is None, "client spawned a private server instead of attaching"
            assert await wait_until(lambda: len(broker.clients) == 1), "broker saw no client"
            assert len(broker.servers) == 1
            assert diags, "diagnostics never travelled back through the broker"
        finally:
            await asyncio.to_thread(svc.shutdown)  # let the broker's loop process the disconnect


@pytest.mark.asyncio
async def test_auto_shared_spawns_locally_without_a_socket_and_without_a_warning(
    tmp_path, workspace, mock_pyright, monkeypatch, caplog
):
    """No ``lsp`` block + no socket ⇒ private spawn, and nothing to warn about."""
    monkeypatch.setenv("HERMES_LSP_BROKER_SOCKET", str(tmp_path / "nope" / "broker.sock"))
    with caplog.at_level(logging.WARNING, logger="agent.lsp.client"):
        svc = LSPService.create_from_config()
        assert svc is not None
        try:
            diags = await asyncio.to_thread(svc.get_diagnostics_sync, str(workspace / "x.py"))
            assert svc.get_status()["shared"] is False
            client = only_client(svc)
            assert client.attach_info is None
            assert client._proc is not None, "the client did not spawn a private server"
            assert diags
        finally:
            await asyncio.to_thread(svc.shutdown)
    noise = [r.getMessage() for r in caplog.records if "broker" in r.getMessage().lower()]
    assert noise == [], noise


@pytest.mark.asyncio
async def test_explicit_shared_false_stays_local_even_with_a_live_broker(
    tmp_path, workspace, mock_pyright, monkeypatch
):
    """``shared: false`` opts out unconditionally: the running broker sees nothing."""
    async with running_broker(tmp_path) as broker:
        monkeypatch.setenv("HERMES_LSP_BROKER_SOCKET", str(broker.socket_path))
        write_lsp_config("lsp:\n  shared: false\n")
        svc = LSPService.create_from_config()
        assert svc is not None
        try:
            diags = await asyncio.to_thread(svc.get_diagnostics_sync, str(workspace / "x.py"))
            assert svc.get_status()["shared"] is False
            client = only_client(svc)
            assert client._proc is not None
            assert client.attach_info is None
            assert diags
            assert broker.clients == {} and broker.servers == {}
        finally:
            await asyncio.to_thread(svc.shutdown)


@pytest.mark.asyncio
async def test_explicit_shared_true_falls_back_with_a_warning_without_a_socket(
    tmp_path, workspace, mock_pyright, monkeypatch, caplog
):
    """``shared: true`` without a broker keeps the pre-existing warn-once + private fallback."""
    missing = tmp_path / "nope" / "broker.sock"
    monkeypatch.setenv("HERMES_LSP_BROKER_SOCKET", str(missing))
    write_lsp_config("lsp:\n  shared: true\n")
    with caplog.at_level(logging.WARNING, logger="agent.lsp.client"):
        svc = LSPService.create_from_config()
        assert svc is not None
        try:
            diags = await asyncio.to_thread(svc.get_diagnostics_sync, str(workspace / "x.py"))
            assert svc.get_status()["shared"] is True
            client = only_client(svc)
            assert client._proc is not None
            assert diags
        finally:
            await asyncio.to_thread(svc.shutdown)
    warnings = [r.getMessage() for r in caplog.records if "no LSP broker socket" in r.getMessage()]
    assert len(warnings) == 1, warnings
