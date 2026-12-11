# Documentum: what it would take

Documentum is the other half of the same problem - the connector's shape
(transport, permission gate, mirror, sync, health) is platform-neutral, and only
the `ContentServerClient` is not. This note records what a Documentum backend
would need, so the next person does not rediscover it, and so nobody ships a
half-working second backend in the meantime.

## The boundary that exists today

`service.py` depends on a small set of client methods:

```
whoami()                      get_node(node_id)          list_children(...)
search(...)                   list_versions(node_id)     list_renditions(...)
download_rendition(...)       get_permissions(node_id)   audit_events(...)
ping()
```

Anything that implements those ten methods and returns the `models.py`
dataclasses can drive the service, the mirror, the health check and the MCP
tools unchanged. That is the extension point: a `DocumentumClient` plus a second
`endpoints.py`, not a fork.

## What maps cleanly

| Concept | Content Server | Documentum (REST `/dctm-rest`) |
| --- | --- | --- |
| object read | `GET /api/v2/nodes/{id}` | `GET /repositories/{repo}/objects/{id}` |
| children | `GET /api/v2/nodes/{id}/nodes` | `GET .../objects/{id}/objects` (folder) or a DQL query |
| versions | `GET .../versions` | `GET .../objects/{id}/versions` |
| content | `GET .../renditions/content` | `GET .../objects/{id}/content-media?format=...` |
| search | `POST /api/v2/search` (one LQL `where` clause) | `GET .../objects?dql=...` |
| ACL | `fields=permissions` on the node | `GET .../objects/{id}/acl` + `.../acl/entries` |

## What does not

1. **The permission model is genuinely different.** Content Server grants named
   rights (`see`, `see_contents`, ...) per user/group/public. Documentum assigns
   an ACL with a *permit level* (0-7: `None` to `Delete`) plus per-object
   extended permissions. "Can this identity read the content" is `permit >= 2`
   on some matching ACL entry, and ACLs can be inherited, shared and reassigned.
   A mirror would need a second evaluation strategy, not a renamed one - which is
   the strongest argument for putting a `PermissionPolicy` protocol next to the
   existing `PermissionMirror` rather than editing it.

2. **Search is a query language, not a `where` string.** Delta sync would use
   `dql=select r_object_id from dm_document where r_modify_date > date('...')`,
   which also changes the paging model (no `links` next-href; `items-per-page`
   plus `page`). The sync engine's `_run_delta` would need a source-specific
   query builder.

3. **Deletions need `r_object_id` tombstones from audit or a full walk.** Same
   rule as today: tombstone only from a completed walk, or from
   `dm_audittrail` when it is enabled and readable.

4. **Renditions are a format parameter, not a list.** `content-media?format=pdf`
   either returns something or 404s, so `list_renditions` becomes a capability
   probe rather than a listing - which changes what `cs_list_renditions` means for
   that backend. That is a tool-contract question, not just an implementation
   detail, and it is the reason this is a design note rather than a stub module.

## If you want to build it

1. Extract the ten methods above into a `Source` protocol in
   `content_server_mcp/sources/base.py`, with `ContentServerSource` as the only
   implementation (mechanical, no behaviour change).
2. Add `DocumentumSource` with its own `endpoints.py`, and a
   `DocumentumPermissionPolicy` behind the same `decide()` shape.
3. Extend the simulator with a `dm_document` flavour, so the tests can prove the
   second backend instead of describing it.
4. Run `docs/live-instance-checklist.md` against a real repository before
   claiming support.

Open an issue before starting: the tool contract for renditions (point 4) needs a
decision that affects both backends.
