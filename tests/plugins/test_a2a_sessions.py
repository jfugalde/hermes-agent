"""A2A delegation sessions (ADR-001) — handles, ownership, modes, idempotency, lifecycle.

The clock is injected everywhere it matters: no test sleeps to reach an expiry.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from gateway.config import PlatformConfig
from plugins.platforms.a2a import protocol, sessions
from plugins.platforms.a2a.adapter import A2AAdapter

ENV_VARS = ("A2A_SESSION_IDLE_TTL", "A2A_SESSION_MAX_LIFETIME", "A2A_SESSION_MAX_CONCURRENT_PER_PEER",
            "A2A_SESSION_RETENTION_EPHEMERAL", "A2A_SESSION_RETENTION_CONTINUAL",
            "A2A_SESSION_IDEMPOTENCY_WINDOW", "A2A_SESSION_REQUIRE_SERVER_HANDLES",
            "A2A_SESSION_SWEEP_INTERVAL", "A2A_REPLY_TIMEOUT", "A2A_MAX_PINGPONG_TURNS")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """Every test owns its Hermes home: the registry and transcripts never touch the real one."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


@pytest.fixture
def loop():
    """A real event loop on its own thread — the adapter marshals dispatch onto one."""
    running = asyncio.new_event_loop()
    thread = threading.Thread(target=running.run_forever, daemon=True)
    thread.start()
    try:
        yield running
    finally:
        def cancel_pending() -> None:  # a never-answered run must not outlive the test
            for task in asyncio.all_tasks(running):
                task.cancel()
        running.call_soon_threadsafe(cancel_pending)
        running.call_soon_threadsafe(running.stop)
        thread.join(timeout=5)


async def _no_run(event):  # a run that never answers: the task stays in flight
    await asyncio.sleep(30)


async def _ready(event):  # the gateway's handler is present; the stub replaces handle_message
    return None


def _reply_with(text: str, box: dict):
    async def handler(event):
        box["adapter"]._resolve_task(event.message_id, protocol.STATE_COMPLETED, text)
    return handler


def wait_until(predicate, timeout: float = 5.0) -> bool:
    """Poll a background worker's effect; never a fixed sleep."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def make_adapter(loop, handler=_no_run, extra=None, reply_text="PONG"):
    """An adapter wired to ``loop``; ``handle_message`` is stubbed so no gateway is needed."""
    adapter = A2AAdapter(PlatformConfig(enabled=True, extra=dict(extra or {})))
    adapter._loop = loop
    adapter._message_handler = _ready
    if reply_text is not None:
        box: dict = {}
        patched = _reply_with(reply_text, box)
        box["adapter"] = adapter
        handler = patched if handler is _no_run else handler
    adapter.handle_message = handler
    return adapter


def message(text="hello", context_id="", mode="", request_id="", extra_meta=None):
    msg = protocol.text_message(protocol.ROLE_USER, text, context_id=context_id)
    hermes = {}
    if mode:
        hermes["mode"] = mode
    if request_id:
        hermes["requestId"] = request_id
    meta = dict(extra_meta or {})
    if hermes:
        meta["hermes"] = hermes
    if meta:
        msg["metadata"] = meta
    return {"message": msg}


def send(adapter, params, peer="peer-a", agent=None):
    return adapter._rpc_message_send(1, params, peer, agent=agent)


def task_of(response):
    assert "error" not in response, response
    return response["result"]


def use_clock(adapter, start=1_000_000.0):
    """Inject a manually-advanced clock into the adapter's session manager."""
    now = [start]
    adapter.session_manager.clock = lambda: now[0]
    return now


# ---------------------------------------------------------------- handles and modes

class TestServerHandle:
    def test_a_send_without_a_context_opens_a_server_session(self, home, loop):
        adapter = make_adapter(loop)
        task = task_of(send(adapter, message("hi")))
        handle = task["contextId"]
        assert sessions.is_server_handle(handle)
        assert handle.startswith("hs_")
        assert len(handle) > 20
        # mode defaults to ephemeral, and the caller can read it back off the task
        assert task["metadata"]["hermes"]["mode"] == "ephemeral"
        assert task["metadata"]["hermes"]["ephemeral"] is True
        assert task["metadata"]["hermes"]["expiresAt"].endswith("Z")

    def test_two_sends_without_a_context_get_distinct_handles(self, home, loop):
        adapter = make_adapter(loop)
        first = task_of(send(adapter, message("one")))["contextId"]
        second = task_of(send(adapter, message("two")))["contextId"]
        assert first != second


