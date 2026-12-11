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
| `see` to know a node exists, `see_contents` to read a rendition | Content Server's own two-level visibility rule |
| ACL older than the freshness bound → deny | a stale mirror must fail closed, not open |
| Empty group list → group entries never match | see below |
| Search results filtered locally, `filtered_out` counted | the service account can see everything upstream |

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

## Testing this

`tests/test_permissions.py` covers the evaluation matrix (group, user, public,
union, empty, stale). `tests/test_service.py` covers it end to end against the
simulator, including the case that matters most: authenticating as `admin` while
mirroring `carol` must not grant carol admin's groups.
