"""A2A v1.0 JSON-RPC client for the ``hermes-delegate`` MCP server.

Wire shapes mirror the server side in ``plugins/platforms/a2a/protocol.py`` (Task, Message, Parts,
states, error codes) and the outbound client conventions in ``plugins/platforms/a2a/tools.py``
(agent-card discovery with the legacy ``agent.json`` fallback, ``supportedInterfaces`` JSON-RPC
interface selection, ``SendMessageResponse`` unwrapping). The helpers are re-implemented here with
the stdlib only, on purpose: ``plugins.platforms.a2a`` imports the gateway, and this process is a
standalone stdio server that must not pull the gateway into its address space.

Two server features this client depends on (implemented in the sibling A2A session work):

* ``Message.metadata.hermes = {"mode": "ephemeral"|"continual", "requestId": str}`` — the session
  mode and the idempotency key. A repeated ``requestId`` within 24h returns the existing task
  instead of running again.
* non-blocking sends (``configuration.blocking=false``) so a tool call can return a task id and
  let the model poll. Both spellings of the flag are sent, so peers on either side of the rename
  understand it.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger("hermes_delegate")

#: ``A2A_PORT``'s default in ``plugins/platforms/a2a/adapter.py`` (``_DEFAULT_PORT``).
DEFAULT_PORT = 9900
DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"
PROTOCOL_VERSION = "1.0"

STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
STATE_WORKING = "TASK_STATE_WORKING"
STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
STATE_COMPLETED = "TASK_STATE_COMPLETED"
STATE_FAILED = "TASK_STATE_FAILED"
STATE_CANCELED = "TASK_STATE_CANCELED"
STATE_REJECTED = "TASK_STATE_REJECTED"
TERMINAL_STATES = frozenset({STATE_COMPLETED, STATE_FAILED, STATE_CANCELED, STATE_REJECTED})
#: States a caller stops waiting on: terminal, plus input-required (the agent is asking us a
#: question, so nothing will change until the model answers).
SETTLED_STATES = TERMINAL_STATES | {STATE_INPUT_REQUIRED}

ROLE_USER = "ROLE_USER"

#: A2A error code for "no such task / context". The session work reuses it for a reused, closed
#: or foreign ``contextId``; stock A2A uses it for an unknown task id. Callers pass ``missing=``
#: so the message names the thing the caller actually lost.
ERR_TASK_OR_CONTEXT_NOT_FOUND = -32001

#: Longest a single tool call may block, in seconds. Stays inside the ~60s default timeout of
#: MCP clients; longer work continues server-side and the model polls with ``hermes_task``.
MAX_WAIT_SECONDS = 50
DEFAULT_WAIT_SECONDS = 20
DEFAULT_MAX_RESULT_CHARS = 50_000

_POLL_FIRST, _POLL_MAX = 0.2, 2.0
#: How long a discovered agent list is reused, in seconds.
_AGENTS_TTL = 30.0


class DelegateError(RuntimeError):
    """A clean, model-facing failure. The message is safe to show (never contains the token)."""


class SessionGone(DelegateError):
    """The ``contextId`` handle expired, was closed, or belongs to another peer (A2A -32001)."""


class TaskGone(DelegateError):
    """The task id is unknown to the gateway (ended, trimmed, or the gateway restarted)."""


class AuthRejected(DelegateError):
    """The gateway refused the bearer token (HTTP 401/403) — never silently downgraded."""


class GatewayUnreachable(DelegateError):
    """No answer from the configured A2A endpoint."""


class InsecureEndpoint(DelegateError):
    """Plain HTTP to a non-loopback host without an explicit opt-in."""


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and loopback literals (``127.0.0.0/8``, ``::1``, bracketed IPv6)."""
    host = (host or "").strip().strip("[]").lower()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_endpoint(url: str, *, allow_insecure: bool = False) -> str:
    """Normalize an endpoint URL, refusing cleartext HTTP to a non-loopback host by default.

    The bearer token crosses this connection; sending it in the clear to another machine is only
    allowed for a loopback listener (the gateway's own default bind) or an explicit opt-in.
    """
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        raise DelegateError("No A2A endpoint configured. Set HERMES_DELEGATE_A2A_URL or pass --url.")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise DelegateError(f"A2A endpoint must be an http(s) URL, got {cleaned!r}.")
    if not parsed.hostname:
        raise DelegateError(f"A2A endpoint {cleaned!r} has no host.")
    if parsed.scheme == "http" and not is_loopback_host(parsed.hostname) and not allow_insecure:
        raise InsecureEndpoint(
            f"Refusing plain HTTP to non-loopback host {parsed.hostname!r}: the bearer token would "
            "cross the network in the clear. Use https://, point at 127.0.0.1, or pass "
            "--allow-insecure for a trusted network."
        )
    return cleaned


