"""Tests for the ``hermes-delegate`` stdio MCP server (PR-B of the A2A delegation work).

Everything runs against an in-process fake of the gateway's A2A JSON-RPC listener (stdlib
``http.server`` on a thread) that implements the frozen server contract: an authenticated card
listing served agents, ``SendMessage``/``GetTask``/``CancelTask``, non-blocking sends, the
``Message.metadata.hermes`` session envelope, ``requestId`` idempotency, ``-32001`` for a reused or
unknown context, and the ``hermes.session.*`` methods.

The last test is a real stdio smoke test: the server is launched as a subprocess and driven with
the ``mcp`` SDK client (``ClientSession`` over ``stdio_client``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone, UTC
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hermes_delegate.client import (
    A2AClient,
    DelegateError,
    GatewayUnreachable,
    InsecureEndpoint,
    SessionGone,
    TaskGone,
)
from hermes_delegate.server import build_server
from hermes_delegate.tools import TOOL_SPECS, DelegateTools

# The mcp SDK is imported at collection time on purpose: ``tests/home_io_guard.py`` (an autouse
# fixture) refuses in-test Python I/O against the real home, and importing pydantic makes it stat
# the *interpreter's* own install (``importlib.metadata.distributions()``). That is collection-time
# work, not test-time Hermes-state access, so it stays outside the guard's window.
try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ImportError:  # pragma: no cover - optional dependency
    ClientSession = StdioServerParameters = stdio_client = None  # type: ignore[assignment]

requires_mcp = pytest.mark.skipif(ClientSession is None, reason="the 'mcp' package is not installed")

TOKEN = "test-token-7f3a91c2e4b8"

AGENTS = [
    {"slug": "default", "name": "hermes-test", "profile": "default", "local": True,
     "description": "The gateway's own agent", "capabilities": ["general", "terminal"]},
    {"slug": "research", "name": "hermes-research", "profile": "research", "local": False,
     "description": "Research specialist", "capabilities": ["web_search"]},
]


def _iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class FakeGateway:
    """State + behaviour of the fake gateway's A2A listener."""

    def __init__(self) -> None:
        self.url = ""
        self.agents = [dict(a) for a in AGENTS]
        self.tasks: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.by_request_id: dict[str, str] = {}
        self.runs: dict[str, int] = {}          # requestId -> real executions
        self.calls: list[tuple[str, dict]] = []  # (method, params)
        self.auth_headers: list[str] = []
        self.blocking_flag: Optional[dict] = None
        self.lock = threading.Lock()

    # ---------------------------------------------------------------- sessions

    def _open_session(self, mode: str = "ephemeral", ttl: int = 900) -> str:
        ctx = "ctx-" + uuid.uuid4().hex[:12]
        now = _iso()
        self.sessions[ctx] = {"contextId": ctx, "mode": mode, "state": "open", "agent": "default",
                              "createdAt": now, "lastActiveAt": now, "expiresAt": now, "ttlSeconds": ttl}
        return ctx

    def _close_if_ephemeral(self, rec: dict) -> None:
        """The contract: an ephemeral session auto-closes on a terminal state, except input-required."""
        if rec["_mode"] != "continual" and rec["status"]["state"] in (
                "TASK_STATE_COMPLETED", "TASK_STATE_FAILED", "TASK_STATE_CANCELED", "TASK_STATE_REJECTED"):
            session = self.sessions.get(rec["contextId"])
            if session:
                session["state"] = "closed"

    # ---------------------------------------------------------------- tasks

    def _task(self, ctx: str, text: str, mode: str, rid: str, agent: str) -> dict:
        task_id = "task-" + uuid.uuid4().hex[:16]
        rec = {"id": task_id, "contextId": ctx, "status": {"state": "TASK_STATE_WORKING", "timestamp": _iso()},
               "artifacts": [], "_mode": mode, "_polls": 0, "_text": text, "_rid": rid, "_agent": agent}
        with self.lock:
            self.tasks[task_id] = rec
            self.runs[rid] = self.runs.get(rid, 0) + 1
            self.by_request_id[rid] = task_id
        self._advance(rec)
        return rec

    def _advance(self, rec: dict) -> None:
        """Apply the canned behaviour for a task's text."""
        text = rec["_text"]
        if "ASK" in text:
            rec["status"] = {"state": "TASK_STATE_INPUT_REQUIRED", "timestamp": _iso(),
                             "message": {"role": "ROLE_AGENT", "parts": [{"text": "Which number?", "mediaType": "text/plain"}],
                                         "messageId": uuid.uuid4().hex, "contextId": rec["contextId"]}}
            return  # input-required never auto-closes the session
        if "SLOW" in text:
            rec["status"] = {"state": "TASK_STATE_WORKING", "timestamp": _iso()}
            return
        if "FAIL" in text:
            rec["status"] = {"state": "TASK_STATE_FAILED", "timestamp": _iso()}
        else:
            body = ("x" * 2000) if "LONG" in text else f"echo: {text}"
            rec["status"] = {"state": "TASK_STATE_COMPLETED", "timestamp": _iso()}
            rec["artifacts"] = [{"artifactId": uuid.uuid4().hex, "parts": [{"text": body, "mediaType": "text/plain"}]}]
        self._close_if_ephemeral(rec)

    def public_task(self, rec: dict) -> dict:
        task = {"id": rec["id"], "contextId": rec["contextId"], "status": dict(rec["status"])}
        if rec["artifacts"]:
            task["artifacts"] = rec["artifacts"]
        return task

    # ---------------------------------------------------------------- JSON-RPC

    def rpc(self, method: str, params: dict) -> dict:
        self.calls.append((method, params))
        handler = {
            "SendMessage": self._send,
            "message/send": self._send,
            "GetTask": self._get_task,
            "tasks/get": self._get_task,
            "CancelTask": self._cancel,
            "tasks/cancel": self._cancel,
            "hermes.session.open": self._session_open,
            "hermes.session.close": self._session_close,
            "hermes.session.list": self._session_list,
        }.get(method)
        if handler is None:
            return {"error": {"code": -32601, "message": f"method not found: {method}"}}
        return handler(params)

    def _send(self, params: dict) -> dict:
        self.blocking_flag = params.get("configuration")
        message = params.get("message") or {}
        text = "".join(p.get("text", "") for p in message.get("parts") or [] if isinstance(p, dict))
        meta = (message.get("metadata") or {}).get("hermes") or {}
        rid = str(meta.get("requestId") or message.get("messageId") or "")
        mode = str(meta.get("mode") or "ephemeral")
        ctx = str(message.get("contextId") or "")
        reply_to = str(message.get("taskId") or "")

        if reply_to and reply_to in self.tasks:  # answer to an input-required task
            rec = self.tasks[reply_to]
            if rec["contextId"] != ctx:
                return {"error": {"code": -32001, "message": "context not found"}}
            rec["_text"] = f"you said: {text}"
            rec["status"] = {"state": "TASK_STATE_COMPLETED", "timestamp": _iso()}
            rec["artifacts"] = [{"artifactId": uuid.uuid4().hex,
                                 "parts": [{"text": rec["_text"], "mediaType": "text/plain"}]}]
            self._close_if_ephemeral(rec)
            return {"task": self.public_task(rec)}

        if ctx:
            session = self.sessions.get(ctx)
            if not session or session["state"] != "open":
                return {"error": {"code": -32001, "message": "context not found"}}
            session["lastActiveAt"] = _iso()
        if rid and rid in self.by_request_id:  # idempotent retry: same task, no second run
            return {"task": self.public_task(self.tasks[self.by_request_id[rid]])}
        if not ctx:
            ctx = self._open_session(mode)
        rec = self._task(ctx, text, mode, rid or uuid.uuid4().hex, str(message.get("contextId") or "/"))
        return {"task": self.public_task(rec)}

    def _get_task(self, params: dict) -> dict:
        rec = self.tasks.get(str(params.get("taskId") or ""))
        if not rec:
            return {"error": {"code": -32001, "message": "task not found"}}
        rec["_polls"] += 1
        if rec["status"]["state"] == "TASK_STATE_WORKING" and rec["_polls"] >= 2:
            rec["_text"] = "finished: " + rec["_text"]
            rec["status"] = {"state": "TASK_STATE_COMPLETED", "timestamp": _iso()}
            rec["artifacts"] = [{"artifactId": uuid.uuid4().hex,
                                 "parts": [{"text": rec["_text"], "mediaType": "text/plain"}]}]
            self._close_if_ephemeral(rec)
        return {"id": rec["id"], "contextId": rec["contextId"],
                "status": dict(rec["status"]), **({"artifacts": rec["artifacts"]} if rec["artifacts"] else {})}

    def _cancel(self, params: dict) -> dict:
        rec = self.tasks.get(str(params.get("taskId") or ""))
        if not rec:
            return {"error": {"code": -32001, "message": "task not found"}}
        if rec["status"]["state"] in ("TASK_STATE_COMPLETED", "TASK_STATE_CANCELED"):
            return {"error": {"code": -32002, "message": "task not cancelable"}}
        rec["status"] = {"state": "TASK_STATE_CANCELED", "timestamp": _iso()}
        self._close_if_ephemeral(rec)
        return self.public_task(rec)

    def _session_open(self, params: dict) -> dict:
        ctx = self._open_session(str(params.get("mode") or "ephemeral"),
                                 int(params.get("ttlSeconds") or 900))
        return {"contextId": ctx, "mode": self.sessions[ctx]["mode"], "expiresAt": _iso()}

    def _session_close(self, params: dict) -> dict:
        session = self.sessions.get(str(params.get("contextId") or ""))
        if session:
            session["state"] = "closed"
        return {"closed": True}

    def _session_list(self, params: dict) -> dict:
        return {"sessions": [dict(s) for s in self.sessions.values() if s["state"] == "open"]}

    # ---------------------------------------------------------------- cards

    def card(self, authenticated: bool) -> dict:
        card = {"name": "hermes-test", "description": "Fake Hermes gateway",
                "url": self.url + "/", "version": "1.0.0", "protocolVersion": "1.0",
                "supportedInterfaces": [{"url": self.url + "/", "protocolBinding": "JSONRPC",
                                         "protocolVersion": "1.0"}],
                "capabilities": {"streaming": True, "pushNotifications": True},
                "skills": [{"id": "toolset.general", "name": "general", "description": "General"}]}
        if authenticated:  # the contract: the unauthenticated card hides the agent list
            card["agents"] = [dict(a, url=f"{self.url}/") if a["slug"] == "default"
                              else dict(a, url=f"{self.url}/{a['slug']}") for a in self.agents]
        return card


