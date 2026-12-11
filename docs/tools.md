# Tool reference

Every tool returns a dict. Failures are values, not protocol errors:

```json
{"ok": false,
 "error": {"code": "permission_denied",
           "message": "connector policy denied see: identity bob does not hold 'see'",
           "hint": "The mirrored permissions for the acting identity do not allow this. This is the connector's decision, not Content Server's.",
           "retryable": false}}
```

Error codes: `config_error`, `protocol_error`, `invalid_request`, `not_found`,
`upstream_forbidden`, `upstream_auth_failed`, `upstream_unavailable`,
`upstream_timeout`, `rate_limited`, `permission_denied`, `identity_unresolved`,
`sync_busy`, `capability_unsupported`, `rendition_missing`,
`read_only_violation`.

---

## `cs_search`

Live search against Content Server.

| Argument | Type | Notes |
| --- | --- | --- |
| `query` | string | full-text query, uses the server's own index |
| `where` | string | Content Server search syntax, e.g. `{OTName:contract*}` or `{OTSubType:144}` |

`query`, `where` and `parent_id` are folded into **one** LQL clause, because
26.4's `POST /v2/search` has no separate `query` or `regions` parameter:
`cs_search(query="contract", parent_id=2002)` sends
`where=contract AND OTLocation:2002`. Every expression that contains a top-level
`or` is wrapped in parentheses first - both `where` and `query` - so a scope
cannot bind to one branch and leave the other searching the whole repository.
| `parent_id` | int | scope to a container and its subfolders (sent inside the LQL clause as `OTLocation:<id>`) |
| `limit` | int | default 25, capped by `CSM_MAX_SEARCH_LIMIT` |
| `page` | int | 1-based |

Returns `nodes[]`, `page`, `limit`, `total`, `has_more`, `next_page`, `source:
"upstream"`, and in mirror mode `filtered_out`.

`filtered_out` is the point worth understanding: Content Server filters search
rows by the permissions of the identity the connector authenticates as. In
passthrough mode that is the caller, so the server's answer is the answer. In
mirror mode it is a service identity that can read the mirrored subtree, so the
connector drops the rows the mirrored identity may not see and counts them.

## `cs_local_search`

Search the metadata mirror. `query` may be empty, which lists what is mirrored.

Returns `nodes[]`, `count`, `limit`, `has_more`, `source: "mirror"`,
`mirror_lag_seconds`. Fast, and works while Content Server is unreachable - but only
as fresh as the last sync, which is why the lag is in the answer.

Its **authorization** is as fresh as that sync too. Rows are gated against the ACLs
the mirror holds, refreshed on a cooldown (`CSM_ACL_REFRESH_COOLDOWN_SECONDS`) and
under a per-minute refresh budget, so a grant or a revocation made upstream may not
be reflected here yet. That is the price of answering without asking Content Server,
and it is why this tool is not the place to prove that a caller cannot see something:
`cs_search` asks the server as the acting identity.

With `CSM_PER_CALLER_IDENTITY=true` this tool is refused (`capability_unsupported`).
The mirror is one shared snapshot written by the process account, so its rows, ACLs
and tombstones say nothing about what a particular caller may see, and a pass run
with the caller's restricted visibility would rewrite metadata and cursors for
everybody. In that mode every read is live: `cs_search`, `cs_get_node`,
`cs_list_children`, `cs_list_versions`, `cs_list_renditions`.

`offset` starts the search further into the match set, and whenever the answer says
`has_more` it also carries `next_offset`: pass that back as `offset` to read what a
scan-budget stop or the `limit` left behind. Every row before `next_offset` was
scanned - shown or withheld by the gate - so continuing there neither repeats nor
skips a row that the mirror did not change underneath it.

**Paging is best effort, not a snapshot.** An offset is a position in a live mirror,
not a copy of it. The mirror is rewritten by sync passes while a caller pages
through it, so a pass that inserts, deletes or renames rows between two pages moves
the rows under the offset: a later page can repeat a row an earlier page already
showed, or step over one that shifted into a position already read. `next_offset`
is the number of rows scanned so far, which is why a deletion below it shifts the
rest by one.

What that means for a caller:

* reading a large set page by page in a repository that is being synced gives an
  answer that is *close to* the match set, not a consistent cut of it;
* a count or an export that has to be exact should come from `cs_search` (live, one
  answer from the server) rather than from paging the mirror;
* to follow what moved while you were reading, poll `cs_changes` with the `last_seq`
  from the previous answer, or re-read the set and compare;
* a page is at most 200 rows, so a larger `limit` is clamped and the answer reports
  the `limit` it used.

## `cs_get_node`

`node_id` → `node` with `id`, `name`, `type`, `subtype`, `parent_id`, `mime_type`,
`size`, `modified_at`, `created_at`, `owner`, `description`, `container`.

