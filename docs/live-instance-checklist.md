# Live instance checklist

This connector has only ever run against its own simulator. Before pointing it at
a real Content Server, walk this list in order. Each step is one `curl`; each
failure points at one line to change. Budget 30-45 minutes for a first pass, and
use a non-production instance with a couple of documents if you can.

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

`405` (method not allowed) means the path is right and the endpoint exists.
`404` means the context path is wrong - try `/otcs/cs.exe`, `/cs.exe`,
`/otcs/llisapi.dll`, or whatever your administrator uses. This is the most common
setup mistake, which is why `CSM_BASE_URL` refuses a value ending in `/api`.

## 2. Authentication

```bash
TICKET=$(curl -s -X POST "$CS/api/v1/auth" \
  -d "username=$USER" -d "password=$PASS" | sed -n 's/.*"ticket":"\([^"]*\)".*/\1/p')
echo "${TICKET:0:12}..."
```

Non-empty means `CSM_AUTH_MODE=ticket` will work. If your site uses OTDS, the
same call goes to `/otdsws/v1/authentication/credentials` and the header becomes
`OTDSTicket` - use `CSM_AUTH_MODE=otds_ticket`. If a proxy insists on Basic, use
`CSM_AUTH_MODE=basic`.

## 3. Identity

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/me?fields=properties" | head -c 400
```

- A node-like object → good, mirror mode can resolve groups automatically when
  the identity is the authenticated user.
- `404` → this release does not expose `/api/v2/me`. The connector reports
  `capability_unsupported` and you must set `CSM_IDENTITY_USER` (and
  `CSM_IDENTITY_GROUPS`) for mirror mode. Passthrough mode is unaffected.

## 4. A node read, with permissions

```bash
curl -s -H "OTCSTicket: $TICKET" \
  "$CS/api/v2/nodes/2000?fields=properties&fields=permissions" | head -c 800
```

Check that the properties block contains the field names the connector reads
(`id`, `name`, `type`, `subtype`, `parent_id`, `mime_type`, `size`,
`modify_date`, `owner`, `container`). If yours differ, extend the candidate key
lists at the top of `content_server_mcp/client.py` - that is the whole fix.

Also check the shape of `permissions`: the connector accepts entries with
`name`/`owner`/`grantee` and rights as strings or as objects with a `name`.

## 5. Children and paging

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/2000/nodes?page=1&limit=5&fields=properties" | head -c 800
```

The connector reads `results.collection` (v2) or `results.data` (v1) and looks
for a `links` entry with `rel: "next"`; it falls back to `total` and to
"a full page means there is more". Confirm at least one of those is present.

## 6. Search

```bash
curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "query=policy" -d "limit=3" -d "fields=properties" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where={OTName:policy*}" -d "limit=3" | head -c 800

curl -s -X POST -H "OTCSTicket: $TICKET" "$CS/api/v2/search" \
  -d "where={OTModifiedDate:2026-01-01T00:00:00..}" -d "regions={OTDataID:2000}" -d "limit=3" | head -c 800
```

Three things to confirm:

1. the form-encoded POST works (not JSON);
2. `where={OTModifiedDate:...}` filters by modified date - **the delta sync
   depends on this syntax**;
3. `regions={OTDataID:<id>}` scopes to a folder - **`cs_search parent_id`
   depends on this**.

If (2) or (3) is wrong on your release, everything else still works; only delta
sync and folder-scoped search are affected. Send a correction: it is a two-line
change in `client.py`.

## 7. Versions and renditions

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/versions" | head -c 600
curl -s -H "OTCSTicket: $TICKET" \
  "$CS/api/v2/nodes/3001/versions/2/renditions/content?rendition_type=pdf" \
  -o /tmp/r.pdf -D - | head -5
```

Check the content type header is what the allowlist expects
(`application/pdf`), and that the file is a real PDF. If your renditions come back
as `application/octet-stream`, add that to `CSM_RENDITION_MIME_ALLOWLIST`.

## 8. Audit (optional)

```bash
curl -s -H "OTCSTicket: $TICKET" "$CS/api/v2/nodes/3001/audit?limit=5" | head -c 400
```

`404` or `403` is normal - auditing is often off. `cs_audit` reports it as
`capability_unsupported`, and nothing else depends on it.

## 9. The connector itself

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

## 10. Permissions, deliberately

If you plan to use mirror mode, prove it on one restricted folder:

```bash
# as a service account that can see everything
export CSM_PERMISSION_MODE=mirror CSM_IDENTITY_USER=<a real, restricted user>
export CSM_IDENTITY_GROUPS='<their groups, comma separated>'
content-server-mcp sync --mode full
content-server-mcp search '' --local      # must NOT list what they cannot see
```

Then confirm the reverse: a node you know they *can* see is present. If both hold,
mirror mode is behaving on your data.

## What to send back

If a step fails, the useful report is: Content Server release, the `curl` you
ran, the status and the first ~200 characters of the body. That is enough to fix
the endpoint map or the parser without guessing.
