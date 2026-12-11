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
  where={OTModifiedDate:<cursor>..}
  page=1..n, limit=CSM_SYNC_PAGE_SIZE
```

For each node: upsert, and in mirror mode fetch its effective ACL. The cursor
written at the end is the **start time of the pass**, not the newest timestamp
seen. That one choice removes a whole class of bug: a node modified while the
pass is running sorts before the cursor if you use "newest seen" and is lost
until it changes again. With "pass start" it is simply re-read next time, and
re-reading a few nodes costs nothing.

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
 "last_seq": 41}
```

`source` says which mechanism produced the row (`sync`, `delta`, `full`), which is
what you want when a deletion looks surprising.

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