class TestEphemeral:
    def test_an_ephemeral_session_closes_when_its_task_ends(self, home, loop):
        adapter = make_adapter(loop)
        task = task_of(send(adapter, message("hi", mode="ephemeral")))
        row = adapter.session_manager.registry.get("peer-a", "", task["contextId"])
        assert row is not None and row["state"] == sessions.CLOSED
        assert row["closed_at"] is not None

    def test_sending_to_a_closed_handle_is_context_not_found(self, home, loop):
        adapter = make_adapter(loop)
        handle = task_of(send(adapter, message("hi", mode="ephemeral")))["contextId"]
        response = send(adapter, message("again", context_id=handle))
        assert response["error"]["code"] == protocol.ERR_CONTEXT_NOT_FOUND == -32001
        assert response["error"]["message"] == "context not found"

    def test_input_required_keeps_an_ephemeral_session_open(self, home, loop):
        adapter = make_adapter(loop, reply_text=protocol.INPUT_REQUIRED_MARKER + " which one?")
        task = task_of(send(adapter, message("hi", mode="ephemeral")))
        assert task["status"]["state"] == protocol.STATE_INPUT_REQUIRED
        row = adapter.session_manager.registry.get("peer-a", "", task["contextId"])
        assert row["state"] == sessions.IDLE
        # ... and the peer may answer in the same context
        assert "error" not in send(adapter, message("that one", context_id=task["contextId"]))


class TestContinual:
    def test_a_continual_session_resumes_the_same_handle(self, home, loop):
        adapter = make_adapter(loop)
        first = task_of(send(adapter, message("one", mode="continual")))
        second = task_of(send(adapter, message("two", context_id=first["contextId"])))
        assert second["contextId"] == first["contextId"]
        row = adapter.session_manager.registry.get("peer-a", "", first["contextId"])
        assert row["mode"] == sessions.MODE_CONTINUAL and row["state"] == sessions.IDLE
        # the same session, so the run continued rather than starting over
        assert len(adapter.tasks.list(context_id=first["contextId"])[0]) == 2


# ---------------------------------------------------------------- ownership

class TestOwnership:
    def test_another_peer_cannot_reuse_a_handle(self, home, loop):
        adapter = make_adapter(loop)
        handle = task_of(send(adapter, message("hi", mode="continual"), peer="peer-a"))["contextId"]
        response = send(adapter, message("mine now", context_id=handle), peer="peer-b")
        assert response["error"]["code"] == -32001
        assert response["error"]["message"] == "context not found"

    def test_another_agent_route_cannot_reuse_a_handle(self, home, loop):
        extra = {"agents": {"dev": {"profile": "default", "local": True},
                            "ops": {"profile": "default", "local": True}}}
        adapter = make_adapter(loop, extra=extra)
        dev, ops = adapter._agents["dev"], adapter._agents["ops"]
        handle = task_of(send(adapter, message("hi", mode="continual"), agent=dev))["contextId"]
        response = send(adapter, message("hi", context_id=handle), agent=ops)
        assert response["error"]["code"] == -32001

    def test_tasks_get_and_cancel_respect_the_peer(self, home, loop):
        adapter = make_adapter(loop)
        handle = task_of(send(adapter, message("hi", mode="continual")))["contextId"]
        task_id = adapter.tasks.list(context_id=handle)[0][0]["task_id"]
        assert adapter._rpc_tasks_get(1, {"taskId": task_id}, peer="peer-b")["error"]["code"] == -32001
        assert adapter._rpc_tasks_cancel(1, {"taskId": task_id}, peer="peer-b")["error"]["code"] == -32001
        assert "error" not in adapter._rpc_tasks_get(1, {"taskId": task_id}, peer="peer-a")


