# Live instance checklist

This connector targets **OpenText Content Server 26.4**. Its endpoint map,
payload shapes and field names were checked against the published 26.4 REST API
specification ("Content Server Rest API" 2.1.0, OAS 3.0.3) and the Content Server
REST API Implementation Notes, and the built-in simulator answers in exactly
those shapes. What has **not** happened is a single request against a real
Content Server: that is what this list is for.

Five things the document does not settle, and which this list exists to settle.
They are marked **Needs a live check** where they come up:

| Question | Where | Until it is answered |
| --- | --- | --- |
| Does `GET /v2/nodes/{id}/nodes` answer with `results[]` or one `results.data`? | §5 | both are read; zero, one and 2+ children are tested |
| Which rendition-list envelope does your build send? | §7 | all three documented shapes are read, the shape is logged |
| Does a modified-date LQL clause filter, and in which form? | §6 | closed window, deduplicated, cursor not advanced on an unreadable answer |
| Is a member's group list complete, given there is no paging block? | §3 | paged until a short page, `groups_complete` reported |
| What do the integer `event_type` values mean? | §9 | integers passed through; the administration guide's IDs are offered as optional labels only |
| Which `rendition_type` values does your build store, and does an absent one really answer 500? | §7 | the list is read, never assumed; a 500 is reported as `rendition_missing` |
| Which context path serves REST on your site? | §1 | taken from `CSM_BASE_URL`, never hard-coded |

Walk it in order against a non-production instance with a couple of documents.
Budget 30-45 minutes. Each step is one `curl`; each failure names the one line
that would change.

Set these first:

```bash
export CS=https://your-host/otcs/cs.exe     # base URL, before /api
export USER=your_service_account
export PASS='...'
```

## 1. The base URL

```bash
curl -s -o /dev/null -w '%{http_code}\n' "$CS/api/v1/auth"
```

`405` (method not allowed) means the path is right and the resource exists.
`404` means the context path is wrong - try `/otcs/cs.exe`, `/cs.exe`,
`/otcs/llisapi.dll`, or whatever your administrator uses. This is the most common
setup mistake, which is why `CSM_BASE_URL` refuses a value ending in `/api`.

The path is site specific and nothing in this connector hard-codes it. The
documented shapes are `https://<host>/OTCS/cs.exe` for the default IIS alias,
`https://<host>/otcs/cs` for the Linux/Tomcat example in the installation guide,
and `livelink` as the Linux installer's default CGI alias. REST is served through
the site's configured HTTP(S) listener - normally 80/443 or whatever port that
listener uses; **2099 is the Content Server service port, not the HTTP API port**,
so a `2099` in your base URL is almost always a wrong turn. No separate REST
module, enable switch or dedicated API port is documented.

## 2. Authentication

```bash
TICKET=$(curl -s -X POST "$CS/api/v1/auth" \
  -d "username=$USER" -d "password=$PASS" | sed -n 's/.*"ticket":"\([^"]*\)".*/\1/p')
echo "${TICKET:0:12}..."
```

The 26.4 specification documents this call as `username` + `password` (+ optional
`domain`) returning `{"ticket": "..."}`, with `OTCSTicket` as the header
afterwards. A non-empty ticket means `CSM_AUTH_MODE=ticket` will work. If your
site uses OTDS, the same shape goes to
`/otdsws/v1/authentication/credentials` and the header becomes `OTDSTicket` -
use `CSM_AUTH_MODE=otds_ticket`. If a proxy insists on Basic, use
`CSM_AUTH_MODE=basic`.

**Confirmed from the specification:** the form fields, the response field and
the failure codes (400 invalid value, 401 invalid credentials, 500 missing
argument). The Implementation Notes document OTDS as an **alternative**, not a
requirement: an `OTCSTicket` from `POST /api/v1/auth` is the documented route, and
the 26.4 specification declares no `OTDSTicket` header scheme. **Needs a live
check:** whether your deployment also requires a `domain`.

## 3. Identity and groups

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v1/auth" | head -c 400
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/members/memberof?page=1&limit=100" | head -c 400
```

26.4 has no `/api/v2/me`; identity is `GET /api/v1/auth`, which returns the
member object under `data` (`id`, `name`, `display_name`, privileges). The groups
come from `GET /api/v2/members/memberof`, a `results[]` array of member objects
under `data.properties`.

The connector sends **no** `fields` projection on the identity call. The
documented projection there is top-level (`fields=data`); `fields=properties` is
a node projection and the response has no `properties` block. If your build needs
a projection, add `fields=data` in `whoami()`.

- Both answer → good, `cs_whoami` shows the identity, the group names and the
  group ids.
- `memberof` is `403` → the connector keeps the identity, reports
  `groups_error`, and mirror mode needs `CSM_IDENTITY_GROUPS` /
  `CSM_IDENTITY_GROUP_IDS` set by hand.

**Needs a live check: whether the group list is complete.** The call accepts
`page` and `limit` but publishes no paging block, so the client reads pages until
one comes back short. Confirm that a user in more groups than `limit` returns the
rest on `page=2`; `cs_whoami` reports `groups_complete`, and mirror mode adds a
line to a denial reason when it is false.

## 4. A node read## 4. A node read

```bash
curl -s -H "OTCSTicket: $TICKET" \
  "$CS/api/v2/nodes/2000?fields=properties&fields=versions.element(0)" | head -c 800