`size` and `mime_type` come from the node's latest version, because 26.4 does not
carry them on the node properties. `version_count` is reported only when the
release sends one: it is not a 26.4 node property, and `cs_list_versions` is the
exact answer.

## `cs_list_children`

`node_id`, `page`, `limit` → `children[]` plus paging fields and `parent_id`.

## `cs_list_versions`

`node_id` → `versions[]` (oldest first) with `version_number`, `name`,
`description`, `created_at`, `created_by`, `size`, `mime_type`,
`rendition_types[]`; plus `versions_complete` and, only when it is true, `latest`.

`latest` is reported **only** for a complete listing. A listing that stopped at its
page limit, contradicted its own paging, or lost a record the parser could not read
ends with an older version, and calling that "the latest" is how a caller downloads
the superseded policy and quotes it as current. An incomplete listing carries
`versions_note` saying why, and `cs_fetch_rendition` without a `version` raises
`version_history_incomplete` rather than guessing.

## `cs_list_renditions`

`node_id`, optional `version` (latest when omitted) → `version` and
`renditions[]` with `rendition_type`, `mime_type`, `size`, `created_at`.

Requires `see_contents` in mirror mode: a rendition list is about a document's
content, not about whether it exists. There is no published list of default
rendition types and a document need not have a PDF, so read the types here rather
than assuming one.

## `cs_fetch_rendition`

`node_id`, optional `rendition_type`, optional `version`.

Downloads to `CSM_RENDITION_CACHE_DIR` and returns `path`, `mime_type`, `bytes`,
`sha256`. Requires `see_contents` in mirror mode. Omit `rendition_type` and the
first type the rendition list reports is used, with `rendition_type_source`
saying so; nothing defaults to `pdf`.

The `path` is on **the host running the connector**, not on the client's machine -
`path_scope` says so in the answer. A client on another host cannot open it, and
should not try: the connector is what holds the file, so ask it for the bytes
instead of reading a path that only exists on the other side of the connection.

A version without that rendition is `rendition_missing` (not `not_found`): 26.4
answers an absent rendition with a generic 500 and no 404. A 500 alone does not
prove absence, so the connector confirms it against the rendition list - the type
must be missing from a listing it could actually read - and otherwise leaves the
upstream error as `upstream_unavailable`. 502/503/504 are always an outage.
A rendition 500 is confirmed as `rendition_missing` only by a listing that was
read successfully and genuinely carries no such type. A listing this client cannot
read - an unrecognised envelope, or records without a `rendition_type` - is a
protocol error, so the original upstream error stands: "this document has no PDF"
is a wrong answer an agent cannot check.

Refuses a body above `CSM_RENDITION_MAX_BYTES` and a mime type outside
`CSM_RENDITION_MIME_ALLOWLIST` with `capability_unsupported` - a cap that is
enforced mid-stream, so a lying `Content-Length` does not help. The allowlist is
an exact match, and a download that carries no `Content-Type` is refused rather
than waved through, because "the server did not say" is not a permitted type.

## `cs_permissions`

`node_id` → the entries that apply to the acting identity (`entries[]`,
`acl_scope`), where they came from (`source`), when the mirror last saw them
(`acl_synced_at`) and, in mirror mode, `effective_rights`. In passthrough mode
`effective_rights` is `null` with a note, because upstream decides and a local
guess would be misleading.

This call is gated like any other node read: an ACL names every member and every
right on the node, so reading the ACL of a node the identity may not see would
disclose the node's whole access list. A node the identity cannot see comes back
as `permission_denied`, not as its entries.

`acl_scope` says what `entries[]` is:

* `identity` (default) - the grants that apply to the acting identity: its own
  entries and public ones. A caller that holds only `see` gets this and nothing
  wider; knowing a node exists is not permission to read who else can open it.
* `full` - the node's whole access list. Operator-only: it needs
  `CSM_EXPOSE_RAW_ACL=true`, which `Settings.validate` refuses in mirror mode, and
  it is still not returned to a caller that holds only `see`.

In passthrough mode the ACL is read from Content Server on every call and the
mirror's copy is refreshed from it. A cached ACL is never reported as the current
one, and a failed read raises instead of falling back to the copy: a failed read
is not evidence that the old grants still stand. With no identity configured,
passthrough returns `entries: []` and says so - the connector cannot tell which
entries apply to the caller and does not guess.

## `cs_audit`

`node_id`, `since`, `until` (dates, `YYYY-MM-DD`), `page`, `limit`,
`include_labels` → `events[]` with `event_type`, `occurred_at`, `user`,
`version_number`; plus `page`, `limit`, `total`, `has_more`, `next_page` and
`audit_complete`. `capability_unsupported` when auditing is off.