class TestLegacyContexts:
    def test_a_client_chosen_context_is_namespaced_per_peer(self, home, loop):
        adapter = make_adapter(loop)
        first = task_of(send(adapter, message("a", context_id="shared-ctx"), peer="peer-a"))
        second = task_of(send(adapter, message("b", context_id="shared-ctx"), peer="peer-b"))
        assert first["contextId"] == second["contextId"] == "shared-ctx"
        # each peer owns its own row for the same string
        row_a = adapter.session_manager.registry.get("peer-a", "", "shared-ctx")
        row_b = adapter.session_manager.registry.get("peer-b", "", "shared-ctx")
        assert row_a and row_b and row_a["peer"] != row_b["peer"]
        assert row_a["mode"] == sessions.MODE_CONTINUAL

    def test_transcripts_of_two_peers_do_not_collide(self, home, loop):
        adapter = make_adapter(loop)
        send(adapter, message("from a", context_id="shared-ctx"), peer="peer-a")
        send(adapter, message("from b", context_id="shared-ctx"), peer="peer-b")
        log_a = protocol.load_conversation("shared-ctx", peer="peer-a", agent="")
        log_b = protocol.load_conversation("shared-ctx", peer="peer-b", agent="")
        assert log_a[0]["text"] == "from a" and [e["role"] for e in log_a] == ["user", "agent"]
        assert log_b[0]["text"] == "from b" and [e["role"] for e in log_b] == ["user", "agent"]

    def test_dotted_and_undotted_ids_keep_separate_transcripts(self, home, loop):
        adapter = make_adapter(loop)
        send(adapter, message("dotted", context_id="a.b"))
        send(adapter, message("flat", context_id="ab"))
        assert protocol.load_conversation("a.b", peer="peer-a")[0]["text"] == "dotted"
        assert protocol.load_conversation("ab", peer="peer-a")[0]["text"] == "flat"
        assert protocol._conv_path("a.b", "peer-a", "") != protocol._conv_path("ab", "peer-a", "")

    def test_require_server_handles_refuses_client_ids(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"require_server_handles": True}})
        response = send(adapter, message("hi", context_id="my-own-id"))
        assert response["error"]["code"] == -32001
        # a server handle still works
        assert "error" not in send(adapter, message("hi", mode="continual"))


# ---------------------------------------------------------------- owner-scoped identity

