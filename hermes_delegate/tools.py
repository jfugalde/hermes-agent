"""MCP tool surface of the ``hermes-delegate`` server.

One method per tool, written for an LLM caller: every description says what the tool does, when to
reach for it, and what the model has to do next. Tools return compact JSON strings and raise
``DelegateError`` (FastMCP reports those as tool errors) instead of returning prose blobs, so a
calling model can branch on ``state``.

Session model, which is the only thing a caller must internalise:

* ``hermes_delegate`` without a ``session`` starts an **ephemeral** session; it auto-closes when
  the task reaches a terminal state. ``keep=true`` or passing a ``session`` makes it **continual**.
* The session handle is the A2A ``contextId``. It is returned on every call. Hermes keeps the
  conversation server-side, so the MCP connection is not the session: pass the handle back to
  continue, and the model can drop the connection without losing the work.
* Every ``hermes_delegate`` also returns a ``request_id``. Retrying with the same ``request_id``
  returns the same task instead of running the work twice.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Optional

from .client import (
    DEFAULT_MAX_RESULT_CHARS,
    DEFAULT_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    SETTLED_STATES,
    STATE_INPUT_REQUIRED,
    A2AClient,
    DelegateError,
    short_state,
    task_context_id,
    task_reply,
    task_state,
)

logger = logging.getLogger("hermes_delegate")


def _uuid() -> str:
    return uuid.uuid4().hex


def _wait_arg(wait_seconds: Optional[int], default: int) -> int:
    """Clamp a caller-supplied wait into ``[0, MAX_WAIT_SECONDS]`` (keeps calls under client timeouts)."""
    try:
        value = default if wait_seconds is None else int(wait_seconds)
    except (TypeError, ValueError):
        value = default
    return max(0, min(value, MAX_WAIT_SECONDS))


class DelegateTools:
    """The tools, bound to one :class:`A2AClient`."""

    def __init__(self, client: A2AClient) -> None:
        self.client = client

    # ------------------------------------------------------------------ rendering

    def _dump(self, payload: dict) -> str:
        """Compact JSON, with oversized ``result`` text truncated to the configured budget."""
        limit = int(self.client.max_result_chars or DEFAULT_MAX_RESULT_CHARS)
        result = payload.get("result")
        if isinstance(result, str) and len(result) > limit:
            payload = dict(payload)
            payload["result"] = result[:limit] + (
                f"\n… [truncated: {len(result) - limit} more characters — raise "
                "--max-result-chars to see them, or ask the agent for a shorter answer]"
            )
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > limit + 2000:  # safety net: some other field is enormous
            text = text[:limit] + f"\n… [truncated: {len(text) - limit} characters omitted]"
        return text

    @staticmethod
    def _task_payload(task: dict) -> dict:
        """``{task_id, session, state, result?, needs_input?}`` from an A2A Task."""
        state = task_state(task)
        payload: dict[str, Any] = {
            "task_id": str(task.get("id") or ""),
            "session": task_context_id(task),
            "state": short_state(state),
        }
        reply = task_reply(task)
        if state == STATE_INPUT_REQUIRED:
            payload["needs_input"] = reply
        elif reply:
            payload["result"] = reply
        return payload

    def _settled(self, task: dict, agent: str, wait_seconds: int) -> tuple[dict, dict]:
        """Poll until terminal (bounded) and return ``(task, payload)``."""
        if task_state(task) not in SETTLED_STATES and str(task.get("id") or "").strip():
            task = self.client.wait_for_terminal(agent, task, wait_seconds)
        return task, self._task_payload(task)

    def _with_hint(self, payload: dict) -> dict:
        """Add the one-line "what now" hint the model needs after a non-terminal answer."""
        state = payload.get("state", "")
        if state == "input-required":
            payload["next"] = ("The agent asked a question. Answer it with hermes_reply(task_id, agent, "
                               "session, text) — the task stays open while it waits.")
        elif state not in ("completed", "failed", "canceled", "rejected"):
            payload["next"] = ("Still running. Poll with hermes_task(task_id, agent) — the work continues "
                               "in the gateway even after this tool call returns.")
        return payload

    # ------------------------------------------------------------------ tools

    def hermes_agents(self) -> str:
        agents = self.client.list_agents(refresh=True)
        return self._dump({"agents": [
            {"slug": a.get("slug"), "name": a.get("name"), "description": a.get("description"),
             "capabilities": a.get("capabilities") or []}
            for a in agents
        ]})

    def hermes_delegate(self, agent: str, task: str, session: Optional[str] = None,
                        request_id: Optional[str] = None, keep: bool = False,
                        wait_seconds: int = DEFAULT_WAIT_SECONDS) -> str:
        text = (task or "").strip()
        if not text:
            raise DelegateError("`task` must be a non-empty instruction for the agent.")
        rid = (request_id or "").strip() or _uuid()
        handle = (session or "").strip()
        task_obj = self.client.send(agent, text, session=handle,
                                    request_id=rid, keep=bool(keep))
        task_obj, payload = self._settled(task_obj, agent, _wait_arg(wait_seconds, DEFAULT_WAIT_SECONDS))
        payload["agent"] = agent
        payload["request_id"] = rid
        if not payload.get("session"):
            payload["session"] = handle
        payload["mode"] = "continual" if (keep or handle) else "ephemeral"
        return self._dump(self._with_hint(payload))

    def hermes_task(self, task_id: str, agent: str, wait_seconds: int = 0) -> str:
        tid = (task_id or "").strip()
        if not tid:
            raise DelegateError("`task_id` is required (it comes from hermes_delegate).")
        task_obj = self.client.get_task(agent, tid)
        task_obj, payload = self._settled(task_obj, agent, _wait_arg(wait_seconds, 0))
        if not payload.get("task_id"):
            payload["task_id"] = tid
        payload["agent"] = agent
        return self._dump(self._with_hint(payload))

    def hermes_reply(self, task_id: str, agent: str, session: str, text: str) -> str:
        tid, handle = (task_id or "").strip(), (session or "").strip()
        answer = (text or "").strip()
        if not tid or not handle:
            raise DelegateError("Both `task_id` and `session` are required (they come from the "
                                "input-required answer you are replying to).")
        if not answer:
            raise DelegateError("`text` must be a non-empty answer to the agent's question.")
        # A reply continues the same session: mode is continual by construction.
        task_obj = self.client.send(agent, answer, session=handle, request_id=_uuid(),
                                     keep=True, task_id=tid)
        # The agent usually finishes the thought quickly after an answer: absorb that wait here,
        # and fall back to the polling hint if it carries on working.
        task_obj, payload = self._settled(task_obj, agent, DEFAULT_WAIT_SECONDS)
        payload["agent"] = agent
        if not payload.get("task_id"):
            payload["task_id"] = tid
        payload["session"] = payload.get("session") or handle
        return self._dump(self._with_hint(payload))

    def hermes_cancel(self, task_id: str, agent: str) -> str:
        tid = (task_id or "").strip()
        if not tid:
            raise DelegateError("`task_id` is required (it comes from hermes_delegate).")
        task_obj = self.client.cancel(agent, tid)
        payload = self._task_payload(task_obj)
        if not payload.get("task_id"):
            payload["task_id"] = tid
        payload["agent"] = agent
        payload["canceled"] = payload.get("state") == "canceled"
        return self._dump(payload)

    def hermes_session_open(self, agent: str, ttl_seconds: Optional[int] = None) -> str:
        result = self.client.session_open(agent, ttl_seconds=ttl_seconds)
        payload = {
            "session": str(result.get("contextId") or result.get("session") or ""),
            "mode": str(result.get("mode") or "continual"),
            "expires_at": result.get("expiresAt") or result.get("expires_at"),
            "agent": agent,
        }
        return self._dump(payload)

    def hermes_session_close(self, agent: str, session: str) -> str:
        handle = (session or "").strip()
        if not handle:
            raise DelegateError("`session` is required (the handle from hermes_delegate or "
                                "hermes_session_open).")
        result = self.client.session_close(agent, handle)
        return self._dump({"session": handle, "closed": bool(result.get("closed", True)), "agent": agent})

    def hermes_session_list(self, agent: Optional[str] = None) -> str:
        sessions = self.client.session_list(agent or "")
        return self._dump({"sessions": sessions})


#: Registration table: name -> (method, description, read-only?).
#: ``read_only`` becomes MCP ``ToolAnnotations.readOnlyHint`` so clients can auto-approve lookups.
TOOL_SPECS: tuple[tuple[str, str, str, bool], ...] = (
    ("hermes_agents", "hermes_agents",
     "List the Hermes agents you can delegate to, with their slug, name, description and "
     "capabilities. Call this first: `agent` arguments everywhere else take one of these slugs "
     "(use 'default' for the gateway's own agent). Read-only.", True),
    ("hermes_delegate", "hermes_delegate",
     "Delegate a task to a Hermes agent and return its answer. Sends the task, then waits up to "
     "`wait_seconds` (default 20, max 50) for it to finish. Returns task_id, session, state and, "
     "when finished, result. If the state is 'working' the work is still running inside Hermes: "
     "poll with hermes_task instead of re-sending. If it is 'input-required' the agent asked a "
     "question: answer with hermes_reply. Pass `session` (or keep=true) to make the exchange "
     "continual so later tasks share context; otherwise the session is ephemeral and closes when "
     "the task completes. Keep the returned request_id — retrying with it is safe and never runs "
     "the task twice.", False),
    ("hermes_task", "hermes_task",
     "Check on a task that hermes_delegate started but did not finish, and return its state, "
     "result, or the question it is waiting on (needs_input). Pass wait_seconds to block up to "
     "that long for it to finish (max 50). Read-only.", True),
    ("hermes_reply", "hermes_reply",
     "Answer a task whose state was 'input-required'. Pass the task_id and session from that "
     "answer plus your reply text; Hermes continues the same conversation with the full prior "
     "context and returns the next state (often the finished result).", False),
    ("hermes_cancel", "hermes_cancel",
     "Cancel a running task. Returns the resulting state ('canceled' when it worked). Use it when "
     "the answer is no longer needed; it cannot undo work the agent already did.", False),
    ("hermes_session_open", "hermes_session_open",
     "Open a continual session with an agent up front, before sending anything. Returns the "
     "session handle (a contextId) to pass to hermes_delegate so several later tasks share one "
     "conversation. Optional ttl_seconds bounds how long the gateway keeps it.", False),
    ("hermes_session_close", "hermes_session_close",
     "Close a session and free it on the gateway. Tasks already accepted still finish; the handle "
     "stops being usable afterwards.", False),
    ("hermes_session_list", "hermes_session_list",
     "List this credential's open sessions on the gateway (contextId, mode, state, agent, "
     "timestamps, expiry). Useful to recover a handle after a restart. Read-only.", True),
)