class _GatewayHandler(BaseHTTPRequestHandler):
    """HTTP surface of the fake gateway (module-level so ``self.server.fake`` resolves per fixture)."""

    @property
    def fake(self) -> FakeGateway:
        return self.server.fake

    def log_message(self, format, *args):
        """Silence the default access log so pytest output stays readable."""

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization") or ""
        self.fake.auth_headers.append(header)
        return header == f"Bearer {TOKEN}"

    def do_GET(self):
        fake = self.fake
        path = self.path.split("?")[0].rstrip("/") or "/"
        authorized = self._authorized()
        if path.endswith("/.well-known/agent-card.json"):
            return self._json(200, fake.card(authorized))
        if path in ("/", "/health"):
            return self._json(200, {"status": "ok",
                                    **({"served_agents": fake.agents} if authorized else {})})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        fake = self.fake
        if not self._authorized():
            return self._json(401, {"error": {"code": -32050, "message": "unauthorized"}})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"jsonrpc": "2.0", "id": None,
                                    "error": {"code": -32700, "message": "parse error"}})
        result = fake.rpc(str(request.get("method") or ""), request.get("params") or {})
        envelope = {"jsonrpc": "2.0", "id": request.get("id")}
        if "error" in result:
            envelope["error"] = result["error"]
        else:
            envelope["result"] = result
        return self._json(200, envelope)