class TestOwnerScopedIdentity:
    """Two peers may pick the same legacy contextId: nothing internal may key on the bare handle."""

    def test_two_peers_with_one_legacy_context_get_distinct_gateway_chat_ids(self, home, loop):
        adapter = make_adapter(loop)
        chat_ids = []

        async def capture(event):
            chat_ids.append(event.source.chat_id)
            adapter._resolve_task(event.message_id, protocol.STATE_COMPLETED, f"reply:{event.source.chat_id}")

        adapter.handle_message = capture
        first = task_of(send(adapter, message("from a", context_id="shared"), peer="peer-a"))
        second = task_of(send(adapter, message("from b", context_id="shared"), peer="peer-b"))
        # The wire is unchanged: each peer reads back exactly the contextId it chose.
        assert first["contextId"] == second["contextId"] == "shared"
        # ... but the live Hermes conversations are two distinct, owner-scoped ones.
        assert len(chat_ids) == 2 and chat_ids[0] != chat_ids[1]
        assert all(chat_id.startswith("a2a:") for chat_id in chat_ids)
        # Neither peer's run nor transcript ever sees the other's turn.
        assert [e["text"] for e in protocol.load_conversation("shared", peer="peer-a")] == \
            ["from a", "reply:" + chat_ids[0]]
        assert [e["text"] for e in protocol.load_conversation("shared", peer="peer-b")] == \
            ["from b", "reply:" + chat_ids[1]]

    def test_the_turn_counters_of_two_peers_are_independent(self, home, loop):
        adapter = make_adapter(loop)
        send(adapter, message("a1", context_id="shared", mode="continual"), peer="peer-a")
        send(adapter, message("b1", context_id="shared", mode="continual"), peer="peer-b")
        send(adapter, message("a2", context_id="shared", mode="continual"), peer="peer-a")
        # peer-a has had two turns of the same conversation, peer-b only one.
        assert adapter._turns.track(sessions.live_id("peer-a", "", "shared")) == 3
        assert adapter._turns.track(sessions.live_id("peer-b", "", "shared")) == 2

    def test_closing_one_peers_legacy_context_leaves_the_others_open(self, home, loop):
        adapter = make_adapter(loop)
        task_of(send(adapter, message("a", context_id="ctx1", mode="continual"), peer="peer-a"))
        task_of(send(adapter, message("b", context_id="ctx1", mode="continual"), peer="peer-b"))
        assert adapter._rpc_session_close(1, {"contextId": "ctx1"}, peer="peer-b")["result"] == {"closed": True}
        registry = adapter.session_manager.registry
        assert registry.get("peer-b", "", "ctx1")["state"] == sessions.CLOSED
        assert registry.get("peer-a", "", "ctx1")["state"] == sessions.IDLE
        # peer-a still owns its session; peer-b's is gone for good.
        assert "error" not in send(adapter, message("again", context_id="ctx1"), peer="peer-a")
        assert send(adapter, message("late", context_id="ctx1"), peer="peer-b")["error"]["code"] == -32001

    def test_settling_one_peers_task_leaves_the_others_row_alone(self, home, loop):
        adapter = make_adapter(loop)
        task_of(send(adapter, message("a", context_id="ctx1", mode="continual"), peer="peer-a"))
        before = adapter.session_manager.registry.get("peer-a", "", "ctx1")
        other = task_of(send(adapter, message("b", context_id="ctx1", mode="continual"), peer="peer-b"))
        # peer-b's run finishes: its settle must not touch peer-a's row.
        adapter._settle_task(adapter.tasks.get(other["id"]), protocol.STATE_COMPLETED)
        after = adapter.session_manager.registry.get("peer-a", "", "ctx1")
        assert after["state"] == before["state"] == sessions.IDLE
        assert after["last_active_at"] == before["last_active_at"]
        assert after["expires_at"] == before["expires_at"]
        assert adapter.session_manager.registry.get("peer-b", "", "ctx1")["state"] == sessions.IDLE

    def test_cancelling_one_peers_task_leaves_the_others_pending_run(self, home, loop, monkeypatch):
        monkeypatch.setenv("A2A_REPLY_TIMEOUT", "10")
        adapter = make_adapter(loop, reply_text=None)  # runs never answer on their own
        params = [message(text, context_id="ctx1", mode="continual") for text in ("a", "b")]
        for param in params:
            param["configuration"] = {"blocking": False}
        mine = task_of(send(adapter, params[0], peer="peer-a"))
        theirs = task_of(send(adapter, params[1], peer="peer-b"))
        assert adapter._rpc_tasks_cancel(1, {"taskId": theirs["id"]}, peer="peer-b")["result"]["status"]["state"] \
            == protocol.STATE_CANCELED
        assert adapter.tasks.get(mine["id"])["state"] == protocol.STATE_WORKING
        assert adapter.session_manager.registry.get("peer-a", "", "ctx1")["state"] == sessions.RUNNING


# ---------------------------------------------------------------- idempotency

