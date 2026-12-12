# ADR-001 — A2A delegation sessions

Status: accepted · Scope: `plugins/platforms/a2a` · Supersedes: nothing

## Context

A2A is Hermes' only bidirectional, long-lived, *external* agent surface. Until now
it had no session concept of its own. Inbound continuity was keyed on whatever
`contextId` the caller happened to send:

- A client-chosen `contextId` was used verbatim as the transcript key, so two
  peers that picked the same string shared one `a2a_conversations/*.jsonl`, and
  `a.b` and `ab` collided after sanitising.
- Nothing distinguished "the same conversation, still open" from "a conversation
  that was closed"; a peer could keep a context alive forever.
- Transcripts were written and never pruned.
- There was no idempotency: a client that retried `message/send` after a timeout
  could start a second run of the same work.
- Nothing ever ended the Hermes session a forwarded task had opened.

At the same time the outbound side is being consumed by a second surface — an
MCP adapter for LLM UIs. Two surfaces calling one dispatch core need one
definition of a session, or they will diverge.

This ADR fixes the session model and the wire contract for it. The
implementation lives in `sessions.py` (registry) plus the adapter's send path.

## Decision

**(a) One dispatch core, two transports.** A2A is the engine; the MCP adapter is
a thin client over this contract. Session semantics are defined once, here, and
are transport-independent. An MCP tool call and an A2A `SendMessage` reach the
same registry and the same forwarding path.

**(b) The Hermes session is not tied to a transport session.** The MCP transport
session (`Mcp-Session-Id`) dies on every reconnect and is controlled by the
client's HTTP lifecycle. A delegation session outlives it. The handle below is
the only identity both transports share.

**(c) External callers never write memory directly.** A peer can only cause
work through a run. Ephemeral runs do not write long-term memory by default;
memory extraction is a property of the run, not of a caller's request body.

Three identities, deliberately distinct:

| id | lifetime | owner |
| --- | --- | --- |
| session handle (A2A `contextId`) | until closed/expired | server (`hs_` + `secrets.token_urlsafe(24)`) |
| task id | one run | server |
| request id | client's idempotency key, ≤128 chars | client |

## Session model and lifecycle

A session row lives in a SQLite registry (`a2a_sessions.db`, WAL) under the
active Hermes home, next to the existing A2A state. In-memory structures are
caches only: continuity must survive a gateway restart, so the durable row is
always the authority.

Ownership is the triple **(peer identity, agent route, handle)**. A handle
belonging to another peer or another served agent is reported as *not found*
(`-32001 context not found`), never as a forbidden error — the answer must not
disclose that someone else's session exists.

```
open ──► running ──► idle ──► closed
  │         │          │
  └─────────┴──────────┴──► expired ──► purged
```

- `open` — created, no run in flight.
- `running` — a task is being produced for it.
- `idle` — reached a terminal state in continual mode, awaiting the next send.
- `closed` — closed explicitly (`hermes.session.close`) or auto-closed
  (ephemeral, terminal state reached).
- `expired` — reaped by `idle_ttl` or `max_lifetime`.
- `purged` — row and transcripts deleted after retention.

Modes:

- **ephemeral** — a delegation of one piece of work. Closed automatically as
  soon as its task reaches a terminal state, *except* `input-required`, which
  keeps it open until answered or until it idles out. Ephemeral sessions are
  intended to be invisible to search and recall; no clean hook exists today
  (see *Out of scope*), so the registry row is authoritative and the marking is
  deferred.
- **continual** — resumes the same Hermes session on every send until closed or
  expired.

Legacy client-chosen ids (not starting with `hs_`) keep working, namespaced per
peer and treated as continual. `sessions.require_server_handles` refuses them
instead, for deployments that want server-issued handles only.

On close or expire the core, in order: cancels the in-flight run, asks the
gateway to end the Hermes session through its normal end path, and evicts the
in-memory caches and forward locks.

Idempotency entries outlive the session. The common retry is a client whose
ephemeral run already completed and auto-closed; dropping the entry at close
would turn that retry into a second run, which is exactly what the window
exists to prevent. Entries are therefore pruned by `idempotency_window`, not by
closure. Closing a handle that is already closed is idempotent (`{closed:
true}`) for the owner; an unknown or foreign handle stays `-32001`.

A reaper does a lazy expiry check on every access plus a periodic sweep owned
by the adapter's start/stop — no system cron, so an operator never has to
install a unit for correctness.

Limits (all under `platforms.a2a.sessions`, all env-overridable):

| key | default | meaning |
| --- | --- | --- |
| `idle_ttl` | 2h | no activity ⇒ expire |
| `max_lifetime` | 7d | hard ceiling from creation |
| `max_concurrent_per_peer` | 20 | live sessions per peer |
| `retention_ephemeral` | 7d | keep closed ephemeral rows/transcripts |
| `retention_continual` | 30d | keep closed continual rows/transcripts |
| `idempotency_window` | 24h | request-id replay window |

Audit-log retention is unchanged: closing a session does not rewrite history.

## Wire contract

Frozen — an MCP client is being built against it concurrently.