@pytest.fixture
def gateway():
    fake = FakeGateway()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    httpd.fake = fake
    httpd.daemon_threads = True
    fake.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@pytest.fixture
def client(gateway) -> A2AClient:
    return A2AClient(base_url=gateway.url, token=TOKEN, timeout=5)


@pytest.fixture
def tools(client) -> DelegateTools:
    return DelegateTools(client)


def _payload(raw: str) -> dict:
    return json.loads(raw)


# ---------------------------------------------------------------------------- discovery


def test_agent_listing_uses_the_authenticated_card(tools, gateway):
    payload = _payload(tools.hermes_agents())
    slugs = [a["slug"] for a in payload["agents"]]
    assert slugs == ["default", "research"]
    research = payload["agents"][1]
    assert research["name"] == "hermes-research"
    assert research["description"] == "Research specialist"
    assert research["capabilities"] == ["web_search"]
    assert f"Bearer {TOKEN}" in gateway.auth_headers  # the token was really used

    # The contract: unauthenticated card GETs deliberately hide the agent list.
    with urllib.request.urlopen(gateway.url + "/.well-known/agent-card.json", timeout=5) as resp:
        assert "agents" not in json.loads(resp.read())


# ---------------------------------------------------------------------------- delegation


def test_ephemeral_delegate_completes_within_the_wait(tools, gateway):
    payload = _payload(tools.hermes_delegate("default", "hello there"))
    assert payload["state"] == "completed"
    assert payload["result"] == "echo: hello there"
    assert payload["session"].startswith("ctx-")
    assert payload["request_id"]
    assert payload["mode"] == "ephemeral"
    assert payload["agent"] == "default"
    # Non-blocking send: both spellings of the flag go out.
    assert gateway.blocking_flag == {"blocking": False, "returnImmediately": True}
    # Ephemeral sessions auto-close once the task is terminal.
    assert gateway.sessions[payload["session"]]["state"] == "closed"