def resolve_endpoint(default: str = DEFAULT_URL) -> str:
    """Endpoint from ``HERMES_DELEGATE_A2A_URL``, else ``default``.

    An env var rather than ``config.yaml`` on purpose: this process is spawned by an *external*
    MCP client (Claude Desktop, Cursor, Codex), which has no way to read Hermes config.
    """
    # health: allow HX002 -- external MCP client launches this process; it cannot read config.yaml
    return (os.environ.get("HERMES_DELEGATE_A2A_URL") or "").strip() or default


def resolve_token(env_name: str = "HERMES_DELEGATE_TOKEN") -> str:
    """Bearer token from ``env_name`` (empty when unset — a loopback gateway may not need one)."""
    return (os.environ.get(env_name) or "").strip()


def redact(text: str, secrets: tuple[str, ...]) -> str:
    """Replace every configured secret occurrence in ``text`` — used on every outbound message."""
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[redacted]")
    return out


def text_part(text: str) -> dict:
    """A2A v1.0 text Part (member-presence discriminated — no ``kind`` field)."""
    return {"text": text, "mediaType": "text/plain"}


def build_message(text: str, *, context_id: str = "", task_id: str = "",
                  hermes_meta: Optional[dict] = None) -> dict:
    """A2A v1.0 user Message; ``contextId``/``taskId`` are carried *inside* the Message."""
    message: dict[str, Any] = {"role": ROLE_USER, "parts": [text_part(text)], "messageId": uuid.uuid4().hex}
    if context_id:
        message["contextId"] = context_id
    if task_id:
        message["taskId"] = task_id
    if hermes_meta:
        message["metadata"] = {"hermes": dict(hermes_meta)}
    return message


def unwrap_result(result: Any) -> dict:
    """v1.0 ``SendMessageResponse`` is one of ``task`` / ``message``; bare payloads pass through."""
    if isinstance(result, dict):
        if isinstance(result.get("task"), dict):
            return result["task"]
        if isinstance(result.get("message"), dict):
            return result["message"]
    return result if isinstance(result, dict) else {}


def extract_text(payload: Any) -> str:
    """Concatenated text of any ``parts`` in ``payload`` (Message, Task status/artifacts, params)."""
    if not isinstance(payload, dict):
        return str(payload or "")
    source = payload.get("message", payload) if isinstance(payload.get("message"), dict) else payload
    chunks: list[str] = []
    for part in source.get("parts", []) or []:
        if isinstance(part, dict) and isinstance(part.get("text"), str):
            chunks.append(part["text"])
        elif isinstance(part, dict) and isinstance(part.get("url"), str):
            chunks.append(f"[file: {part.get('filename') or part.get('name') or part['url']}]")
    return "\n".join(chunks).strip()


def task_state(task: dict) -> str:
    return str(((task or {}).get("status") or {}).get("state") or "")


def task_reply(task: dict) -> str:
    """The agent's text: final artifact first, then the status message (question/interim)."""
    for artifact in (task or {}).get("artifacts", []) or []:
        if text := extract_text(artifact):
            return text
    return extract_text((task or {}).get("status") or {})


def task_context_id(task: dict) -> str:
    return str((task or {}).get("contextId") or "")


def short_state(state: str) -> str:
    """``TASK_STATE_INPUT_REQUIRED`` -> ``input-required`` for model-facing output."""
    return (state or "").replace("TASK_STATE_", "").replace("_", "-").lower()


#: Card/root keys that carry the served-agent list. ``agents`` is the extended card's own member;
#: ``served_agents`` is what the gateway's authenticated root route answers today.
_AGENT_LIST_KEYS = ("agents", "servedAgents", "served_agents")


