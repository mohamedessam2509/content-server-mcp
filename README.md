# content-server-mcp

A read-only [MCP](https://modelcontextprotocol.io) connector for **OpenText Content Server**.

It exposes search, metadata, version history, renditions, permissions and a
change feed to an agent client (Claude Code, Claude Desktop, Codex, anything
speaking MCP), enforces the repository's ACLs instead of ignoring them, keeps a
metadata mirror so the agent can answer "what do we have" without hammering
Content Server, and reports its own health so an agent can tell *"the repository
has nothing on this"* from *"I am broken"*.

```
      MCP client (agent)
             │  tools/call
   ┌─────────▼──────────────────────────────────────────┐
   │  server.py      MCP tools + resources              │
   │  service.py     permission gate on every node      │
   │  client.py      Content Server REST (v1 + v2)      │
   │  sync.py        delta + walk + tombstones          │
   │  store.py       SQLite mirror (metadata + ACLs)    │
   │  health.py      upstream / auth / lag / errors     │
   └─────────┬──────────────────────────┬───────────────┘
             │ HTTPS                    │ SQLite
   ┌─────────▼─────────┐      ┌─────────▼──────────┐
   │ OpenText Content  │      │ mirror.db          │
   │ Server REST API   │      │ nodes, ACLs, FTS,  │
   │ /api/v1, /api/v2  │      │ change log         │
   └───────────────────┘      └────────────────────┘
```

Status: **alpha**. It targets Content Server **26.4** and has never been run
against a live Content Server by its author - see [Honest limits](#honest-limits). Everything it claims is exercised
against a built-in simulator, which implements the same REST subset with real
ACL evaluation, pagination and injected faults.

---

## Why this exists

The "company brain over the weekend" wave of 2025-26 produced a lot of RAG demos
and very few connectors. The demo part is easy: index every document, embed it,
answer questions. The part that gets a records repository into trouble is the
rest of it:

- **permissions** - not every user should see every document, and an embedding
  index is a second copy of the data that nobody's ACL protects;
- **freshness** - documents change, versions accumulate, and a stale index
  confidently quotes the superseded policy;
- **deletions** - a deleted document that stays in the index is a compliance
  problem, not a cache miss;
- **health** - an empty answer must not be indistinguishable from a broken
  connector.

This project is an attempt at those four things done properly, for one specific
ECM platform, with the read-only scope that makes it safe to put in front of an
agent today.

## What it does

| Tool | What it answers |
| --- | --- |
| `cs_search` | live search: full text (`query`) and/or Content Server syntax (`where`), scoped to a folder |
| `cs_local_search` | the same question against the local mirror, with `mirror_lag_seconds` attached |
| `cs_get_node` | metadata for one node |
| `cs_list_children` | paged children of a container |
| `cs_list_versions` | version history, oldest first, plus the latest version number |
| `cs_list_renditions` | the rendition types the server reports for a version, whatever they are |
| `cs_fetch_rendition` | download one rendition to the cache: path, mime type, size, sha256 (type from the list above) |
| `cs_permissions` | the ACL entries the connector holds and (in mirror mode) the identity's effective rights |
| `cs_audit` | audit trail for a node (when auditing is enabled) |
| `cs_changes` | the mirror's change log: `added` / `updated` / `deleted` since a sequence number |
| `cs_sync_status` | node counts, cursor age, lag, last pass, last error |
| `cs_sync_now` | run one bounded sync pass |
| `cs_health` | upstream, auth, lag, mirror, error rate, and an overall `ok`/`degraded`/`down` |
| `cs_whoami` | which identity and permission mode the connector is acting with |

Plus three resources: `cs://health`, `cs://sync/state`, `cs://identity`.

Every tool returns `{"ok": true, ...}` or `{"ok": false, "error": {"code",
"message", "hint", "retryable"}}`. An agent can branch on `code`
(`not_found`, `permission_denied`, `upstream_forbidden`, `rate_limited`,
`upstream_unavailable`, `capability_unsupported`, `rendition_missing`, ...)
instead of parsing prose.

## Try it in two minutes

No Content Server needed - a simulator is built in.

```bash
git clone https://github.com/mohamedessam2509/content-server-mcp
cd content-server-mcp
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"

# terminal 1: a fake Content Server with ACLs, versions, renditions and audit
python -m content_server_mcp.simulator --port 8080

# terminal 2
export CSM_BASE_URL=http://127.0.0.1:8080/otcs/cs.exe
export CSM_USERNAME=admin CSM_PASSWORD=sim-password
export CSM_DB_PATH=/tmp/mirror.db CSM_SYNC_ROOTS=2000

content-server-mcp sync --mode full      # walk the tree into the mirror
content-server-mcp health                # exit code 0 = ok, 1 = degraded, 2 = down
content-server-mcp search retention      # live search
content-server-mcp search retention --local   # mirror search
```

Real output from that run:

```json
{
  "status": "ok",
  "exit_code": 0,
  "connector_version": "0.1.0",
  "checks": [
    {"name": "upstream", "status": "ok", "detail": "read node 2000 (Enterprise)"},
    {"name": "auth", "status": "ok", "detail": "ticket authentication accepted"},
    {"name": "sync_lag", "status": "ok", "detail": "mirror is 0s stale"},
    {"name": "mirror", "status": "ok", "detail": "mirror holds 14 live nodes (0 tombstones)"},
    {"name": "upstream_errors", "status": "ok", "detail": "0 failures in 9 upstream requests"}
  ]
}
```

## Wiring it into an MCP client

`.mcp.json` (Claude Code) or the equivalent block in Claude Desktop's config:

```json
{
  "mcpServers": {
    "content-server": {
      "command": "content-server-mcp",
      "args": ["serve", "--transport", "stdio"],
      "env": {
        "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
        "CSM_AUTH_MODE": "ticket",
        "CSM_USERNAME": "svc_mcp",
        "CSM_PASSWORD": "${CONTENT_SERVER_PASSWORD}",
        "CSM_DB_PATH": "/var/lib/content-server-mcp/mirror.db",
        "CSM_SYNC_ROOTS": "2000",
        "CSM_PERMISSION_MODE": "passthrough"
      }
    }
  }
}
```

Docker, over streamable HTTP (see `docker-compose.yml` for a simulator-backed
demo):

```bash
docker build -t content-server-mcp .
docker run --rm -i -e CSM_BASE_URL=... -e CSM_USERNAME=... -e CSM_PASSWORD=... \
  content-server-mcp serve --transport stdio
```

Python 3.10+. One runtime dependency: the official `mcp` SDK.

## Configuration

Everything is environment variables with a `CSM_` prefix; `.env.example`
documents all of them. The ones that change behaviour:

| Variable | Default | Meaning |
| --- | --- | --- |
| `CSM_BASE_URL` | - | Content Server URL **before** `/api`, e.g. `https://host/otcs/cs.exe` |
| `CSM_AUTH_MODE` | `ticket` | `ticket`, `basic`, `bearer` (OTDS OAuth2 or static), `otds_ticket` |
| `CSM_PER_CALLER_IDENTITY` | `false` | opt in to using each request's own Content Server ticket instead of one process identity - [docs/per-caller-identity.md](docs/per-caller-identity.md) |
| `CSM_TICKET_HEADER` | `OTCSTicket` | header a caller's ticket arrives in, in per-caller mode |
| `CSM_PERMISSION_MODE` | `passthrough` | `passthrough` or `mirror` - see below |
| `CSM_EXPOSE_RAW_ACL` | `false` | operator-only: let `cs_permissions` return a node's whole ACL instead of the caller's own entries (refused in mirror mode) |
| `CSM_IDENTITY_USER` / `CSM_IDENTITY_GROUPS` | - | whose ACLs to enforce in mirror mode |
| `CSM_SYNC_ROOTS` | `2000` | container node ids to mirror |
| `CSM_DB_PATH` | `content-server-mcp.db` | mirror file; bound to one server, root scope, mode and principal at open - [docs/sync.md](docs/sync.md) |
| `CSM_SYNC_STRATEGY` | `search` | `search` (delta + targeted deletion check) or `full` (always walk) |
| `CSM_SYNC_INTERVAL_SECONDS` | `900` | how often the daemon syncs, if you run one |
| `CSM_SYNC_LAG_WARN_SECONDS` / `..._FAIL_SECONDS` | `1800` / `21600` | when health turns `degraded` / `down` |
| `CSM_SYNC_DELTA_WHERE` | `{OTModifyDate:(QLRANGE "{from_date} ~ {to_date}")}` | the delta window clause; override it once a live instance says what it accepts |
| `CSM_SYNC_DELTA_OVERLAP_SECONDS` | `300` | overlap before the cursor so a pass never starts where the last one ended |
| `CSM_SYNC_WRITER_LOCK_SECONDS` | `30` | how long a second sync writer waits for the database lock before `sync_busy` |
| `CSM_ACL_REFRESH_COOLDOWN_SECONDS` / `CSM_ACL_REFRESH_BUDGET_PER_MINUTE` | `5` / `60` | after a failed ACL refresh, how long the gate keeps denying without asking again; and how many ACL refreshes per minute it will spend |
| `CSM_ROOT_FAILURE_THRESHOLD` | `3` | consecutive failures before a sync root is reported as stalled (`sync --reconcile`) |
| `CSM_RENDITION_MAX_BYTES` | 32 MiB | hard cap on a rendition download |
| `CSM_RENDITION_MIME_ALLOWLIST` | pdf, png, jpeg, text | rendition types the connector will hand to an agent |

`content-server-mcp doctor` prints the effective config with every secret
replaced by `<set>`, then checks connectivity and identity.

## Permissions: two honest modes

An MCP client holds **one** credential, but Content Server holds per-object ACLs
for **many** identities. There are two defensible answers and this connector
supports both rather than pretending there is one.

**`passthrough` (default).** The connector acts as the identity whose
credentials it holds. Content Server enforces every ACL on every call. The
connector cannot leak what that identity cannot read, because it never sees it.

**`mirror`.** One service credential, and the ACLs of a *named* identity
(`CSM_IDENTITY_USER`) enforced locally, so a single connector can serve an agent
that must see exactly what "alice" sees. This is the mode that makes a shared
connector usable and the mode that can be wrong, so it is fail-closed:

- no resolved identity, no mirror - it refuses to start;
- a missing ACL entry is a **deny**, never an allow;
- `see` is required to know a node exists; `see_contents` to list or download a
  rendition (See reveals the item's name, See Contents opens or downloads it);
- an ACL older than the freshness bound, or one whose age is unknown, is treated
  as stale and **denied**;
- the freshness bound is a **metadata** bound. `see` may be decided from a mirrored
  ACL inside `CSM_ACL_MAX_AGE_SECONDS`; anything that hands back bytes - listing or
  downloading a rendition - is decided on a live ACL read every time, because a
  revoked grant must not be able to hand out a document for the rest of a window;
- a stale ACL is re-read from Content Server before it is used, and if that read
  fails the call fails closed rather than reusing the old grant - a revoked grant
  does not survive a failed refresh;
- an ACL entry is matched by its `right_id` when it carries one, so a name beside a
  foreign id is not read as a grant for this identity;
- group membership read at startup is a snapshot: once it is past the freshness
  bound the identity is re-read, and the gate denies if that cannot be done;
- a tombstoned node's old ACL authorizes nothing;
- `cs_permissions` is gated like every other node read - an ACL names every
  member and right on the node, so it is as sensitive as the node itself;
- `cs_changes` drops change records the identity may not see, and counts them in
  `filtered_out`;
- in search results, nodes the identity cannot see are dropped silently and
  counted in `filtered_out` - but a node whose ACL **could not be established** is
  not dropped: the result fails with `permission_unknown` instead, because a short
  list presented as a complete one hides rows the caller may read;
- `cs_local_search` applies that gate before it cuts the page, so rows the identity
  may not see cannot fill the page and hide rows it may; `scanned` says how much of
  the mirror the answer looked at.

Its real limit: local enforcement is only as fresh as the last sync, and a
service credential can read everything, so a bug in this layer is a disclosure.
Details, including how group ACLs are resolved (and why they are *not* borrowed
from the service account), are in [docs/permissions.md](docs/permissions.md).

### Search is filtered by Content Server, by the identity you authenticate as

Content Server applies permissions to search itself: it checks permissions
before it returns rows, and an administrator tunes how many extra rows it checks
per result (`Search Administration Guide`, "Defining Search Results Counts").
There is no client-side ACL step to reproduce - by the time a result arrives, the
server has already decided what the searching identity may see.

That makes the identity the connector authenticates as the thing that decides
what search can return:

| You want | Authenticate as | What protects the caller |
| --- | --- | --- |
| results that reflect the caller's own rights | that caller (`passthrough`) | Content Server |
| one connector serving several identities (`mirror`) | a service identity that can read the mirrored subtree | **the connector's gate**, not the server |

In mirror mode Content Server does not filter search results to the mirrored
identity - it has no idea who that is - so `cs_search` returns everything the
service identity can see and then drops what the mirrored identity may not see,
reporting the count as `filtered_out`. A privileged service account is not a
substitute for the caller: if visibility must be enforced by the server, search
as the caller.

## Sync, freshness and deletions

The hard part of mirroring is not reading nodes, it is knowing what stopped
existing: search returns what exists, so a delta query can never report a
deletion, and per-node audit is expensive and usually switched off.

Three mechanisms, in increasing cost ([docs/sync.md](docs/sync.md)):

1. **Delta** every pass: one *closed* window that starts a little before the
   stored cursor and ends at the moment the pass began, run once per configured
   root and scoped to that root with `OTLocation` so the window cannot drag in
   nodes from outside the mirrored subtree. Every id it returns is applied once
   even where the window overlaps the previous pass. The cursor is the *start
   time of the pass*, never the newest timestamp seen, so a node modified during
   the pass is re-read next time. Re-reading a few nodes is cheap; missing one is
   not. The clause itself is the one unverified piece in the whole connector -
   see "Not confirmed" above - and a pass that cannot read its answer leaves the
   cursor exactly where it was. An empty page that claims more pages is treated
   the same way: a truncated answer is not "nothing changed".
2. **Targeted deletion check**: Content Server bumps a container's modify date
   when a child is added or removed, so every container touched by the delta is
   re-listed once and children that are missing are checked one by one. Bounded by
   changed containers, not by tree size.
3. **Full walk** on demand or on a schedule, as the backstop for deployments
   where (2) does not hold.

Two rules matter more than any of them:

* **A tombstone is only ever written by a pass that completed.** A pass that hits
  its page budget, its deadline or an upstream error skips deletions and records
  itself incomplete. A half-finished walk that deleted "missing" nodes would
  quietly empty an agent's view of the repository, which is worse than a stale
  entry (`tests/test_sync.py::test_deletions_are_skipped_when_the_walk_does_not_complete`).
* **Absence from a listing is not a deletion.** A node can be missing from a child
  listing because it was deleted, because it is hidden and the listing did not ask
  for hidden objects, because it moved outside the synced roots, or because this
  identity may no longer see it. So listings ask for hidden objects
  (`show_hidden=true`), and a missing child is confirmed by reading the node
  itself: an *authoritative* 404 tombstones it, a node that still reads is
  re-applied as moved (or removed as out of scope when it has left every
  configured root), and a read that fails any other way is counted as unverified
  and left in the mirror. An authoritative 404 is one that carries Content
  Server's own JSON error body; a bare or HTML 404 is what a proxy in front of it
  returns for a path it does not route, so it is counted as unverified instead of
  deleting a document that is still there.
  `cs_sync_now` reports `deleted`, `moved`, `out_of_scope` and `unverified`
  separately.

Agents can follow changes cheaply with `cs_changes`. Poll with the `last_seq` from
the previous answer: it is the last sequence that page actually scanned, not the
newest sequence in the log, and `has_more` says whether more remain. The newest
sequence is reported separately as `global_last_seq`.

## Health

`cs_health` (or `content-server-mcp health`, exit code 0/1/2) answers "can this
connector be trusted right now", with each check judged independently.

There are two reports, for two audiences. The MCP tool and the `cs://health`
resource return the **caller-facing** verdict: the status, one line per check, and
what a caller needs to decide whether to trust a negative answer. The
**operator** report - probe node identity, mirror counts and cursor, pass records,
transport metrics, configured identity - is what `content-server-mcp health` prints
on the operator's own host, and is not reachable from a tool: in a shared deployment
those facts describe the installation, not the caller's access.

| Check | `down` when |
| --- | --- |
| `upstream` | Content Server does not answer a node read |
| `auth` | the credential is rejected, or the identity cannot be resolved |
| `sync_lag` | the mirror is older than `CSM_SYNC_LAG_FAIL_SECONDS` |
| `mirror` | the mirror is empty, or the last pass did not complete |
| `upstream_errors` | more than half of recent upstream requests failed |

`degraded` means "answers may be stale"; `down` means "do not trust a negative
answer from this connector". The MCP server's `instructions` tell the agent to
check health before telling anyone the repository has nothing on a topic.

## The REST surface it uses

See [docs/spec-verification.md](docs/spec-verification.md) for the per-surface
verification record, schema references, unresolved conflicts, and wire shapes
that still need a live 26.4 check.

**Primary target: OpenText Content Server 26.4.** The endpoint map and schema
findings are checked against the published 26.4 REST API specification
("Content Server Rest API" 2.1.0, OAS 3.0.3). The verification log separates
what that document declares from wire shapes that still require a live check.

Every path lives in `content_server_mcp/endpoints.py`, once. **The context path is
site specific, so nothing here hard-codes it.** `CSM_BASE_URL` carries everything
before `/api`: `https://<host>/OTCS/cs.exe` for the default IIS alias, `https://<host>/otcs/cs`
for the Linux/Tomcat example in the installation guide (append `/api`), or
`livelink`, the Linux installer's default CGI alias. REST is served through the
site's configured HTTP(S) listener, normally 80/443 or whatever port that listener
uses - **2099 is the Content Server service port, not the HTTP API port** - and no
separate REST module, enable switch or dedicated API port is documented.
Authentication is `POST /api/v1/auth` for an `OTCSTicket`; OTDS is the documented
alternative (`CSM_AUTH_MODE=otds_ticket`), not a requirement.

| Purpose | Call in 26.4 | What comes back |
| --- | --- | --- |
| ticket login | `POST /api/v1/auth` form `username`, `password` | `{"ticket": ...}`, then header `OTCSTicket` |
| identity | `GET /api/v1/auth`, no projection (there is no `/v2/me` in 26.4) | `auth_UserInfo.data` references `auth_Data`; identity fields are direct members, not under `properties`; verify the wire response live |
| groups | `GET /api/v2/members/memberof?page=&limit=` | `results[].data.properties` with `id` and `name`; no paging block published, so it is read until a short page |
| node | `GET /api/v2/nodes/{id}?fields=properties&fields=versions.element(0)` | `results.data.properties` + latest `versions` |
| children | `GET /api/v2/nodes/{id}/nodes?page=&limit=&show_hidden=true&fields=...` | schema: one `results` object with `data`; live response still to verify |
| versions | `GET /api/v2/nodes/{id}/versions?order=asc&page=&limit=` | `results[].data.versions` + `collection[0].paging[0]` (`limit`, `page`, `page_total`) |
| renditions | `GET /api/v2/nodes/{id}/versions/{n}/renditions` | schema declares root `data[]`; operation prose instead describes `results.data`; live envelope is unverified |
| rendition bytes | `GET .../renditions/content?rendition_type=<kind>` (`rendition_type` is required) | the file |
| search | `POST /api/v2/search` form `where`, `page`, `limit`, `sort`, `select` (a list of regions) | `results[].data.properties` + `collection.paging.total_count` |
| permissions | `GET /api/v2/nodes/{id}/permissions?page=&limit=` | `results[].data.permissions[]` of `{permissions, right_id, type}` |
| audit | `GET /api/v2/nodes/{id}/audit?page=&limit=&where_audit_date_start=&where_audit_date_end=` (`format: date`) | `results.data.audit[]`; `id` is the node id |
| OTDS ticket | `POST /otdsws/v1/authentication/credentials` | `{"ticket": ...}` |
| OTDS token | `POST /otdsws/oauth2/token` (client credentials) | `{"access_token": ...}` |

### Confirmed against the 26.4 specification

These findings describe the published OpenAPI document, not a verified live
response. See the verification log for schema references and unresolved wire
behavior:

* **Search takes one LQL clause and a list of regions.** `POST /v2/search` has no
  `query` parameter and no `regions` parameter - `regions` is in the *response*.
  `select` is an array of region names, sent as a repeated form field. Free text
  and folder scope both go inside `where`. `GET /v2/search` is the one operation
  the document marks `deprecated: true`, so the POST form is used.
* **A permission entry is `{permissions: "see,see_contents", right_id: 12,
  type: "owner"}`**, wrapped in `results[].data.permissions[]`. The rights are a
  comma separated string, the member is an integer id with no name beside it, and
  `type` enumerates exactly `owner`, `group`, `public` and `custom`. Mirror mode
  therefore matches on the member id, and the four type values are kept as sent.
* **Identity uses `GET /api/v1/auth`.** The 200 schema references `auth_UserInfo`
  and `auth_Data`, which define identity fields directly under `data`, not under
  `properties`. The actual wire response still needs a live check. The connector
  sends no projection.
* **Versions page with `limit`, `page` and `page_total`** under
  `collection[0].paging[0]` - there is no `total_count` in that block, and a
  client that expected one would report zero versions.
* **`id` in an audit row is the node the record belongs to**, not an event id
  ("The node ID (which these audit records belong to)"). The response publishes no
  unique event id, so the connector does not invent one, and `event_type` stays
  the integer the server sent.
* **`where_audit_date_start` / `where_audit_date_end` are `format: date`**, so the
  connector sends `YYYY-MM-DD`.
* **Size and mime type are version facts, not node properties.** A node read asks
  for the latest version (`fields=versions.element(0)`) to get them.
* **Downloading a rendition requires `rendition_type`** as a query parameter;
  listing renditions does not. `rendition_type` is a free string, separate from
  the file extension and MIME type, and no factory-default list is published, so
  the connector never assumes one exists: it uses a type the rendition list
  reported.

### Not confirmed, and how the connector behaves until it is

* **The children envelope.** `getSubnodes2` references `nodes_BrowseResult2`,
  whose schema declares one `results.data` object, while the pyxecm example
  iterates `results` as a list. The live response still needs confirmation, including zero, one and multiple child
  cases. The client accepts alternate envelopes defensively.
* **The rendition list envelope.** The response schema declares root `data[]`,
  while the operation prose describes `results.data` as a list when unfiltered
  and one object when filtered. The actual live envelope is unknown. The client
  accepts the three candidate shapes and logs the shape it receives.
* **Any modified-date search region.** The 26.4 document publishes none. The
  delta pass sends a *closed* window (`{OTModifyDate:(QLRANGE "YYYYMMDD ~
  YYYYMMDD")}`, following OpenText's LQL material), it is overridable with
  `CSM_SYNC_DELTA_WHERE`, and it is on the live checklist. Until it is confirmed,
  the safe behaviour is the one implemented: a clause the server does not
  understand produces either no results or an error, and neither moves the
  cursor.
* **The audit `event_type` enum is not published for 26.4.** The specification
  types it as an integer and gives no mapping. OpenText's *System Administration
  Guide* (CE 26.1, §18.1, Table 18-1) does map event names to audit IDs - 1
  create, 2 delete, 4 copy, 5 rename, 9 permissions changed, 11 version added, 12
  version deleted, 16 rendition created, 17 rendition deleted - and says the table
  applies to later releases unless superseded, but a release-specific 26.4
  mapping, and any statement that every administration audit ID equals a REST
  `event_type`, could not be verified, and optional modules add events of their
  own. So the integer stays the stored and compared value, and `cs_audit` with
  `include_labels: true` adds an advisory `event_type_label` for the codes in that
  table. An unlisted code keeps its integer and gets no label rather than a
  guess.
* **A factory-default list of `rendition_type` values.** None is published, and
  the installation guide gives PDF as an example rather than as a rendition every
  document has. Nothing here defaults to `"pdf"`: `cs_fetch_rendition` uses the
  type `cs_list_renditions` reported, or the first type in that list when the
  caller names none. Downloading an existing rendition is also distinct from
  generating one - generation needs a configured rendition engine (Intelligent
  Viewing, or Blazon on premises, which needs its own key), which is outside a
  read-only connector.
* **A distinct status for an absent rendition.** The content GET documents a
  generic 500 ("Unable to get node rendition") and no 404, so a 500 on that path
  is reported as `rendition_missing` and a 502/503/504 stays an outage.
* **Whether a member's dynamic roles mean anything for access to a node.** The
  connector does not evaluate dynamic permissions; the route exists in
  `endpoints.py` and is unused on purpose.
* **Whether a member's groups come back complete.** `memberof` accepts `page` and
  `limit` but publishes no paging block, so completeness is inferred from a short
  page and reported (`groups_complete`). Mirror mode says so in a denial reason
  rather than presenting an under-grant as an answer.

The client accepts alternate envelopes as well as the shapes it expects, and
treats anything it cannot read as a `protocol_error` with the URL attached - never as "no results". That distinction is what keeps an unreadable
answer from moving the sync cursor.

## Honest limits

Written down because a connector that hides these is worse than one that has
them.

1. **No live 26.4 instance was used.** The endpoint map, payload shapes and
   field names were read out of OpenText's own 26.4 specification and
   Implementation Notes, and the simulator now answers in exactly those shapes -
   but no request in this repository has been sent to a real Content Server.
   [docs/live-instance-checklist.md](docs/live-instance-checklist.md) lists, in
   order, the calls to confirm first and what a mismatch means. Each one is a
   single `curl` and, at most, a one-line change.
2. **The delta window is best-effort, not a guarantee.** The date clause is the
   one thing not in the 26.4 document: the specification shows `where` as an LQL
   clause (its own example is `test or OTSubType: 189`) and `OTLocation` appears
   in it, but no modified-date region does. The default follows OpenText's LQL
   form (`{OTModifyDate:(QLRANGE "YYYYMMDD ~ YYYYMMDD")}`) and is overridable with
   `CSM_SYNC_DELTA_WHERE`. Until a live instance proves that the clause filters
   (see [docs/live-instance-checklist.md](docs/live-instance-checklist.md)), treat
   incremental sync as best-effort: the window is bounded by calendar dates and
   the cursor is the client's own clock, so index lag, clock skew or a day
   boundary can leave a change behind the next window's lower bound. It also
   cannot guarantee coverage of a list that shifts between pages. What a deployer
   must do: keep an overlap sized for the index lag you observe, and run a
   scheduled full pass (`CSM_FULL_RESYNC_INTERVAL_SECONDS`) as the reconciliation
   that a delta cannot be. If the clause does not filter on your release, the pass
   records the error and keeps the cursor, so the mirror reports itself stale
   instead of silently claiming to be current.
3. **Mirror mode needs member ids on 26.4.** An ACL entry carries `right_id` and
   no name, so `CSM_IDENTITY_USER` alone cannot match an entry. Set
   `CSM_IDENTITY_ID` (and `CSM_IDENTITY_GROUP_IDS`, or `CSM_IDENTITY_GROUPS`
   when the response does carry names). Without them the mirror fails closed:
   every gate denies, and `cs_whoami` / the logs say why.
4. **Read-only.** No upload, move, delete or re-permission. Deliberate: an agent
   that can write to a records repository needs a different authority model.
5. **Metadata, not content, in the mirror.** The mirror holds names, properties
   and ACLs. It does not index document text, so `cs_local_search` searches
   metadata; full-text questions go through `cs_search` and Content Server's own
   index.
6. **One Content Server per process.** No multi-repository routing yet.
7. **Documentum is a designed extension point, not an implementation.** The
   `Source` boundary and the mapping problems are written up in
   [docs/documentum.md](docs/documentum.md); shipping a half-working second
   backend would be worse than shipping one that works.
8. **Sync is single-writer per database.** One pass at a time, enforced in the
   process and across processes by a lock file beside the mirror
   (`CSM_SYNC_WRITER_LOCK_SECONDS`, default 30). A second pass gets `sync_busy`
   rather than interleaving its reads and writes with the first. On a platform
   without `fcntl` the cross-process lock is not available and only the
   in-process one applies.
9. **One process identity by default; per-caller identity is an opt-in.** Out of
   the box the server authenticates to Content Server with one credential and, in
   mirror mode, evaluates the ACLs of one named identity: every session it accepts
   is that same identity. That is the right trust model for stdio, where the
   client that launched the process is the only caller. It is not a trust model for
   a shared listener, so **the connector refuses to serve HTTP on a non-loopback
   address** unless `--allow-shared` is passed, and it logs a warning naming the
   shared identity whenever HTTP is used at all. With
   `CSM_PER_CALLER_IDENTITY=true` each request instead carries the caller's own
   Content Server ticket in the `OTCSTicket` header, every upstream call for that
   request uses it, a request without one is refused with
   `caller_identity_required`, and a shared HTTP binding is allowed because there
   is no shared identity left to hand out - [docs/per-caller-identity.md](docs/per-caller-identity.md).
   It is not multi-tenancy by itself: the header has to be set by something the
   connector trusts, the mirror is still one shared snapshot, and TLS, header
   stripping and rate limiting stay the deployment's job. What a deployer must do:
   for one trusted caller use private stdio or loopback HTTP; for several, either
   turn on per-caller identity behind a gateway that authenticates the caller, or
   run a separate process and credential per principal. `--allow-shared` on its own
   still means "I isolated this myself": it does not make the connector
   multi-tenant.
10. **The local mirror cannot guarantee current access.** `cs_local_search`,
    `cs_changes` and the mirrored ACLs describe the repository as of the last sync,
    not as it is now. A document the mirror shows may have been deleted, moved out
    of the roots, or had its permissions revoked upstream since; a document it does
    not show may have just been created. Mirror mode narrows this with a freshness
    bound and a live ACL re-read before a gated read, but the row set itself is
    still a snapshot. What a deployer must do: use the mirror for discovery, not as
    an authority on current access - open anything that matters through
    `cs_get_node` / `cs_search`, which are live, and keep `CSM_SYNC_LAG_*` tight
    enough that health reports the mirror as degraded before its staleness
    matters. Where current access is a requirement, use `passthrough`, which has
    no local copy to go stale.

## Tests

```bash
python -m pytest -q                       # 191 tests, ~50s
python -m pytest -q -m "not slow"         # skip the subprocess test
python -m pytest -q --cov=content_server_mcp --cov-report=term-missing
```

The suite runs the real code against the real simulator: real pagination, real
ACL evaluation, real 429/503 faults, real auth flows (including a fake OTDS), and
one end-to-end test that launches the console script and speaks JSON-RPC over
stdio the way an MCP client does.

CI (`.github/workflows/ci.yml`) runs ruff, mypy, pytest on 3.12/3.13/3.14/3.15 with an
85% coverage floor, a CLI end-to-end job against the simulator, and a Docker
build that also checks the image does not run as root.

## Roadmap

- [ ] Verify against a real Content Server and correct the endpoint map (issue
      tracker, `good first issue` for anyone with a dev instance)
- [ ] Documentum backend behind the same `Source` boundary
- [ ] Optional text extraction of renditions into the mirror, so local search can
      cover content as well as metadata
- [ ] Published image and PyPI release
- [ ] Write tools behind an explicit, separate opt-in (see SECURITY.md)

## License

MIT - see [LICENSE](LICENSE).
