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

The tempting shortcut is `GET /api/v2/me`, which returns the *authenticated*
user's groups - and in mirror mode the authenticated user is the service account,
not the mirrored identity. Using it would hand the mirrored identity the service
account's groups: a silent over-grant, the worst kind of permission bug.

So:

1. if `CSM_IDENTITY_GROUPS` is set, those are used;
2. otherwise, if the authenticated user **is** the mirrored identity, `/me`
   groups are used (they are genuinely about that identity);
3. otherwise the group list stays empty, a warning is logged, and group entries
   simply never match - which denies rather than grants.

Set `CSM_IDENTITY_GROUPS=Legal,Records Managers` when mirroring another identity.
A future version can resolve memberships through the member/permission endpoints
once that has been verified on a real instance.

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