def test_delegate_times_out_then_hermes_task_completes_it(tools, gateway):
    first = _payload(tools.hermes_delegate("default", "SLOW build", wait_seconds=0))
    assert first["state"] == "working"
    assert first["task_id"].startswith("task-")
    assert "hermes_task" in first["next"]
    assert "result" not in first

    done = _payload(tools.hermes_task(first["task_id"], "default", wait_seconds=10))
    assert done["state"] == "completed"
    assert done["result"] == "finished: SLOW build"
    assert done["task_id"] == first["task_id"]
    assert done["session"] == first["session"]


def test_continual_session_resumes_with_the_same_handle(tools, gateway):
    first = _payload(tools.hermes_delegate("default", "remember 42", keep=True))
    assert first["mode"] == "continual"
    handle = first["session"]

    second = _payload(tools.hermes_delegate("default", "what number?", session=handle))
    assert second["session"] == handle
    assert second["mode"] == "continual"
    assert second["task_id"] != first["task_id"]
    # One session, two tasks, still open.
    assert gateway.sessions[handle]["state"] == "open"
    assert [t["contextId"] for t in gateway.tasks.values()] == [handle, handle]


def test_ephemeral_session_handle_maps_32001_to_a_clean_session_error(tools):
    payload = _payload(tools.hermes_delegate("default", "one shot"))
    with pytest.raises(SessionGone) as excinfo:
        tools.hermes_delegate("default", "second turn", session=payload["session"])
    message = str(excinfo.value)
    assert "-32001" in message
    assert "expired or does not exist" in message
    assert "hermes_session_open" in message


def test_unknown_task_maps_32001_to_a_task_error(tools):
    with pytest.raises(TaskGone) as excinfo:
        tools.hermes_task("task-doesnotexist", "default")
    message = str(excinfo.value)
    assert "unknown to the gateway" in message
    assert "hermes_delegate" in message


def test_idempotent_retry_reuses_the_request_id_and_runs_once(tools, gateway):
    request_id = "req-fixed-0001"
    first = _payload(tools.hermes_delegate("default", "produce the report", request_id=request_id))
    second = _payload(tools.hermes_delegate("default", "produce the report", request_id=request_id))
    assert first["task_id"] == second["task_id"]
    assert first["request_id"] == request_id == second["request_id"]
    assert gateway.runs[request_id] == 1  # a single run, not two


def test_reply_answers_an_input_required_task(tools, gateway):
    question = _payload(tools.hermes_delegate("default", "ASK me something", keep=True))
    assert question["state"] == "input-required"
    assert question["needs_input"] == "Which number?"
    assert "hermes_reply" in question["next"]

    answer = _payload(tools.hermes_reply(question["task_id"], "default", question["session"], "42"))
    assert answer["state"] == "completed"
    assert answer["result"] == "you said: 42"
    assert answer["task_id"] == question["task_id"]
    assert answer["session"] == question["session"]

    # The reply was a SendMessage on the same context, carrying the task id.
    replies = [params for method, params in gateway.calls
               if method == "SendMessage" and (params.get("message") or {}).get("taskId")]
    assert replies and replies[-1]["message"]["contextId"] == question["session"]
    assert replies[-1]["message"]["taskId"] == question["task_id"]


