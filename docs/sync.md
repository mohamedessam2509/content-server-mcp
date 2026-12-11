# Sync, freshness and deletions

## What "in sync" means here

The mirror is a cache of node metadata and ACLs. It is *correct* when every node
the identity could reach upstream is present, and every node that no longer
exists upstream is tombstoned. It is *useful* when the gap between those two
states is short and visible.

Both are reported: `cs_sync_status` gives `lag_seconds` and `cursor_age_seconds`,
`cs_health` turns lag into `degraded`/`down`, and every `cs_local_search` answer
carries `mirror_lag_seconds`.

## Three mechanisms

### 1. Delta by modified date (every pass)

```
POST /api/v2/search
  where={OTModifyDate:(QLRANGE "<cursor date - overlap> ~ "<pass start date">}
  page=1..n, limit=CSM_SYNC_PAGE_SIZE
```

For each node: upsert once (deduplicated by node id, because the window
deliberately overlaps the previous pass), and in mirror mode fetch its effective
ACL. The cursor written at the end is the **start time of the pass**, not the
newest timestamp seen. That one choice removes a whole class of bug: a node
modified while the pass is running sorts before the cursor if you use "newest
seen" and is lost until it changes again. With "pass start" it is simply re-read
next time, and re-reading a few nodes costs nothing.

The clause is **closed at both ends and unverified**. No modified-date region
appears anywhere in the 26.4 REST specification; the default follows the region
name and calendar-date form OpenText's own LQL material uses, and
`CSM_SYNC_DELTA_WHERE` overrides it once a live instance has said what it
accepts. The safe half of this is not the clause, it is the reaction to a bad
answer: a response the client cannot read is a `protocol_error`, the pass records
itself incomplete, and **the cursor does not move**. An unreadable answer is never
recorded as "nothing changed".

### 2. Targeted deletion check (every delta pass)

Search cannot report deletions, so the delta alone would never remove anything.
Content Server bumps a container's modify date when a child is added or removed,
which gives a cheap signal: **every container touched by the delta is re-listed
once**, and mirrored children that are no longer there are tombstoned. The cost
is proportional to the number of changed containers, not to the size of the tree.

If a container's re-listing fails, that container's deletions are skipped and the
pass is marked incomplete - never the other way round.

### 3. Full walk (on demand, or on a schedule)

Breadth-first from `CSM_SYNC_ROOTS`, paging children, recursing into containers.
Used for the first pass, for `CSM_SYNC_STRATEGY=full` deployments, and as the
backstop for repositories where mechanism 2 does not hold (for example if a
release does not bump the parent on child removal).

## The safety rule

> A tombstone is only written by a walk that completed.

A pass that hits `CSM_SYNC_MAX_PAGES_PER_PASS`, its deadline, or an upstream
error sets `complete: false`, records why, and skips the tombstone phase
entirely. The next pass tries again.

The failure mode this prevents is the bad one: a walk that silently stops halfway
would see "the rest of the tree is missing" and tombstone a large part of the
repository, leaving an agent to tell a user their documents are gone. A stale
entry is a much smaller problem than that, so the connector always prefers stale.

`tests/test_sync.py::test_deletions_are_skipped_when_the_walk_does_not_complete`
constructs exactly that scenario: a node really is deleted upstream, the walk
fails mid-tree, and the assertion is that the mirror still holds the node and
reports the pass as incomplete.

## The change log

Every upsert and tombstone appends to `changes(seq, node_id, kind, at, source)`.
`cs_changes(since_seq)` returns the rows after a sequence number, so a client can
poll cheaply:

```json
{"ok": true,
 "changes": [{"seq": 41, "node_id": 3004, "kind": "deleted", "at": "2026-12-11T05:10:22+00:00", "source": "delta"}],
 "count": 1,
 "filtered_out": 0,
 "last_seq": 41,
 "has_more": false,
 "global_last_seq": 41}
```

`last_seq` is the last sequence this page scanned, not the newest sequence in the
log: polling with a global high-water mark would skip everything written between
the end of the page and that mark. `has_more` says whether more rows remain, and
`global_last_seq` carries the newest sequence for anyone who needs it.