class TestIdempotency:
    def test_a_replayed_request_returns_the_same_task_without_a_second_run(self, home, loop):
        adapter = make_adapter(loop)
        runs = []
        base = adapter.handle_message

        async def counting(event):
            runs.append(event.message_id)
            await base(event)

        adapter.handle_message = counting
        first = task_of(send(adapter, message("once", request_id="req-1")))
        second = task_of(send(adapter, message("once", request_id="req-1")))
        assert second["id"] == first["id"]
        assert len(runs) == 1
        assert second["contextId"] == first["contextId"]

    def test_a_different_request_id_is_a_new_run(self, home, loop):
        adapter = make_adapter(loop)
        first = task_of(send(adapter, message("one", request_id="req-1")))
        second = task_of(send(adapter, message("two", request_id="req-2")))
        assert second["id"] != first["id"]

    def test_the_same_request_id_from_another_peer_is_not_a_replay(self, home, loop):
        adapter = make_adapter(loop)
        first = task_of(send(adapter, message("one", request_id="req-1"), peer="peer-a"))
        second = task_of(send(adapter, message("one", request_id="req-1"), peer="peer-b"))
        assert second["id"] != first["id"]

    def test_a_replay_outside_the_window_runs_again(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"idempotency_window": "1h"}})
        now = use_clock(adapter)
        first = task_of(send(adapter, message("one", request_id="req-1")))
        now[0] += 7200
        second = task_of(send(adapter, message("one", request_id="req-1")))
        assert second["id"] != first["id"]

    def test_concurrent_retries_dispatch_once_and_share_one_task(self, home, loop):
        """Two threads with one requestId: exactly one run, one task id on both answers.

        The claim is taken before dispatch, so the second caller can only ever see the winner's
        task — a plain read-then-record pair let both dispatch and let the later one overwrite the
        earlier claim.
        """
        adapter = make_adapter(loop)
        dispatched, started, release = [], threading.Event(), threading.Event()

        async def hold(event):
            dispatched.append(event.message_id)
            started.set()
            await asyncio.to_thread(release.wait, 10)
            adapter._resolve_task(event.message_id, protocol.STATE_COMPLETED, "DONE")

        adapter.handle_message = hold
        responses: list = []

        def call() -> None:
            responses.append(send(adapter, message("once", mode="continual", request_id="req-race")))

        workers = [threading.Thread(target=call) for _ in range(2)]
        for worker in workers:
            worker.start()
        assert started.wait(10), "one of the two sends must dispatch"
        release.set()
        for worker in workers:
            worker.join(15)
        assert len(dispatched) == 1, "a concurrent retry must not start a second run"
        assert len(responses) == 2
        ids = {task_of(response)["id"] for response in responses}
        assert ids == {dispatched[0]}
        # One task on record, not one per caller.
        stored, _next_offset = adapter.tasks.list(context_id=responses[0]["result"]["contextId"])
        assert len(stored) == 1


# ---------------------------------------------------------------- blocking modes

class TestNonBlocking:
    def test_blocking_false_returns_before_the_run_finishes(self, home, loop, monkeypatch):
        monkeypatch.setenv("A2A_REPLY_TIMEOUT", "1")
        adapter = make_adapter(loop, reply_text=None)  # the run never answers within the call
        params = message("long job", mode="continual")
        params["configuration"] = {"blocking": False}
        task = task_of(send(adapter, params))
        assert task["status"]["state"] in (protocol.STATE_SUBMITTED, protocol.STATE_WORKING)
        assert task["contextId"]

    def test_blocking_true_still_waits_for_the_reply(self, home, loop):
        adapter = make_adapter(loop)
        params = message("job", mode="continual")
        params["configuration"] = {"blocking": True}
        task = task_of(send(adapter, params))
        assert task["status"]["state"] == protocol.STATE_COMPLETED


# ---------------------------------------------------------------- forwarded, non-blocking

def _forwarding_adapter(loop):
    """An adapter whose only route is a non-local agent (i.e. it must forward)."""
    adapter = make_adapter(loop, extra={"agents": {"dev": {"profile": "worker", "local": False}}})
    return adapter, adapter._agents["dev"]