```

Expect `results.data.properties` with `id`, `name`, `type`, `parent_id`,
`container`, `modify_date`, `create_date`, `owner`, and - for a document - a
`versions` block carrying `version_number`, `file_name`, `file_size`,
`mime_type`.

Two things are deliberately **not** expected in the properties: `size` and
`mime_type`. They are version facts in 26.4, which is why the connector asks for
the latest version. If your build does return them in the properties, that is
harmless: the client reads whichever is present.

If your build rejects `versions.element(0)` with a 400, drop that parameter from
`get_node_payload` in `content_server_mcp/client.py`; nodes then report no size
or mime type, and nothing else changes.

## 5. Children and paging

```bash
curl -s -H "OTCSTicket: $TICKET" \
  "$CS/api/v2/nodes/2000/nodes?page=1&limit=5&fields=properties&show_hidden=true" | head -c 800
```

Two things to confirm here, and the first one decides how a folder listing is
read:

1. **Which envelope?** The specification declares a single `results.data` object
   for this call; OpenText's own client library (pyxecm) shows two children as
   `results[].data.properties`. The client accepts both, but a folder with two
   children returning one object would mean something else is going on. Check a
   folder with **zero**, **one** and **two or more** children, and `page=2` with
   `limit=1`.
2. **Does `show_hidden=true` add the hidden objects?** The sync engine sends it on
   every listing, because a child that is absent from a listing is what the mirror
   checks for deletion. If your build ignores the parameter, hidden nodes will show
   up as "missing" and then as unverified (not deleted) in `cs_sync_now`.

Paging lives in `collection.paging` (`total_count`, `page_total`, `range_min`,
`range_max`). If it is absent, the connector falls back to "the page came back
full", which `SearchPage.has_more` shows for what it is.

## 6. Search

```bash
curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where=policy" -d "limit=3" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where=(policy OR retention) AND OTLocation:2000" -d "limit=3" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where={OTModifyDate:(QLRANGE \"20260101 ~ 20261231\")}" -d "limit=3" | head -c 800
```

Three things to confirm, in order of how much depends on them:

1. **The form-encoded POST works** (not JSON) - the specification documents an
   `application/x-www-form-urlencoded` body; `GET /v2/search` still exists but is
   the one operation 26.4 marks deprecated.
2. **Free text inside `where`, grouped, with `OTLocation`** scopes correctly.
   There is no `query` parameter and no `regions` parameter in the 26.4 contract;
   `select` is a list of region names and the connector sends it as a repeated
   form field. Check that `(a OR b) AND OTLocation:<id>` returns fewer hits than
   `a OR b` alone - if the grouping is ignored, every search with a folder scope
   would quietly return repository-wide hits.
3. **The modified-date clause filters at all** - **the delta sync depends on
   this, and it is the one clause no 26.4 document shows.** The default is
   `{OTModifyDate:(QLRANGE "YYYYMMDD ~ YYYYMMDD")}`, following OpenText's LQL
   material rather than the REST specification. Try it as written; if your build
   wants another form (`OTModifiedDate`, an open bound, ISO timestamps), set
   `CSM_SYNC_DELTA_WHERE` to what works and note it here. An error or an empty
   answer does not corrupt the mirror: the pass records the failure and keeps its
   cursor.

If (2) or (3) misbehave, everything except the affected tool still works, and the
fix is in `lql_where()` in `client.py` (or in `CSM_SYNC_DELTA_WHERE` for the
delta window).

## 7. Versions and renditions

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/versions?order=asc&page=1&limit=100" | head -c 800
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/versions/2/renditions" | head -c 600
curl -s -H "OTCSTicket: $TICKET" \
  "$CS/api/v2/nodes/3001/versions/2/renditions/content?rendition_type=pdf" \
  -o /tmp/r.pdf -D - | head -5
```

Versions come back as `results[].data.versions` with paging under
`collection[0].paging[0]` carrying `limit`, `page` and `page_total` - **not**
`total_count`; the connector follows `page_total` for up to 100 pages. Confirm
that a node with more versions than `limit` actually returns the next page, since
`page_total` is the only signal there is.

**Needs a live check: which rendition envelope your build uses.** The schema says
top-level `data[]`; the operation text says `results.data` is a list when
unfiltered and a single object when `rendition_type` filters it. All three are
read and the shape is logged at debug level. The content call **requires**
`rendition_type` - a call without it is a 400 by specification.

Check the content type header is what the allowlist expects
(`application/pdf`), and that the file is a real PDF. If your renditions come back
as `application/octet-stream`, add that to `CSM_RENDITION_MIME_ALLOWLIST`.

**No factory-default rendition list is published**, so list the types your build
stores before asking for one - and check what an absent type answers, because the
specification documents a generic 500 and no 404:

```bash
curl -s -H "OTCSTicket: $TICKET" -o /dev/null -w '%{http_code}\n' \
  "$CS/api/v2/nodes/3001/versions/2/renditions/content?rendition_type=docx"
```

`500` is the documented answer, and the connector reports it as
`rendition_missing` rather than as an outage. If your build sends `404` instead,
the connector's `not_found` is what an agent sees: note it here, because the two
lead an agent to different next steps.

## 8. Permissions

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/permissions?page=1&limit=100" | head -c 600
```

Expect `results[].data.permissions[]` of the form
`{"permissions": "see,see_contents", "right_id": 12, "type": "owner"}`.

**Confirmed from the specification:** the envelope, the comma separated
`permissions` string, the integer `right_id`, and the full `type` enum - `owner`,
`group`, `public`, `custom`. The connector keeps all four values as sent and
matches on `right_id`, so it does not depend on the enum.

**Needs a live check:** whether the call pages (it takes `page` and `limit` but
publishes no paging block, so the client reads until a short page), and whether
your build returns more than 100 entries for a node with a large ACL.

Note that no member name is returned. That is why mirror mode needs ids:

```bash
export CSM_IDENTITY_USER=alice
export CSM_IDENTITY_ID=<alice's member id>
export CSM_IDENTITY_GROUP_IDS=<comma separated group ids>
```

**Not used on purpose:** `GET /api/v2/members/{id}/permissions/dynamic` lists a
member's dynamic roles. It takes no node id, so it is not an access check for a
node, and the connector does not evaluate it. If your deployment relies on dynamic
roles for access, mirror mode is the wrong mode for it - use passthrough, where
Content Server itself decides.

## 9. Audit (optional)

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/audit?limit=5" | head -c 400
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/audit?where_audit_date_start=2026-01-01&limit=5" | head -c 400
```

Expect `results.data.audit[]` with `audit_date`, `event_type` (an integer),
`user_id`, `target_user_id` and `audit_name`. `404` or `403` is normal - auditing
is often off. `cs_audit` reports it as `capability_unsupported`, and nothing else
depends on it.

Two things the specification settles, so check them only if your build disagrees:
`id` in a row is **the node the record belongs to**, not an event id, and the
date filters are `format: date` (`YYYY-MM-DD`), not timestamps.

**Needs a live check:** the integer `event_type` values, since the specification
does not publish the enum. The connector passes them through as integers rather
than guessing names. The OpenText *System Administration Guide* (CE 26.1, §18.1,
Table 18-1) does map names to IDs - 1 create, 2 delete, 4 copy, 5 rename, 9
permissions changed, 11 version added, 12 version deleted, 16 rendition created,
17 rendition deleted - and the connector offers those as labels when a caller
passes `include_labels: true`. Check that the numbers your build sends match that
table before relying on a label; the integer is always the answer that counts.

## 10. The connector itself

```bash
export CSM_BASE_URL=$CS CSM_USERNAME=$USER CSM_PASSWORD=$PASS
export CSM_DB_PATH=/tmp/mirror.db CSM_SYNC_ROOTS=2000

content-server-mcp doctor        # config + identity, secrets redacted
content-server-mcp sync --mode full
content-server-mcp health
content-server-mcp search policy
content-server-mcp search policy --local
```

`doctor` should print `"ok": true` and the upstream identity. `sync` should
report `"complete": true` with a plausible `scanned` count. `health` should exit
0.

If `sync` reports `complete: false`, read `errors` in the output: it names the
node and the error code.

## 11. Permissions, deliberately

If you plan to use mirror mode, prove it on one restricted folder:

```bash
# as a service account that can see everything
export CSM_PERMISSION_MODE=mirror CSM_IDENTITY_USER=<a real, restricted user>
export CSM_IDENTITY_ID=<that user's member id>          # required on 26.4
export CSM_IDENTITY_GROUPS='<their groups, comma separated>'
export CSM_IDENTITY_GROUP_IDS='<those groups' member ids, comma separated>'
content-server-mcp sync --mode full
content-server-mcp search '' --local      # must NOT list what they cannot see
```

The member id is not optional on 26.4: an ACL entry is `right_id` plus rights, so
a mirror configured by name only matches nothing and fails closed (every gate
denies). If you do not know the ids, `GET /api/v2/members?name=<user>` (member
search) will show them, or ask your administrator.

Then confirm the reverse: a node you know they *can* see is present. If both hold,
mirror mode is behaving on your data.

## What to send back

If a step fails, the useful report is: Content Server release, the `curl` you
ran, the status and the first ~200 characters of the body. That is enough to fix
the endpoint map or the parser without guessing.