`source` says which mechanism produced the row (`sync`, `verify`, `out-of-scope`,
`full`), which is what you want when a deletion looks surprising. `out-of-scope`
means the node still exists but has left every configured root, so it was removed
from the mirror rather than deleted upstream.

## What a delta cannot promise

The delta is best-effort until a live instance proves the date clause filters (see
[README "Honest limits"](../README.md#honest-limits)). It sends one bounded
window per configured root, scoped with `OTLocation` so the window cannot return
nodes from outside the mirrored subtree, and a per-pass id set stops a node that
shifts between pages from being applied twice. What it does not do is guarantee
that every change is seen: the bounds are calendar dates and the cursor is the
client's own clock, so index lag, clock skew or a day boundary can leave a change
behind the next window's lower bound. The overlap exists for that, sized by
`CSM_SYNC_DELTA_OVERLAP_SECONDS`, and a scheduled full pass
(`CSM_FULL_RESYNC_INTERVAL_SECONDS`) is the reconciliation that a delta cannot be.

A page that comes back empty while the server says more pages follow marks the
pass incomplete and leaves the cursor where it was. A truncated answer is not
"nothing changed".

## Running it

| How | Command |
| --- | --- |
| one pass | `content-server-mcp sync --mode incremental` (or `--mode full`) |
| from an agent | `cs_sync_now {"mode": "incremental", "max_seconds": 60}` |
| on a schedule | cron / systemd timer running `content-server-mcp sync` |
| inside the server | nothing automatic: a sync pass is explicit, so an agent never gets a surprise long tool call |

`CSM_SYNC_INTERVAL_SECONDS` and `CSM_FULL_RESYNC_INTERVAL_SECONDS` describe the
schedule you intend to run; the connector does not spawn its own timer. Running
the sync from cron keeps the MCP process simple and makes the schedule visible in
one place.

## Costs

| Operation | Upstream calls |
| --- | --- |
| delta, nothing changed | 1 |
| delta, 20 changed nodes | 2-4 |
| targeted deletion check | +1 per changed container |
| full walk of 10 000 nodes at page size 100 | ~100 + one per container |
| mirror mode | +1 ACL read per changed node |

Mirror mode is the expensive one. That is the price of local enforcement, and the
reason passthrough is the default.


## The mirror file belongs to one deployment

`CSM_DB_PATH` is not a scratch cache. Its rows are one repository's metadata,
tombstones and cached ACLs, read as one account and - in mirror mode - evaluated
for one identity. So the store writes a binding on first open and compares it on
every later open:

| field | what it is |
| --- | --- |
| `server` | the normalized base URL (scheme, host, port, context path) |
| `roots` | the configured `CSM_SYNC_ROOTS` |
| `permission_mode` | `passthrough` or `mirror` |
| `identity` | the mirrored principal (`CSM_IDENTITY_USER`), or none |
| `account` | the authenticated account (`CSM_USERNAME`) |

Any difference is a refusal - `mirror_binding_mismatch`, naming the fields that
differ - not a warning. Reusing one file for two servers would answer questions
about one deployment with another's cached ACLs and tombstones, and a mirror that
reports the wrong deployment's permissions is worse than no mirror at all.

What a deployer must do: give each deployment its own `CSM_DB_PATH`. Changing
roots, mode or principal is a new deployment; point it at a fresh file (or delete
the old one) and let the first full pass populate it. The refusal happens at open,
before any request is served, so a misconfigured start fails loudly instead of
answering with stale foreign data.


## What may write a tombstone

A tombstone tells an agent a document was deleted, and the agent has no way to
check. So the connector only writes one when the node itself answers with a
deletion it can trust:

* **Content Server's own error object, naming this node.** A JSON body with an
  `error` object that carries a code or a message *and* identifies the node - by
  `node_id`/`id`, or by a phrase like "Node 3004 not found". `404` on its own is
  not evidence: a proxy, a gateway or a WAF answers `{"error": "not found"}` for a
  path it does not route, and a proxy echoing `/api/v2/nodes/3004` names the node
  without knowing anything about it.
* **Anything else stays unverified.** HTML, an empty body, a bare JSON object, or
  an answer about a different node leaves the mirror row alone and counts the check
  as `unverified`. A stale row is a small problem; a live document reported as
  deleted is not.
* The exact 26.4 body for a deleted node is on
  [live-instance-checklist.md](live-instance-checklist.md): until an instance
  confirms it, deletions that do not match the shape above stay unverified rather
  than guessed at.

Two races are closed in the store rather than trusted to timing:

* **No revival outside the write transaction.** The decision to clear a tombstone
  and the write that would clear it happen in one `BEGIN IMMEDIATE` transaction,
  and the `UPDATE` itself refuses a tombstoned row (`WHERE id=? AND (? OR
  deleted=0)`). A check made before the transaction can be overtaken by another
  writer; then the unconditional update reports a deleted document as live.
* **One writer per database.** The in-process lock covers threads; a lock file
  next to the database (`<CSM_DB_PATH>.sync.lock`) covers processes, so a cron pass
  and an agent-triggered pass cannot interleave their reads and writes. A second
  writer waits `CSM_SYNC_WRITER_LOCK_SECONDS` (default 30) and then gets
  `sync_busy`.


## A page that contradicts its own paging

Three shapes are protocol errors rather than short pages, because a sync that
reads them as "the end" advances a cursor past rows nobody saw:

* a page numbered past `page_total`;
* more rows than `total_count`;
* a page that claims more pages follow but carries fewer rows than were requested.

And a delta whose rows add up to fewer than the `total_count` the server reported
for the window is recorded as incomplete, with the cursor left where it was.

## Readers page a mirror that is being rewritten

A sync pass writes the mirror while `cs_local_search` reads it, and SQLite gives the
reader a consistent statement, not a consistent series of them. Offset paging across
pages is therefore best effort: an insert, delete or rename between two pages shifts
the rows under the offset, so a later page can repeat a row or skip one. That is a
property of paging a live table, not a defect in one page's answer, and it is
documented for callers in [docs/tools.md](tools.md) with what to do instead - take an
exact cut from the live search, and follow movement with `cs_changes`.

## When a root keeps failing

A failing root stalls the delta (the cursor does not advance, which is the safe
direction) but it used to stall it silently. Now each root's consecutive failures
are counted in the mirror and, at `CSM_ROOT_FAILURE_THRESHOLD` (default 3), the
root is reported as stalled:

* `cs_sync_status` lists it under `stalled_roots`, with the last error and time;
* the health report's `sync_roots` check turns `degraded` and names the roots;
* `content-server-mcp sync --reconcile` is the way out: it records the request
  (`reconcile_requested_at`), runs a full walk instead of a delta, and clears the
  counters when that walk completes.

The request is recorded rather than implied, so an operator can see that a
reconciliation was asked for and whether it succeeded.


## What a delta may write, and where a node really is

* **A search hit is index data.** It may not clear a tombstone, may not overwrite a
  mirrored row whose `modified_at` is newer, and may not insert a row that predates
  the window it arrived in (that is most likely a node deleted after it was
  indexed). Only a live read or a listing writes those.
* **Scope comes from the parent the server just reported**, not from the mirror's
  own chain: a node that moved is still stored under its old parent. If the fresh
  parent is not mirrored, the row is left alone and counted as unverified - unknown
  scope is neither a deletion nor a scope claim.
* **A container that is gone takes its mirrored descendants with it.** Tombstoning
  only the container left documents live and searchable under a parent the mirror
  no longer had.
* **`CSM_FULL_RESYNC_INTERVAL_SECONDS` reaches the dispatcher.** A delta window can
  miss a change, and a walk is the only mechanism that notices; a configured
  interval nothing reads is not a backstop. A completed walk also clears the
  per-root failure counters that `sync --reconcile` exists for.
* **Completion follows the page size the server used**, not the one that was
  requested: a server that caps `limit` would otherwise make every page look full,
  or short, and the arithmetic would be wrong in both directions.
