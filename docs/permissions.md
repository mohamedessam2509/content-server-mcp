# Permissions

## The problem in one sentence

An MCP client holds one credential; Content Server holds per-object ACLs for many
identities, and an agent that cannot tell those apart will happily summarise a
salary spreadsheet to the wrong person.

## Two modes

### `passthrough` (default)

The connector authenticates as one identity and asks Content Server for
everything as that identity. Every ACL is enforced upstream, on every call,
including search visibility. The connector adds no policy of its own and holds no
second copy of document content.

Use it when the agent should see what its own account sees - which is the normal
case for a personal assistant or a per-team connector.

`cs_permissions` in this mode returns the node's ACL entries and
`effective_rights: null`, because a locally computed answer would be a guess
dressed as a fact.

### `mirror`

The connector authenticates with a service credential (one that can read the
whole mirrored subtree) and enforces the ACLs of a **named identity**
(`CSM_IDENTITY_USER`) locally. This is what makes a single connector serve an
agent that must see exactly what "alice" sees.

It is also the mode where a bug becomes a disclosure, so it is deliberately
awkward:

| Rule | Why |
| --- | --- |
| No identity → refuses to start (`ConfigError`) | evaluating an ACL for "whoever" is meaningless |
| Missing ACL entry → deny | absence of evidence is not permission |
| `see` to know a node exists, `see_contents` to list or download a rendition | Content Server's own two-level visibility rule |
| ACL older than the freshness bound → deny | a stale mirror must fail closed, not open |
| Empty group list → group entries never match | see below |
| Search results filtered locally, `filtered_out` counted | the service account can see everything upstream |

## Search is filtered by Content Server, by the identity you authenticate as

Content Server applies permissions to search on the server side. The *Search
Administration Guide* ("Defining Search Results Counts") has an administrator
configure how many extra search results Content Server checks permissions for,
which only makes sense because the check happens before rows are returned; the
guide distinguishes the rows a user can see from an unpermissioned count and
documents an administrator bypass. The 26.4 REST specification does not restate
the row-filtering rule for `POST /v2/search` - it only reserves user
impersonation for system administrators - so the filtering is a product
behaviour the REST document assumes rather than describes.

Two consequences, and they are the whole reason this section exists:

1. **There is no client-side ACL step to reproduce.** Search results are already
   the ones the searching identity may see. The connector does not re-implement
   that filter in passthrough mode, and it could not do so faithfully.
2. **A privileged service identity changes what search returns.** In mirror mode
   the connector authenticates as an account that can read the whole mirrored
   subtree, so `cs_search` gets everything that account can see. Content Server
   has no idea which identity is being mirrored, so **the connector's gate is the
   only thing standing between the service account's visibility and the caller**.
   `cs_search` therefore drops each node the mirrored identity may not see and
   reports the number it dropped as `filtered_out`.

If results must reflect the caller's own rights, search as the caller
(`passthrough`). Mirror mode is for one connector serving several identities, and
the price of that is that the gate has to be right.

## See and See Contents: why a download needs the second one

The *System Administration Guide* (§2.3) defines See as seeing the item's name
and See Contents as opening or downloading the item. That is the product-level
basis for the connector's rule:

| Tool | Right required in mirror mode | Why |
| --- | --- | --- |
| `cs_get_node`, `cs_list_children`, `cs_list_versions`, `cs_audit` | `see` | metadata only: the node exists and what it is called |
| `cs_list_renditions` | `see_contents` | the list is about the document's content, not its existence |
| `cs_fetch_rendition` | `see_contents` | this returns bytes |

A `see`-only identity is a real case - it can see that a document exists without
being allowed to open it - and a gate that accepted `see` on the download path
would hand out exactly the bytes that right withholds. `tests/test_service.py`
covers it end to end: a node whose ACL grants a group `see` and nothing else
answers `cs_get_node`, and refuses `cs_list_renditions` and `cs_fetch_rendition`.

What is **not** in the documents: an endpoint-level permission declaration for
the rendition content GET, or an exact minimum right for every field
`GET /v2/nodes/{id}` returns. The rule above follows the product's own definition
of the two rights, and mirror mode fails closed when an entry grants neither.

## Group ACLs, and why the connector will not borrow them

Group entries are most of a real ACL. To evaluate them the connector needs the
identity's group list, and Content Server has no cheap "groups of another user"
call.

The tempting shortcut is `GET /api/v1/auth`, which returns the *authenticated*
user's groups - and in mirror mode the authenticated user is the service account,
not the mirrored identity. Using it would hand the mirrored identity the service
account's groups: a silent over-grant, the worst kind of permission bug.

So:

1. if `CSM_IDENTITY_GROUPS` is set, those are used;
2. otherwise, if the authenticated user **is** the mirrored identity,
   `GET /api/v1/auth` plus `GET /api/v2/members/memberof` are used (they are
   genuinely about that identity, and they bring the member ids with them);
3. otherwise the group list stays empty, a warning is logged, and group entries
   simply never match - which denies rather than grants.

Set `CSM_IDENTITY_GROUPS=Legal,Records Managers` when mirroring another identity.

### Refreshing that snapshot

A group list read at startup is a snapshot, and a membership removed afterwards
would keep its grant for as long as the snapshot is trusted. So an upstream-sourced
list is trusted for `acl_max_age_seconds` (the same bound as an ACL) and then
re-read, and the re-read follows three rules:

* **It replaces the snapshot.** The new list is the identity's groups - including
  an empty one. Merging, or keeping the old list when the new one is empty, is how
  a revoked membership survives a refresh; `tests/test_hardening.py` removes a
  membership and asserts the grant is gone.