class TestForwardedNonBlocking:
    """A forwarded delegation must not hold the HTTP response for the whole remote run."""

    def test_a_non_blocking_forward_returns_working_before_it_finishes(self, home, loop):
        adapter, agent = _forwarding_adapter(loop)
        release, called = threading.Event(), threading.Event()

        def slow_forward(agent_arg, peer, context_id, framed_text, *, input_id=None):
            called.set()
            release.wait(10)
            return "FORWARDED", protocol.STATE_COMPLETED

        adapter._forward_to_profile = slow_forward
        params = message("delegate", mode="continual")
        params["configuration"] = {"blocking": False}
        task = task_of(send(adapter, params, agent=agent))
        # Answered while the forward is still running...
        assert task["status"]["state"] == protocol.STATE_WORKING
        assert called.wait(5)
        assert not release.is_set()
        assert task["metadata"]["hermes"]["mode"] == "continual"
        # ... and the outcome still lands, so tasks/get tells the same story as tasks/send.
        release.set()
        assert wait_until(lambda: adapter._rpc_tasks_get(
            1, {"taskId": task["id"]}, agent=agent, peer="peer-a")["result"]["status"]["state"]
            == protocol.STATE_COMPLETED)
        assert not adapter._pending
        # The session envelope comes back with the send, and the session survived the forward.
        assert task["metadata"]["hermes"]["mode"] == "continual"
        assert adapter.session_manager.registry.get("peer-a", "dev", task["contextId"])["state"] == sessions.IDLE

    def test_cancel_during_a_forwarded_run_cancels_the_task(self, home, loop):
        adapter, agent = _forwarding_adapter(loop)
        release = threading.Event()

        def slow_forward(agent_arg, peer, context_id, framed_text, *, input_id=None):
            release.wait(10)
            return "LATE", protocol.STATE_COMPLETED

        adapter._forward_to_profile = slow_forward
        params = message("delegate", mode="continual")
        params["configuration"] = {"blocking": False}
        task = task_of(send(adapter, params, agent=agent))
        assert adapter._rpc_tasks_cancel(1, {"taskId": task["id"]}, agent=agent, peer="peer-a") \
            ["result"]["status"]["state"] == protocol.STATE_CANCELED
        # The remote run finishes later; its reply must not resurrect the cancelled task.
        release.set()
        assert wait_until(lambda: not adapter._pending)
        assert adapter.tasks.get(task["id"])["state"] == protocol.STATE_CANCELED
        assert adapter.session_manager.registry.get("peer-a", "dev", task["contextId"])["state"] == sessions.IDLE

    def test_a_blocking_forward_still_answers_with_the_run(self, home, loop):
        adapter, agent = _forwarding_adapter(loop)
        adapter._forward_to_profile = lambda *a, **kw: ("SYNC", protocol.STATE_COMPLETED)
        params = message("delegate", mode="continual")
        params["configuration"] = {"blocking": True}
        task = task_of(send(adapter, params, agent=agent))
        assert task["status"]["state"] == protocol.STATE_COMPLETED
        assert "SYNC" in json.dumps(task)


# ---------------------------------------------------------------- session RPCs

class TestSessionRpc:
    def test_open_returns_a_handle_mode_and_expiry(self, home, loop):
        adapter = make_adapter(loop)
        result = adapter._rpc_session_open(1, {})["result"]
        assert result["contextId"].startswith("hs_")
        assert result["mode"] == "continual"  # explicit open defaults to continual
        assert result["expiresAt"].endswith("Z")

    def test_open_with_an_unsupported_mode_is_invalid_params(self, home, loop):
        adapter = make_adapter(loop)
        response = adapter._rpc_session_open(1, {"mode": "forever"})
        assert response["error"]["code"] == protocol.ERR_INVALID_PARAMS

    def test_list_returns_only_the_callers_sessions(self, home, loop):
        adapter = make_adapter(loop)
        mine = adapter._rpc_session_open(1, {}, peer="peer-a")["result"]["contextId"]
        adapter._rpc_session_open(1, {}, peer="peer-b")
        listed = adapter._rpc_session_list(1, {}, peer="peer-a")["result"]["sessions"]
        assert [s["contextId"] for s in listed] == [mine]
        assert set(listed[0]) == {"contextId", "mode", "state", "agent", "createdAt", "lastActiveAt", "expiresAt"}
        assert listed[0]["state"] in (sessions.OPEN, sessions.RUNNING, sessions.IDLE)

    def test_close_closes_and_a_foreign_close_is_context_not_found(self, home, loop):
        adapter = make_adapter(loop)
        handle = adapter._rpc_session_open(1, {}, peer="peer-a")["result"]["contextId"]
        assert adapter._rpc_session_close(1, {"contextId": handle}, peer="peer-b")["error"]["code"] == -32001
        assert adapter._rpc_session_close(1, {"contextId": handle}, peer="peer-a")["result"] == {"closed": True}
        # closing twice is idempotent: the caller's own handle, already in the state it asked for
        assert adapter._rpc_session_close(1, {"contextId": handle}, peer="peer-a")["result"] == {"closed": True}

    def test_close_cancels_the_in_flight_run(self, home, loop, monkeypatch):
        monkeypatch.setenv("A2A_REPLY_TIMEOUT", "5")
        adapter = make_adapter(loop, reply_text=None)
        params = message("long job", mode="continual")
        params["configuration"] = {"blocking": False}
        task = task_of(send(adapter, params))
        assert adapter._pending, "the run should still be in flight"
        assert adapter._rpc_session_close(1, {"contextId": task["contextId"]}, peer="peer-a")["result"] == {"closed": True}
        assert not adapter._pending, "close must drop the pending reply future"
        stored = adapter.tasks.get(task["id"])
        assert stored["state"] == protocol.STATE_CANCELED