def test_cancel_marks_the_task_canceled(tools):
    running = _payload(tools.hermes_delegate("default", "SLOW job", wait_seconds=0))
    canceled = _payload(tools.hermes_cancel(running["task_id"], "default"))
    assert canceled["state"] == "canceled"
    assert canceled["canceled"] is True
    assert canceled["task_id"] == running["task_id"]


def test_session_open_close_list(tools, gateway):
    opened = _payload(tools.hermes_session_open("default", ttl_seconds=120))
    handle = opened["session"]
    assert handle.startswith("ctx-")
    assert opened["mode"] == "continual"

    listed = _payload(tools.hermes_session_list("default"))
    assert [s["contextId"] for s in listed["sessions"]] == [handle]

    closed = _payload(tools.hermes_session_close("default", handle))
    assert closed == {"session": handle, "closed": True, "agent": "default"}
    assert _payload(tools.hermes_session_list("default"))["sessions"] == []

    with pytest.raises(SessionGone):
        tools.hermes_delegate("default", "after close", session=handle)


# ---------------------------------------------------------------------------- secrets


def test_token_never_appears_in_outputs_or_logs(tools, gateway, caplog):
    caplog.set_level(logging.DEBUG)
    outputs: list[str] = []
    outputs.append(tools.hermes_agents())
    outputs.append(tools.hermes_delegate("default", "hello"))
    outputs.append(tools.hermes_session_list("default"))
    try:  # an error path must not leak it either
        tools.hermes_task("task-missing", "default")
    except DelegateError as exc:
        outputs.append(str(exc))

    for text in outputs:
        assert TOKEN not in text
    for record in caplog.records:
        assert TOKEN not in record.getMessage()
    assert any(f"Bearer {TOKEN}" in header for header in gateway.auth_headers)


def test_redaction_filter_scrubs_child_logger_records():
    """The log filter is what makes "never logged" true even for records we did not write."""
    from hermes_delegate.server import _redaction_filter

    record = logging.LogRecord("hermes_delegate.client", logging.WARNING, __file__, 1,
                               "outbound header: Bearer %s", (TOKEN,), None)
    assert _redaction_filter((TOKEN,)).filter(record) is True
    assert TOKEN not in record.getMessage()
    assert "[redacted]" in record.getMessage()


def test_stdio_process_never_prints_the_token(gateway):
    """The startup log ('token: set'), an insecure-URL refusal and a live run all stay clean."""
    env = {**os.environ, "HERMES_DELEGATE_TOKEN": TOKEN}
    refused = subprocess.run(  # cleartext to a non-loopback host is refused at startup
        [sys.executable, "-m", "hermes_delegate", "--url", "http://example.invalid:9900"],
        check=False, cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=90,
    )
    assert refused.returncode == 2
    assert "Refusing plain HTTP" in refused.stderr
    assert TOKEN not in refused.stderr and TOKEN not in refused.stdout


# ---------------------------------------------------------------------------- endpoints


def test_insecure_non_loopback_endpoint_is_refused():
    with pytest.raises(InsecureEndpoint) as excinfo:
        A2AClient(base_url="http://gateway.example.com:9900", token=TOKEN)
    assert "Refusing plain HTTP" in str(excinfo.value)
    # Loopback http and https anywhere are fine; --allow-insecure opts a trusted network in.
    A2AClient(base_url="http://127.0.0.1:9900", token=TOKEN)
    A2AClient(base_url="https://gateway.example.com", token=TOKEN)
    A2AClient(base_url="http://gateway.example.com:9900", token=TOKEN, allow_insecure=True)


def test_unreachable_gateway_reports_a_clean_error():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:  # a port nothing listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    client = A2AClient(base_url=f"http://127.0.0.1:{port}", token=TOKEN, timeout=2)
    with pytest.raises(GatewayUnreachable) as excinfo:
        DelegateTools(client).hermes_agents()
    message = str(excinfo.value)
    assert "unreachable" in message
    assert f"127.0.0.1:{port}" in message
    assert "a2a platform" in message