* **An incomplete snapshot is refused.** `GET /api/v2/members/memberof` publishes
  no paging block, so a short page set is indistinguishable from a short list. A
  list that cannot be shown to be complete is not applied: it looks exactly like a
  revocation and would revoke access the identity still has. The gate denies and
  says why.
* **No data, no new timestamp.** The snapshot's age restarts only when a complete
  snapshot arrived. A failed or partial read leaves the age where it was, so the
  next call tries again instead of treating the failure as a fresh answer.

A configured `CSM_IDENTITY_GROUPS` is never refreshed: the operator owns that list
and the connector does not overrule it.

## Matching an entry: ids first, names second

Content Server 26.4 answers `GET /v2/nodes/{id}/permissions` with entries like

```json
{"permissions": "see,see_contents", "right_id": 12, "type": "owner"}
```

There is no member name. So an entry is matched by `right_id` against the
identity's member ids - `CSM_IDENTITY_ID` for the user, `CSM_IDENTITY_GROUP_IDS`
for its groups - and, when a response does carry a name (an expanded entry, or a
simulator), by that name too. Public entries (`type: "public"`) apply to
everyone.

This is why mirror mode on 26.4 needs ids and not just names: a mirror configured
with names alone matches no entry and fails closed. It says so in the log and in
`cs_whoami` rather than quietly returning nothing.

The rights in `permissions` are a **comma separated string**, not a list. A
parser that expects a list reads every entry as "no rights", which is a
fail-closed mirror denying everything - a bug that looks like a permission
problem rather than a parsing problem, which is why there is a test for the exact
26.4 entry shape in `tests/test_client.py`.

## Freshness

`PermissionMirror` takes `acl_max_age_seconds` (default 3600). An ACL older than
that is treated as unknown and denied, and the decision says so:

```json
{"allowed": false,
 "reason": "mirrored ACL is 5400s old, above the 3600s freshness bound; failing closed"}
```

Keep the sync interval comfortably shorter than the freshness bound, or every
mirror-mode read after the first hour will be refused. The health check's
`sync_lag` covers the same ground from the operator's side.

## Rights understood

`see`, `see_contents`, `edit_attributes`, `edit_permissions`. Public entries
(`public`, `everyone`, `anonymous`) grant to anyone. Anything else in an ACL is
carried through in `cs_permissions` but is not needed by a read-only connector.

## What is not enforced

- **Node-level inheritance** is resolved by Content Server: the connector mirrors
  the *effective* ACL that the node read reports, so inherited entries are
  already in the mirror.
- **Category/attribute-level security** is not modelled. If your repository
  restricts individual attributes, mirror mode would show them. Passthrough mode
  is not affected, because upstream decides.
- **Row-level conditions** (dynamic permissions) are not evaluated; a dynamic
  entry that grants `see` would be mirrored as a plain grant. This is the main
  reason passthrough remains the default and the recommended mode.
- **The effective-rights rule when ACL entries overlap** on one node (owner,
  group, public and custom entries at once) is not documented anywhere this
  project could verify: precedence and exceptions are undefined. The mirror
  unions the rights of every entry that matches the identity, which is the
  reading that cannot over-grant on a single entry and is the one the tests pin
  down. If your site relies on a documented precedence rule, use passthrough.
- **Administrator bypass in search.** The search administration guide documents
  an administrator configuration that checks permissions for a bounded number of
  extra rows. That is a server-side setting; the connector neither reads nor
  changes it, and it does not weaken the connector's own gate.

## One identity per process

Neither mode binds a *caller* to a Content Server identity. The process
authenticates with one credential; in mirror mode it also evaluates one named
identity's ACLs. Every session the MCP server accepts is served as that same
identity, and there is no caller authentication on the MCP surface to change that.

- **stdio** is the intended shape: the client that launched the process is the
  only caller, so "one process identity" and "one caller" are the same thing.
- **HTTP** is refused on a non-loopback address unless `--allow-shared` is passed,
  and every HTTP start logs a warning naming the identity that all sessions share.
  `--allow-shared` is for an operator who has put authenticated per-principal
  isolation in front of the connector; it does not make the connector itself
  multi-tenant, and no code path in this repository distinguishes one caller from
  another.
- Serving several principals from one process safely would need, at minimum, a
  caller-to-identity binding established at session start, a credential (or
  upstream impersonation) per principal for the live reads, and a mirror keyed by
  principal. None of that exists here, so the honest answer is one principal per
  process.

A second consequence: `cs_permissions` and `cs_changes` are gated exactly like the
rest of the tools. An ACL lists every member and right on a node, and the change
log names nodes the caller may not see, so neither is readable without the gate.

## Testing this

`tests/test_permissions.py` covers the evaluation matrix (group, user, public,
union, empty, stale). `tests/test_service.py` covers it end to end against the
simulator, including the case that matters most: authenticating as `admin` while
mirroring `carol` must not grant carol admin's groups.


## Refreshing an ACL: one at a time, and not for free

A stale ACL is re-read upstream before it authorizes anything. That is a request
the caller can provoke, so it is bounded three ways:

* **One in-flight refresh per node.** Concurrent reads of the same stale ACL wait
  for the single read already running instead of each starting their own.
* **A failure cooldown.** For `CSM_ACL_REFRESH_COOLDOWN_SECONDS` (default 5) after
  a failed refresh the gate denies without asking again. It was failing closed
  either way; this fails closed without spending a request per call.
* **A refresh budget.** `CSM_ACL_REFRESH_BUDGET_PER_MINUTE` (default 60) caps
  upstream ACL reads per minute across the process. Past it the gate denies and
  says the budget is spent, rather than queueing more work against a server that is
  evidently struggling.

All three deny. None of them ever answers from a cached grant.