def _agent_entries(payload: Any) -> list[dict]:
    """Normalize every served-agent entry found in a card or root payload."""
    if not isinstance(payload, dict):
        return []
    raw: Any = None
    for key in _AGENT_LIST_KEYS:
        if isinstance(payload.get(key), list):
            raw = payload[key]
            break
    if raw is None and isinstance(payload.get("agents"), dict):
        raw = [dict(value, slug=value.get("slug") or key) if isinstance(value, dict) else None
               for key, value in payload["agents"].items()]
    entries: list[dict] = []
    for item in raw or []:
        if isinstance(item, str):
            item = {"slug": item}
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("id") or "").strip()
        entries.append({
            "slug": slug or "default",
            "name": str(item.get("name") or slug or "hermes"),
            "description": str(item.get("description") or ""),
            "capabilities": [str(c) for c in item.get("capabilities") or item.get("skills") or item.get("toolsets") or []],
            "url": str(item.get("url") or ""),
            "profile": str(item.get("profile") or ""),
            "local": bool(item.get("local", True)),
        })
    return entries


@dataclass
class A2AClient:
    """JSON-RPC client for one Hermes gateway A2A endpoint."""

    base_url: str = DEFAULT_URL
    token: str = ""
    allow_insecure: bool = False
    timeout: float = 60.0
    max_result_chars: int = DEFAULT_MAX_RESULT_CHARS

    def __post_init__(self) -> None:
        self.base_url = validate_endpoint(self.base_url, allow_insecure=self.allow_insecure)
        # Everything logged or returned passes through redact(); keep the raw token private.
        self._secrets: tuple[str, ...] = (self.token,) if self.token else ()
        self._agents: list[dict] = []
        self._agents_at: float = 0.0
        self._paths: dict[str, str] = {}

    # ------------------------------------------------------------------ transport

    def _headers(self) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "A2A-Version": PROTOCOL_VERSION,
            "User-Agent": "hermes-delegate-mcp/1",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _request(self, url: str, *, body: Optional[dict] = None) -> dict:
        """One HTTP round-trip -> parsed JSON object, with every failure mapped to a clean error."""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=self._headers(),
                                     method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace").strip()
            except (OSError, ValueError, AttributeError):  # body consumed/closed by urllib
                detail = ""
            raise self._redact_error(self._http_error(exc.code, detail)) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise GatewayUnreachable(self._clean(
                f"Hermes gateway unreachable at {self._endpoint()} ({reason}). Is the gateway "
                "running with the a2a platform enabled, and is HERMES_DELEGATE_A2A_URL right?"
            )) from None
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            raise DelegateError(self._clean(
                f"Hermes gateway at {self._endpoint()} returned a non-JSON response: {raw[:200]!r}"
            )) from None
        return payload if isinstance(payload, dict) else {"result": payload}

    def _http_error(self, code: int, detail: str) -> DelegateError:
        if code in (401, 403):
            return AuthRejected(self._clean(
                f"The Hermes gateway rejected the A2A credentials (HTTP {code}). Check the token in "
                "HERMES_DELEGATE_TOKEN (or the env var named by --token-env)."
                + (f" Detail: {detail}" if detail else "")
            ))
        if code == 429:
            return DelegateError("The Hermes gateway rate-limited the delegate (HTTP 429). Retry shortly.")
        return DelegateError(self._clean(
            f"HTTP {code} from the Hermes gateway at {self._endpoint()}"
            + (f": {detail}" if detail else "")
        ))

    def _clean(self, text: str) -> str:
        return redact(text, self._secrets)

    def _redact_error(self, err: Exception) -> Exception:
        if isinstance(err, DelegateError):
            return err
        return DelegateError(self._clean(str(err)))

    def _endpoint(self) -> str:
        return self.base_url

    def rpc(self, path: str, method: str, params: Optional[dict] = None, *,
            missing: str = "task") -> Any:
        """One JSON-RPC call against ``path`` -> ``result``; raises on JSON-RPC errors.

        ``missing`` names what a ``-32001`` refers to (``"task"`` or ``"session"``) so the model
        gets an actionable message instead of a bare code.
        """
        url = self._url(path)
        req_id = uuid.uuid4().hex[:16]
        payload = self._request(url, body={"jsonrpc": "2.0", "id": req_id, "method": method,
                                          "params": params or {}})
        if error := payload.get("error"):
            raise self._rpc_error(error, missing)
        return payload.get("result")

    def _rpc_error(self, error: Any, missing: str) -> DelegateError:
        if not isinstance(error, dict):
            return DelegateError(self._clean(f"A2A error from the gateway: {error}"))
        code = error.get("code")
        message = str(error.get("message") or "").strip()
        try:
            code_int = int(code)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            code_int = 0
        if code_int == ERR_TASK_OR_CONTEXT_NOT_FOUND:
            if missing == "session":
                return SessionGone(self._clean(
                    "That session expired or does not exist (A2A -32001: "
                    + (message or "context not found") + "). "
                    "Start a new one with hermes_session_open, or call hermes_delegate without "
                    "`session` to begin a fresh session."
                ))
            return TaskGone(self._clean(
                f"That task is unknown to the gateway ({(message or 'A2A error -32001')}). It may have "
                "expired or the gateway restarted; start a new task with hermes_delegate."
            ))
        return DelegateError(self._clean(f"A2A error {code_int or code}: {message or 'unknown error'}"))

    def _url(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        base = self.base_url.rstrip("/")
        return base + ("/" + path.lstrip("/") if path.strip("/") else "/")

    # ------------------------------------------------------------------ discovery

    def fetch_card(self) -> dict:
        """The Agent Card (v1.0 ``/.well-known/agent-card.json``, ``agent.json`` fallback)."""
        first_error: Optional[DelegateError] = None
        for suffix in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            try:
                card = self._request(self._url(suffix))
            except DelegateError as exc:
                first_error = first_error or exc
                continue
            if isinstance(card, dict) and (card.get("name") or card.get("url") or card.get("skills")):
                return card
        if isinstance(first_error, (AuthRejected, GatewayUnreachable)):
            raise first_error
        raise DelegateError(self._clean(
            f"No A2A Agent Card at {self._endpoint()}. Is the a2a platform enabled on the gateway?"
        ))

    def list_agents(self, *, refresh: bool = False) -> list[dict]:
        """Agents this credential may delegate to.

        The authenticated (extended) card is the contract's source of truth and lists served
        agents with ``slug``/``name``/``url``/``profile``/``local``. Gateways that predate it (and
        an unauthenticated card, which deliberately hides topology) may only answer
        ``GET /`` with ``served_agents``; a single-agent gateway may answer neither, in which case
        the card itself describes the default agent.

        Cached briefly: task polling must not re-discover on every ``GetTask``.
        """
        if not refresh and self._agents and (time.monotonic() - self._agents_at) < _AGENTS_TTL:
            return self._agents

        first_error: Optional[DelegateError] = None
        card: dict = {}
        try:
            card = self._request(self._url("/.well-known/agent-card.json"))
        except DelegateError as exc:
            first_error = exc
        if agents := _agent_entries(card):
            return self._remember(agents)
        try:
            root = self._request(self._url("/"))
        except DelegateError as exc:
            first_error = first_error or exc
            root = {}
        if agents := _agent_entries(root):
            return self._remember(agents)
        # A rejected token or an unreachable endpoint must not degrade into a one-agent guess:
        # every later tool call would fail the same way, with a much worse error.
        if isinstance(first_error, (AuthRejected, GatewayUnreachable)):
            raise first_error
        if first_error is not None:  # the card route is missing/misbehaving: try the legacy alias
            card = self.fetch_card()  # raises a clean "no Agent Card" error when that also fails
        if agents := _agent_entries(card):
            return self._remember(agents)
        if self.token:
            # We sent a token and still saw no agent list, which is also what a *rejected* token
            # looks like (the card stays public; only its topology is hidden). Settle it with one
            # authenticated call so a bad token fails here, with the credentials message, instead
            # of on the first delegation.
            self._verify_credentials()
        # Last resort: describe the default/root agent from the card we do have.
        return self._remember([{
            "slug": "default",
            "name": str(card.get("name") or "hermes"),
            "description": str(card.get("description") or ""),
            "capabilities": [str(s.get("id") or s.get("name") or "") for s in card.get("skills") or []
                             if isinstance(s, dict)],
            "url": str(card.get("url") or self._url("/")),
            "profile": "",
            "local": True,
        }])

    def _verify_credentials(self) -> None:
        """Probe one authenticated method; raise on 401/403, ignore an unsupported method."""
        try:
            self.rpc("/", "hermes.session.list", {}, missing="session")
        except AuthRejected:
            raise
        except DelegateError:
            pass  # gateway without the session methods: fall through to the card's default agent

    def _remember(self, agents: list[dict]) -> list[dict]:
        self._agents, self._agents_at = agents, time.monotonic()
        self._paths.clear()
        return agents

    def resolve_agent(self, agent: str) -> dict:
        """Agent slug (``default`` for the root route) -> its card entry."""
        wanted = (agent or "").strip()
        agents = self.list_agents()
        for entry in agents:
            if wanted and wanted.lower() in {str(entry.get("slug") or "").lower(),
                                             str(entry.get("name") or "").lower()}:
                return entry
        if not wanted:  # no slug given: the root/default agent, else whatever is served first
            for entry in agents:
                if str(entry.get("slug") or "").lower() == "default":
                    return entry
            if agents:
                return agents[0]
        known = ", ".join(sorted({str(a.get("slug") or "") for a in agents if a.get("slug")})) or "(none)"
        raise DelegateError(
            f"Unknown agent {wanted!r}. This credential can delegate to: {known}. "
            "Call hermes_agents to see their descriptions."
        )

    def agent_path(self, agent: str) -> str:
        """The JSON-RPC path for ``agent`` (its card ``url``, or ``/`` for the default agent)."""
        key = (agent or "").strip().lower()
        if key in self._paths:
            return self._paths[key]
        entry = self.resolve_agent(agent)
        path = str(entry.get("url") or "").strip() or "/"
        self._paths[key] = path
        return path

    # ------------------------------------------------------------------ tasks

    def send(self, agent: str, text: str, *, session: str = "", request_id: str = "",
             keep: bool = False, task_id: str = "") -> dict:
        """``SendMessage`` non-blocking. Returns the task (or bare Message) the gateway accepted."""
        path = self.agent_path(agent)
        mode = "continual" if (keep or session) else "ephemeral"
        meta: dict[str, Any] = {"mode": mode}
        if request_id:
            meta["requestId"] = request_id
        message = build_message(text, context_id=session, task_id=task_id, hermes_meta=meta)
        params = {
            "message": message,
            # Both spellings: older gateways read returnImmediately, the frozen contract uses blocking.
            "configuration": {"blocking": False, "returnImmediately": True},
        }
        result = self.rpc(path, "SendMessage", params, missing="session" if session else "task")
        return unwrap_result(result)

    def get_task(self, agent: str, task_id: str) -> dict:
        path = self.agent_path(agent)
        return unwrap_result(self.rpc(path, "GetTask", {"taskId": task_id}, missing="task"))

    def cancel(self, agent: str, task_id: str) -> dict:
        path = self.agent_path(agent)
        return unwrap_result(self.rpc(path, "CancelTask", {"taskId": task_id}, missing="task"))

    def wait_for_terminal(self, agent: str, task: dict, wait_seconds: int) -> dict:
        """Poll ``GetTask`` until the task is terminal or ``wait_seconds`` elapse (capped)."""
        deadline = time.monotonic() + max(0, min(int(wait_seconds or 0), MAX_WAIT_SECONDS))
        task_id = str(task.get("id") or "")
        if not task_id or task_state(task) in SETTLED_STATES:
            return task
        delay = _POLL_FIRST
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return task
            time.sleep(min(delay, remaining))
            task = self.get_task(agent, task_id)
            if task_state(task) in SETTLED_STATES:
                return task
            delay = min(delay * 1.6, _POLL_MAX)

    # ------------------------------------------------------------------ sessions

    def session_open(self, agent: str, *, mode: str = "continual", ttl_seconds: Optional[int] = None) -> dict:
        params: dict[str, Any] = {"mode": mode}
        if ttl_seconds:
            params["ttlSeconds"] = int(ttl_seconds)
        return self.rpc(self.agent_path(agent), "hermes.session.open", params, missing="session") or {}

    def session_close(self, agent: str, session: str) -> dict:
        return self.rpc(self.agent_path(agent), "hermes.session.close", {"contextId": session},
                        missing="session") or {}

    def session_list(self, agent: str = "") -> list[dict]:
        result = self.rpc(self.agent_path(agent), "hermes.session.list", {}, missing="session") or {}
        sessions = result.get("sessions") if isinstance(result, dict) else None
        return [s for s in sessions or [] if isinstance(s, dict)]