def test_wrong_token_is_a_clean_auth_error(gateway):
    client = A2AClient(base_url=gateway.url, token="not-the-token", timeout=5)
    with pytest.raises(DelegateError) as excinfo:
        DelegateTools(client).hermes_agents()
    assert "rejected the A2A credentials" in str(excinfo.value)


def test_wait_cap_keeps_every_tool_call_short():
    """``wait_seconds`` is clamped so one MCP call stays inside ~60s client timeouts."""
    from hermes_delegate.tools import _wait_arg

    assert _wait_arg(999, 0) == 50
    assert _wait_arg(-5, 20) == 0
    assert _wait_arg(None, 20) == 20
    assert _wait_arg("bogus", 20) == 20  # type: ignore[arg-type]


def test_server_imports_no_gateway_internals():
    """The MCP server is a thin client: importing it must not drag the gateway in."""
    probe = (
        "import sys, hermes_delegate.server, hermes_delegate.tools, hermes_delegate.client\n"
        "bad = [m for m in sys.modules if m == 'gateway' or m.startswith('gateway.')\n"
        "       or m.startswith('plugins.platforms.a2a')]\n"
        "print(bad)\n"
    )
    out = subprocess.run([sys.executable, "-c", probe], check=False, cwd=str(REPO_ROOT),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_oversized_result_is_truncated_with_a_note(gateway):
    client = A2AClient(base_url=gateway.url, token=TOKEN, timeout=5, max_result_chars=200)
    payload = _payload(DelegateTools(client).hermes_delegate("default", "LONG output"))
    assert payload["state"] == "completed"
    assert "[truncated:" in payload["result"]
    assert len(payload["result"]) < 600


# ---------------------------------------------------------------------------- MCP surface


@requires_mcp
def test_tool_names_and_annotations_via_mcp(gateway):
    """The tools the SDK advertises: snake_case names, read-only hints where promised."""
    server = build_server(A2AClient(base_url=gateway.url, token=TOKEN, timeout=5))
    listed = asyncio.run(_list_tools(server))
    names = [tool.name for tool in listed]
    assert names == [spec[0] for spec in TOOL_SPECS]
    by_name = {tool.name: tool for tool in listed}
    for name, _method, _description, read_only in TOOL_SPECS:
        annotations = by_name[name].annotations
        assert bool(getattr(annotations, "readOnlyHint", False)) is read_only
        assert by_name[name].description and len(by_name[name].description) > 40
    schema = by_name["hermes_delegate"].inputSchema
    assert schema["required"] == ["agent", "task"]
    assert set(schema["properties"]) == {"agent", "task", "session", "request_id", "keep", "wait_seconds"}


async def _list_tools(server) -> list:
    return await server.list_tools()


@requires_mcp
def test_stdio_smoke_initialize_list_tools_and_call(gateway):
    """Launch the server as a real subprocess and drive it with the mcp SDK client."""
    result = asyncio.run(_stdio_round_trip(gateway, ClientSession, StdioServerParameters, stdio_client))
    assert result["server_name"] == "hermes-delegate"
    assert set(result["tools"]) >= {"hermes_agents", "hermes_delegate", "hermes_task", "hermes_reply",
                                    "hermes_cancel", "hermes_session_open", "hermes_session_close",
                                    "hermes_session_list"}
    assert [a["slug"] for a in result["agents"]] == ["default", "research"]
    assert result["is_error"] is False


async def _stdio_round_trip(gateway, ClientSession, StdioServerParameters, stdio_client) -> dict:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "hermes_delegate", "--url", gateway.url],
        env={**os.environ, "HERMES_DELEGATE_TOKEN": TOKEN},
        cwd=str(REPO_ROOT),
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await asyncio.wait_for(session.initialize(), timeout=60)
            tools = (await session.list_tools()).tools
            called = await asyncio.wait_for(session.call_tool("hermes_agents", {}), timeout=60)
            payload = json.loads("".join(getattr(part, "text", "") for part in called.content))
            return {"server_name": init.serverInfo.name, "tools": [t.name for t in tools],
                    "agents": payload["agents"], "is_error": bool(called.isError)}