**Three ids.** Session handle = A2A `contextId`, server-generated
(`hs_` + `secrets.token_urlsafe(24)`). Task id = one run. Request id = client
idempotency key.

**`Message.metadata.hermes`** (optional object):
`{"mode": "ephemeral"|"continual", "requestId": "<str, ≤128 chars>"}`.

**`SendMessage` / `message/send` without `contextId`** — the server creates a
session. `mode` defaults to `ephemeral`. The returned `Task` carries the
`contextId` plus `metadata.hermes = {"mode", "expiresAt" (ISO-8601 UTC),
"ephemeral": bool}`.

**Ephemeral** — closed automatically as soon as its task reaches a terminal
state, except `input-required`, which keeps it open until answered or until it
idles out. Sending to a closed handle ⇒ JSON-RPC error `-32001`, message
`context not found`.

**Continual** — resumes the same Hermes session on every send until closed or
expired.

**Ownership** — sessions are keyed (peer identity, agent route, contextId). A
contextId owned by another peer or another agent route ⇒ `-32001 context not
found`, never a forbidden error. Existence is not leaked.

**Legacy ids** — client-chosen `contextId`s not starting with `hs_` are
accepted, namespaced per peer, as mode `continual`; with
`sessions.require_server_handles` true they get `-32001`.

**Idempotency** — the same `(peer, requestId)` within 24h returns the *existing*
task (same task id, current state) and never starts a second run. The claim is
taken atomically (`INSERT … ON CONFLICT DO NOTHING`) **before** the run is
dispatched, so two concurrent retries cannot both dispatch: the loser answers
the winner's task, and an existing claim inside the window is never overwritten.

**Expiry is enforced on access, not only by the sweep.** A send, `close` or
`list` that reaches a session past `expires_at`, or idle past `idle_ttl`, expires
it on the spot through the same path as `reap` (cancel the run, end the Hermes
session, evict caches) and answers `-32001`.

**Owner-scoped internals** — the wire carries the peer's own `contextId`, but
every internal key (the gateway conversation, the turn counter, the pending
reply queue) is derived from the storage key `sha256(peer, agent, handle)`. Two
peers that pick the same legacy id get two conversations and two transcripts.

**Non-blocking** — `configuration.blocking == false` (or `returnImmediately ==
true`) returns the `Task` immediately in `submitted`/`working`. A forwarded
delegation honours this too: the forward runs on a worker and the outcome lands
through the same completion path, so `tasks/get`, `tasks/cancel` and the
ephemeral auto-close behave as they do for a local run. `tasks/get` and
`tasks/cancel` respect ownership.

**New JSON-RPC methods**, on every served-agent route:

```
hermes.session.open  {mode?, ttlSeconds?} -> {contextId, mode, expiresAt}
hermes.session.close {contextId}          -> {closed: true}
hermes.session.list  {}                   -> {sessions: [{contextId, mode, state,
                                              agent, createdAt, lastActiveAt, expiresAt}]}
```

`state` ∈ `open | running | idle | closed | expired`. `list` returns the
caller's own sessions only. `close` cancels the in-flight run; an unknown or
foreign handle is `-32001`.

## Consequences

- Continuity, isolation and cleanup stop depending on client behaviour. A
  hostile peer cannot read, hijack or extend another peer's session, and a
  correct client gets exactly-once dispatch for a retried send.
- Two transports share one definition of "session", so the MCP adapter cannot
  drift from A2A.
- The registry is durable: a gateway restart resumes continual sessions instead
  of falling back to a title lookup.
- Cost: one SQLite file plus a sweep thread per A2A adapter. Both are bounded
  and local; there is no new daemon, unit or cron entry.
- A2A now has a *closed* state, which the v1.0 Task model has no field for. The
  session state lives in the session object (`hermes.session.*`), not on the
  Task, so no proto-incompatible field is introduced.
- Old transcripts become reachable only through the namespaced path; the reader
  keeps a legacy fallback so history written before this change still answers
  `a2a_history`.

## Out of scope / later phases

- **MCP adapter for LLM UIs** as a thin client over this contract — separate PR.
  It introduces no session semantics of its own.
- **Ending a *forwarded* profile's Hermes session.** Closing a local session
  goes through the gateway's normal end path in-process. A forwarded session
  lives in another profile's gateway, which exposes no end verb today; the
  registry marks it closed and the owner's idle policy retires the row. The
  follow-up is an owner-side `a2a.session.end` RPC, not a subprocess.
- **Ephemeral runs excluded from search and recall.** `session_search` already
  skips rows with `display_kind = 'hidden'`, but an A2A run's rows are written by
  the gateway's forwarding path, which has no per-run flag today. Plumbing one
  through touches the message-write path, so it belongs with the MCP adapter
  work rather than in this change.
- **Cross-profile memory search** for delegation sessions.
- **Remote Streamable-HTTP MCP with OAuth** — the transport, not the model.
- **Per-credential profile and operation scopes plus spend caps** — who a
  credential may reach, and what it may cost, is authorization layered on top of
  this contract.
- **True run abort.** Closing cancels the A2A task and drops its reply; it does
  not abort a tool mid-execution. Documented in `DESIGN.md` already.