# ---------------------------------------------------------------- lifecycle

class TestLifecycle:
    def test_idle_ttl_expires_an_idle_session(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"idle_ttl": 100, "max_lifetime": 100000}})
        now = use_clock(adapter)
        handle = task_of(send(adapter, message("hi", mode="continual")))["contextId"]
        now[0] += 101
        counts = adapter.session_manager.reap()
        assert counts["expired"] == 1
        row = adapter.session_manager.registry.get("peer-a", "", handle)
        assert row["state"] == sessions.EXPIRED
        assert send(adapter, message("late", context_id=handle))["error"]["code"] == -32001

    def test_max_lifetime_expires_a_busy_session(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"idle_ttl": 100000, "max_lifetime": 500}})
        now = use_clock(adapter)
        handle = task_of(send(adapter, message("hi", mode="continual")))["contextId"]
        now[0] += 200
        assert adapter.session_manager.reap()["expired"] == 0  # still inside its lifetime
        now[0] += 400
        assert adapter.session_manager.reap()["expired"] == 1
        assert adapter.session_manager.registry.get("peer-a", "", handle)["state"] == sessions.EXPIRED

    def test_a_due_session_is_refused_without_waiting_for_the_sweep(self, home, loop):
        """Expiry is enforced on access: no reap() call has to happen first."""
        adapter = make_adapter(loop, extra={"sessions": {"idle_ttl": 100, "max_lifetime": 100000}})
        now = use_clock(adapter)
        handle = task_of(send(adapter, message("hi", mode="continual")))["contextId"]
        assert adapter.session_manager.registry.get("peer-a", "", handle)["state"] == sessions.IDLE
        now[0] += 101  # past idle_ttl; the background sweep never runs in this test
        assert send(adapter, message("late", context_id=handle))["error"]["code"] == -32001
        assert adapter.session_manager.registry.get("peer-a", "", handle)["state"] == sessions.EXPIRED

    def test_expiry_on_access_cancels_an_in_flight_run(self, home, loop, monkeypatch):
        """Past its lifetime a session expires through the reap path — its run is cancelled."""
        monkeypatch.setenv("A2A_REPLY_TIMEOUT", "10")
        adapter = make_adapter(loop, reply_text=None, extra={"sessions": {"max_lifetime": 60}})
        now = use_clock(adapter)
        params = message("long job", mode="continual")
        params["configuration"] = {"blocking": False}
        task = task_of(send(adapter, params))
        assert adapter.session_manager.registry.get("peer-a", "", task["contextId"])["state"] == sessions.RUNNING
        now[0] += 61
        assert send(adapter, message("late", context_id=task["contextId"]))["error"]["code"] == -32001
        stored = adapter.tasks.get(task["id"])
        assert stored["state"] == protocol.STATE_CANCELED
        assert not adapter._pending, "the expired session's reply future is dropped"

    def test_close_of_a_due_session_is_context_not_found(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"idle_ttl": 100, "max_lifetime": 100000}})
        now = use_clock(adapter)
        handle = adapter._rpc_session_open(1, {}, peer="peer-a")["result"]["contextId"]
        now[0] += 101  # due, and no sweep has run
        assert adapter._rpc_session_close(1, {"contextId": handle}, peer="peer-a")["error"]["code"] == -32001
        assert adapter.session_manager.registry.get("peer-a", "", handle)["state"] == sessions.EXPIRED

    def test_purge_deletes_rows_and_transcripts_past_retention(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"retention_ephemeral": 10, "retention_continual": 20}})
        now = use_clock(adapter)
        handle = task_of(send(adapter, message("hi", mode="ephemeral")))["contextId"]
        transcript = protocol._conv_path(handle, "peer-a", "")
        assert transcript.exists()
        now[0] += 1000
        assert adapter.session_manager.reap()["purged"] == 1
        assert adapter.session_manager.registry.get("peer-a", "", handle) is None
        assert not transcript.exists()

    def test_retention_differs_by_mode(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"retention_ephemeral": 10, "retention_continual": 100}})
        now = use_clock(adapter)
        ephemeral = task_of(send(adapter, message("e", mode="ephemeral")))["contextId"]
        continual = task_of(send(adapter, message("c", mode="continual")))["contextId"]
        manager = adapter.session_manager
        # Lifecycle calls take the owner's row, never a bare wire handle.
        manager.close(manager.registry.get("peer-a", "", continual))
        now[0] += 50
        assert adapter.session_manager.reap()["purged"] == 1  # only the ephemeral one
        assert adapter.session_manager.registry.get("peer-a", "", ephemeral) is None
        assert adapter.session_manager.registry.get("peer-a", "", continual) is not None

    def test_the_registry_survives_an_adapter_restart(self, home, loop):
        adapter = make_adapter(loop)
        handle = task_of(send(adapter, message("hi", mode="continual")))["contextId"]
        first_row = adapter.session_manager.registry.get("peer-a", "", handle)
        adapter.session_manager.registry.close()
        adapter._sessions = None  # simulate a fresh process: no in-memory caches at all

        revived = make_adapter(loop)
        task = task_of(send(revived, message("again", context_id=handle)))
        assert task["contextId"] == handle
        row = revived.session_manager.registry.get("peer-a", "", handle)
        assert row["created_at"] == first_row["created_at"]
        assert row["mode"] == sessions.MODE_CONTINUAL
        # continuity means the transcript was appended, not restarted
        assert [e["text"] for e in protocol.load_conversation(handle, peer="peer-a")] == ["hi", "PONG", "again", "PONG"]

    def test_concurrent_sessions_per_peer_are_capped(self, home, loop):
        adapter = make_adapter(loop, extra={"sessions": {"max_concurrent_per_peer": 2}})
        assert "error" not in adapter._rpc_session_open(1, {}, peer="peer-a")
        assert "error" not in adapter._rpc_session_open(1, {}, peer="peer-a")
        assert adapter._rpc_session_open(1, {}, peer="peer-a")["error"]["code"] == protocol.ERR_RATE_LIMITED

    def test_metrics_publish_session_gauges(self, home, loop):
        adapter = make_adapter(loop)
        adapter._rpc_session_open(1, {"mode": "continual"}, peer="peer-a")
        adapter._rpc_session_open(1, {"mode": "ephemeral"}, peer="peer-a")
        snapshot = protocol.metrics.snapshot()
        assert snapshot["a2a_sessions_active_continual"] >= 1
        assert snapshot["a2a_sessions_active_ephemeral"] >= 1
        assert "a2a_sessions_idle" in snapshot
        assert "a2a_sessions_expired_total" in snapshot


# ---------------------------------------------------------------- config

class TestSessionConfig:
    def test_defaults_match_the_adr(self, home, monkeypatch):
        limits = sessions.SessionLimits.resolve(None, lambda name: "")
        assert limits.idle_ttl == 7200 and limits.max_lifetime == 604800
        assert limits.max_concurrent_per_peer == 20
        assert limits.retention_ephemeral == 604800 and limits.retention_continual == 2592000
        assert limits.idempotency_window == 86400
        assert limits.require_server_handles is False

    def test_extra_config_beats_the_env(self, home, monkeypatch):
        monkeypatch.setenv("A2A_SESSION_IDLE_TTL", "60")
        limits = sessions.SessionLimits.resolve({"sessions": {"idle_ttl": "2h"}}, lambda n: "")
        assert limits.idle_ttl == 7200

    def test_env_is_read_when_the_block_is_silent(self, home):
        limits = sessions.SessionLimits.resolve(None, lambda name: {"A2A_SESSION_IDLE_TTL": "90m"}.get(name, ""))
        assert limits.idle_ttl == 5400
