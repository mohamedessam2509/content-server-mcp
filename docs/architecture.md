# Architecture

## The shape of the problem

An MCP client gives an agent tools. A Content Server repository gives documents
with per-object permissions, version histories, renditions, and a change rate
that is high enough to matter but low enough that nobody watches it. Bridging
the two means answering four questions repeatedly, and each has a wrong answer
that looks fine until it does not:

| Question | Wrong answer | What this connector does |
| --- | --- | --- |
| What can this agent see? | "everything the service account sees" | enforce the identity's ACLs, fail closed |
| How fresh is the answer? | "recently indexed" | a cursor, a lag number, and a health status |
| What disappeared? | "nothing, search returns what exists" | tombstone from a completed walk |
| Is it broken? | "no results" | a health report that distinguishes empty from broken |

## Modules

```
content_server_mcp/
├── cli.py            serve | sync | health | doctor | search
├── config.py         Settings (env + optional TOML), validation, redaction
├── errors.py         error taxonomy, HTTP status → error
├── endpoints.py      every REST path, once
├── transport.py      urllib transport: retries, backoff, byte caps, metrics
├── auth.py           ticket | basic | bearer | otds_ticket
├── client.py         typed REST client + envelope normalisation
├── models.py         Node, NodeVersion, Rendition, PermissionEntry, ...
├── permissions.py    ACL evaluation (mirror mode)
├── store.py          SQLite mirror: nodes, ACLs, FTS5, change log, sync state
├── sync.py           delta, targeted deletion check, full walk, tombstones
├── health.py         five independent checks → ok / degraded / down
├── service.py        tool operations; the permission gate lives here
├── server.py         MCP tool and resource definitions
└── simulator/        the fake Content Server used by tests and demos
```

Dependencies point one way: `server → service → {client, sync, store, health} →
transport`. Nothing below `service` knows MCP exists, which is why the simulator
tests can exercise every behaviour without an MCP client in the loop.

## Why a mirror at all

Content Server is the source of truth. The mirror exists for three things that
upstream does badly *for an agent*:

- **cheap paging** - `cs_local_search` answers in milliseconds, so an agent can
  ask "what do we have about X" without a multi-second upstream search;
- **a change feed** - `cs_changes` lets a client poll "what changed since seq
  1024" instead of re-walking a tree;
- **deletion memory** - upstream search cannot report deletions, so the mirror
  keeps tombstones.

It holds metadata and ACLs only. No document bodies, ever.

## Request path

A `cs_get_node` call goes:

1. `server.cs_get_node` → `service.get_node`
2. `service._gate(node_id)` → in mirror mode, `store.get_acl` (falling back to one
   upstream `fields=permissions` read), then `PermissionMirror.require`
3. `client.get_node` → `transport.get` with auth headers
4. response → `single()` → `node_from()` → `Node` → `to_dict()`

A failure at any step becomes `{"ok": false, "error": {...}}` at step 1. The
service raises, the server converts. That split keeps the service usable from the
CLI and from tests without fake MCP plumbing.

## Concurrency

- One process serves one MCP client over stdio (the usual case) or several over
  streamable HTTP.
- SQLite runs in WAL mode with a 5s busy timeout, so a read during a sync does
  not block.
- One sync pass at a time per process, guarded by a non-blocking lock; a second
  caller gets `sync_busy` rather than a corrupted cursor.
- The transport is synchronous. An MCP tool call blocks the event loop for the
  duration of one upstream request, which is acceptable for a single-client
  stdio server and is the reason `cs_sync_now` takes a `max_seconds` bound.

## One deadline per operation

Retries, page walks and ACL refreshes each used to bound themselves, which made one
tool call as long as the product of them: four retries over a fifty-page walk had no
upper bound worth naming. A call now runs inside `service.operation()`, which sets one
`Deadline` (`CSM_OPERATION_DEADLINE_SECONDS`, default 60, `0` for none). The transport
checks it before every attempt and caps each socket timeout to what is left, the
version and ACL page loops check it per page, and a wait longer than the remaining
budget is refused instead of slept through. Running out is `upstream_timeout`, with
whatever the call had completed already reported.

A `Retry-After` is honoured in both forms RFC 9110 defines - seconds and an HTTP-date -
and the connector never retries sooner than it asks. When the delay it wants is longer
than `CSM_BACKOFF_MAX_SECONDS`, the answer is the error with that delay attached, not a
retry before the server said it would serve one.

## Failure philosophy

- **Upstream says no** → `upstream_forbidden` / `not_found`; the answer is
  Content Server's.
- **The connector says no** → `permission_denied`; the answer is our policy, and
  the message says so.
- **We cannot tell** → `protocol_error` / `capability_unsupported` with the URL
  and status attached. Never silently empty results.
- **A pass cannot finish** → it reports itself incomplete and deletes nothing.
