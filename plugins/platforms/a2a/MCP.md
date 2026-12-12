# `hermes-delegate` — MCP bridge to Hermes agents

A small **stdio MCP server** that lets an LLM client (Claude Desktop, Cursor, Codex, any MCP
client) hand work to the Hermes agents running on your machine. It is a *thin* client: it owns no
agent loop and holds no state. Every call is translated into [A2A](https://a2a-protocol.org) v1.0
JSON-RPC over HTTP against the Hermes gateway's A2A listener, which does the actual dispatching.

```
LLM client ──MCP/stdio──▶ hermes-delegate ──A2A JSON-RPC/HTTP──▶ hermes gateway (a2a platform)
                                                                    └─▶ profile agents, tools, memory
```

## Requirements

- A Hermes gateway with the `a2a` platform enabled (`plugins/platforms/a2a/`), listening on its
  usual port (`A2A_PORT`, default `9900`). Loopback binding is the default and is enough.
- The gateway must implement the session/A2A delegation contract: an authenticated Agent Card
  listing the served agents, non-blocking `SendMessage` (`configuration.blocking=false`), the
  `Message.metadata.hermes` envelope (`mode`, `requestId`), and the `hermes.session.*` methods.
  That is the sibling `feat/a2a-delegation-sessions` work.
- The `mcp` Python package (already a Hermes dependency) — this server lives in the Hermes repo, so
  run it with the Hermes interpreter.

## Run it

```bash
# from the Hermes checkout
python -m hermes_delegate --url http://127.0.0.1:9900
```

It speaks MCP on **stdio** (stdout is the protocol; logs go to stderr).

| Flag | Env var | Meaning |
|---|---|---|
| `--url` | `HERMES_DELEGATE_A2A_URL` | A2A endpoint (default `http://127.0.0.1:9900`). |
| `--token-env` | — | Name of the env var holding the bearer token (default `HERMES_DELEGATE_TOKEN`). The token is never a flag value. |
| — | `HERMES_DELEGATE_TOKEN` | Bearer token, matching the gateway's `A2A_BEARER_TOKEN` / `A2A_PEER_TOKENS` entry. Omit it only when the gateway runs in no-token loopback mode. |
| `--allow-insecure` | — | Permit `http://` to a **non-loopback** host. Refused by default, because the token would cross the network in the clear. |
| `--timeout` | — | Seconds per HTTP round-trip (default 60). |
| `--max-result-chars` | — | Truncate tool results past this many characters (default 50000). |
| `-v` / `--verbose` | — | Debug logging on stderr. |

Env vars are used here rather than `config.yaml` because this process is started by an *external*
MCP client that cannot read Hermes config. The token is a secret (`HERMES_DELEGATE_TOKEN`); the URL
is the only behavioural setting.

## Client configuration

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "hermes-delegate": {
      "command": "/path/to/hermes/venv/bin/python",
      "args": ["-m", "hermes_delegate", "--url", "http://127.0.0.1:9900"],
      "cwd": "/path/to/hermes",
      "env": { "HERMES_DELEGATE_TOKEN": "your-a2a-bearer-token" }
    }
  }
}
```

Cursor (`.cursor/mcp.json`) uses the same `mcpServers` shape. Codex (`~/.codex/config.toml`):

```toml
[mcp_servers.hermes-delegate]
command = "/path/to/hermes/venv/bin/python"
args = ["-m", "hermes_delegate", "--url", "http://127.0.0.1:9900"]
cwd = "/path/to/hermes"
[mcp_servers.hermes-delegate.env]
HERMES_DELEGATE_TOKEN = "your-a2a-bearer-token"
```

`cwd` must be the Hermes checkout so `python -m hermes_delegate` resolves (or install the package
and drop `cwd`).

## Tools

| Tool | Read-only | What it does |
|---|---|---|
| `hermes_agents()` | ✅ | Agents this credential can delegate to: `slug`, `name`, `description`, `capabilities`. |
| `hermes_delegate(agent, task, session?, request_id?, keep=false, wait_seconds=20)` | | Sends the task non-blocking, then polls until it settles or `wait_seconds` (max 50) elapses. Returns `{task_id, session, state, result?, needs_input?}`. |
| `hermes_task(task_id, agent, wait_seconds=0)` | ✅ | Current state/result of a task, or the question it is waiting on. |
| `hermes_reply(task_id, agent, session, text)` | | Answers an `input-required` task inside the same session. |
| `hermes_cancel(task_id, agent)` | | Cancels a running task. |
| `hermes_session_open(agent, ttl_seconds?)` | | Opens a continual session up front; returns the handle. |
| `hermes_session_close(agent, session)` | | Closes a session. |
| `hermes_session_list(agent?)` | ✅ | Lists open sessions (useful to recover a handle). |

### Sessions

The session handle **is** the A2A `contextId`. Hermes keeps the conversation server-side, so the
MCP connection is not the session: the model passes the handle back to continue, and closing the
client loses nothing.

- `hermes_delegate` without `session` → **ephemeral** session; it auto-closes when the task reaches
  a terminal state (except `input-required`, which waits for `hermes_reply`).
- `keep=true` or an existing `session` → **continual**.
- Reusing a closed/unknown/foreign handle returns A2A `-32001`; the tool turns that into "that
  session expired or does not exist — start a new one".

### Timeouts and retries

Every tool call is bounded (`wait_seconds` is capped at 50s) to stay inside typical MCP client
timeouts. Work that outlives the call keeps running in the gateway; poll with `hermes_task`.

Each `hermes_delegate` returns a `request_id` (generated when not supplied). Re-sending with the
same `request_id` within 24h returns the **same task** instead of running the work twice — that is
the safe retry path after a client-side timeout.

## Security notes

- The token is only ever sent as `Authorization: Bearer …`. It is never accepted as a CLI flag,
  never logged, and never echoed into tool output; a log filter scrubs it process-wide.
- Plain `http://` to a non-loopback host is refused unless `--allow-insecure` is passed.
- The unauthenticated Agent Card deliberately hides the served-agent list; this client reads the
  agent list from the authenticated card (falling back to the authenticated root route
  `served_agents`, and finally to the card's single default agent).

## Tests

```bash
python -m pytest tests/plugins/test_hermes_delegate_mcp.py -q
```

The suite runs against an in-process fake of the gateway's A2A listener (stdlib `http.server` on a
thread) and finishes with a real stdio smoke test that launches the server as a subprocess and
drives it with the `mcp` SDK's `ClientSession`.

## Wire-format notes

`protocol.py` on `main` predates the delegation contract: `SendMessage` blocks until the agent
answers, there is no `metadata.hermes` envelope, no `hermes.session.*` methods, and `-32001` only
means "task not found". This client is written against the frozen contract and stays compatible
with the older server in the harmless direction:

- it always sends `configuration.blocking=false` **and** `returnImmediately=true`; a blocking
  server simply answers in one round-trip, which the client treats as an already-settled task;
- `-32001` from a send is reported as a session problem, from `GetTask`/`CancelTask` as a task
  problem, because the code covers both on the two sides of the contract;
- the agent list is read from `agents` (extended card), then `servedAgents`/`served_agents`, so it
  works before and after the extended card lands.
