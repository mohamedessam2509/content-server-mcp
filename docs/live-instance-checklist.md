# Live instance checklist

This connector targets **OpenText Content Server 26.4**. Its endpoint map,
payload shapes and field names were checked against the published 26.4 REST API
specification ("Content Server Rest API" 2.1.0, OAS 3.0) and the Content Server
REST API Implementation Notes, and the built-in simulator answers in exactly
those shapes. What has **not** happened is a single request against a real
Content Server: that is what this list is for.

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
argument). **Needs a live check:** whether your deployment also requires a
`domain`.

## 3. Identity and groups

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v1/auth?fields=properties" | head -c 400
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/members/memberof" | head -c 400
```

26.4 has no `/api/v2/me`; identity is `GET /api/v1/auth`, which returns the
member object under `data` (`id`, `name`, `display_name`, privileges). The groups
come from `GET /api/v2/members/memberof`, a `results[]` array of member objects.

- Both answer → good, `cs_whoami` shows the identity and the group ids.
- `memberof` is `403` → the connector keeps the identity, reports
  `groups_error`, and mirror mode needs `CSM_IDENTITY_GROUPS` /
  `CSM_IDENTITY_GROUP_IDS` set by hand.

**Needs a live check:** whether `fields=properties` is accepted on
`GET /api/v1/auth` on your build; the connector sends it, and the call is
documented to accept `fields`.

## 4. A node read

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
  "$CS/api/v2/nodes/2000/nodes?page=1&limit=5&fields=properties" | head -c 800
```

The specification shows this call's items under `results` (an array of
`{"data": {"properties": ...}}`) with `collection.paging` carrying `total_count`
and `page_total` - the same envelope as search. The published schema for this one
call shows a single `results.data` object instead, which reads like a
schema-generation artifact; the client accepts **both**, and prefers the array.
Confirm which your build sends: it is the difference between a folder listing and
an empty folder, and `tests/test_client.py` covers both shapes.

## 6. Search

```bash
curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where=policy" -d "limit=3" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where={OTName:policy*}" -d "limit=3" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where={OTModifiedDate:2026-01-01T00:00:00..}" -d "limit=3" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where=policy AND OTLocation:2000" -d "limit=3" | head -c 800
```

Four things to confirm, in order of how much depends on them:

1. **the form-encoded POST works** (not JSON) - the specification documents a
   `application/x-www-form-urlencoded` body; `GET /v2/search` still exists but is
   marked deprecated in 26.4.
2. **free text inside `where`** returns full-text matches - this is how
   `cs_search query=` is sent now. There is no `query` parameter in the 26.4
   contract; sending one is what this connector used to do.
3. **`OTLocation:<id>` scopes to a folder** - this is how `cs_search parent_id=`
   is sent now, in place of the undocumented `regions={OTDataID:...}` form.
4. **`{OTModifiedDate:<from>..}` filters by modified date** - **the delta sync
   depends on this**. It is the one clause here that OpenText's specification
   does not show; it comes from their forums. If it does not filter on your
   release, delta sync still runs but re-reads everything (the full walk), which
   `cs_sync_status` reports honestly.

If (2), (3) or (4) misbehave, everything except the affected tool still works,
and the fix is in `lql_where()` in `client.py`.

## 7. Versions and renditions

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/versions?order=asc&page=1&limit=100" | head -c 800
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/versions/2/renditions" | head -c 600
curl -s -H "OTCSTicket: $TICKET" \
  "$CS/api/v2/nodes/3001/versions/2/renditions/content?rendition_type=pdf" \
  -o /tmp/r.pdf -D - | head -5
```

Versions come back as `results[].data.versions` with paging under
`collection[0].paging[0]`; the connector follows `page_total` for up to 100
pages. Renditions are listed directly under `data[]`, and the content call
**requires** `rendition_type` - a call without it is a 400 by specification.

Check the content type header is what the allowlist expects
(`application/pdf`), and that the file is a real PDF. If your renditions come back
as `application/octet-stream`, add that to `CSM_RENDITION_MIME_ALLOWLIST`.

## 8. Permissions

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/permissions" | head -c 600
```

Expect `results.data.permissions[]` of the form
`{"permissions": "see,see_contents", "right_id": 12, "type": "owner"}`.

**Confirmed from the specification:** the envelope, the `permissions` string, the
`right_id` and the presence of `type` (only the value `owner` appears in the
published example). **Needs a live check:** which `type` values your build uses
for a group entry, a public entry and an assigned user entry. The connector maps
`owner` and `user` to a user, `group` to a group and `public` to public; anything
else is kept as-is and matched by `right_id`, which is type-independent.

Note that no member name is returned. That is why mirror mode needs ids:

## 9. Audit (optional)

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/audit?limit=5" | head -c 400
```

Expect `results.data.audit[]` with `audit_date`, `event_type` (an integer),
`user_id` and `audit_name`. `404` or `403` is normal - auditing is often off.
`cs_audit` reports it as `capability_unsupported`, and nothing else depends on it.

**Needs a live check:** the integer `event_type` values, since the specification
does not publish the enum. The connector passes them through as numbers rather
than guessing names.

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