`since` and `until` are **dates**, because that is what the upstream filter is
(`format: date`). A time of day in either is truncated to its date, so the window is
whole days, and an answer that used them carries `date_filter_precision` saying so.
An `occurred_at` is a date for the same reason: the audit row has no timestamp this
connector can trust.

The call is paged upstream, so `audit_complete` says whether `events[]` is everything
the server holds for the window. When it is false, `has_more` and `next_page` say
where the rest is, and `audit_note` says what is missing - a later page, a record
that could not be read, or a page that came back empty under a non-zero total.
Reading one page and treating it as the trail is how a deleted-and-recreated document
looked untouched.

`event_type` is the integer Content Server sent and is the value to filter or
compare on; 26.4 publishes no enum for it. `include_labels: true` adds an
advisory `event_type_label` for the codes the OpenText administration guide names
(1 create, 2 delete, 4 copy, 5 rename, 9 permissions changed, 11 version added,
12 version deleted, 16 rendition created, 17 rendition deleted). An unlisted code
keeps its integer and gets no label, and the response says the labels are
advisory.

## `cs_changes`

`since_seq`, `limit` → `changes[]` (`seq`, `node_id`, `kind` = `added` |
`updated` | `removed`, `at`), `count`, `last_seq`, `has_more`.

Poll with the `last_seq` from the previous answer: it is the last sequence this
page actually scanned, not the newest sequence in the log, so the next poll
starts where this one stopped, even when every row on the page was filtered out.
`has_more` says whether more remain.

What the feed deliberately does not report:

* **A count of hidden rows.** `filtered_out` used to say exactly how much activity
  the caller was not allowed to see, which is a fact about other people's
  documents. Rows the acting identity may not see are simply absent.
* **The global sequence.** `global_last_seq` (and gap arithmetic over raw
  sequence numbers) reveals activity that was filtered out.
* **Why a node was removed.** `kind` is `removed` whether the node was deleted or
  left the configured sync roots; the mirror's own `source` is not exposed, so the
  feed cannot be used to probe for documents that exist outside the caller's
  view.

## `cs_sync_status`

`mirror` counts (`nodes`, `live`, `deleted`, `containers`), `cursor`,
`cursor_age_seconds`, `last_ok_at`, `lag_seconds`, `last_full_at`, `last_error`,
`failed_passes`, `last_pass`, `running`, `strategy`, `change_seq`.

## `cs_sync_now`

`mode` (`incremental` | `full`), `max_seconds` (default 60) → `pass` (the stats
above plus `complete` and `errors`) and the refreshed `sync` status.

Both arguments are checked before anything runs. A `mode` that is not one of the two
is refused with `invalid_request` instead of being run as a delta, and so is a
`max_seconds` that is not a finite number, is negative, or is above 3600. `0` means
no budget, which is why a negative or `NaN` duration used to be dangerous: it reached
the engine as "no budget" while the caller believed it had asked for a short pass.

An incomplete pass is still `ok: true` at the tool level: the pass ran, and what
it could not do is in `pass.errors`. `sync_busy` is the one error, when another
pass holds the lock.

`cs_sync_now` reports `ok` as whether the pass completed: an incomplete pass is
not a success, and `ok: true` next to `pass.complete: false` told an agent the sync
worked when the mirror had just failed to advance its cursor.

## `cs_health`

`deep` (bool) adds one extra upstream round trip.

```json
{"status": "ok", "exit_code": 0, "connector_version": "0.1.0",
 "checks": [{"name": "upstream", "status": "ok", "detail": "read node 2000 (Enterprise)", "latency_ms": 3.1},
            {"name": "auth", "status": "ok", "detail": "ticket authentication accepted"},
            {"name": "sync_lag", "status": "ok", "detail": "mirror is 0s stale"},
            {"name": "mirror", "status": "ok", "detail": "mirror holds 14 live nodes (0 tombstones)"},
            {"name": "upstream_errors", "status": "ok", "detail": "0 failures in 9 upstream requests"}],
 "connector": {"base_url": "...", "auth_mode": "ticket", "permission_mode": "passthrough",
               "identity": {"user": null, "groups": []}, "read_only": true},
 "sync": {...}, "transport": {...}}
```

## `cs_whoami`

Configured identity, upstream identity (`GET /api/v1/auth`, plus group ids from
`/api/v2/members/memberof`), `auth_mode`,
`permission_mode`, `base_url`, and `upstream_error` when identity resolution
failed.

## Resources

| URI | Content |
| --- | --- |
| `cs://health` | the same report as `cs_health`, pretty-printed JSON |
| `cs://sync/state` | `cs_sync_status` payload |
| `cs://identity` | `cs_whoami` payload |
