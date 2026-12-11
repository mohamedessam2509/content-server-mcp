# Content Server 26.4 spec verification

Checked against OpenText's published **Content Server Rest API**, spec version
**2.1.0**, OpenAPI 3.0.3:
[Content Server 26.4 API reference](https://developer.opentext.com/ce/products/content-management/apis/content-server-26-4-0).
The YAML was retrieved from the reference page's rendered API asset (item ID
`fe0adb87-bbe0-4623-9fee-d31bf67b1e5e`, `application/yaml`; 30,780 lines).
References below are its line numbers and identify the schema or operation
examined. A schema describes the published
contract; it does not prove the bytes returned by a deployed server. No live 26.4
instance was available for this check.

## Second pass: the administration and installation guides

The REST document does not answer everything a connector needs, so a second pass
covered the CE administration, search-administration and installation material.
The findings are in the table below with their section and page references, and
they carry a different status from the YAML rows, because the two kinds of source
are different kinds of evidence:

* **Confirmed (REST document)** - the published contract says it, at the line
  numbers given.
* **Documented elsewhere** - an OpenText guide says it, at the section and page
  given. The copies read were the ones the reviewing pass had access to (a library
  copy of the Search Administration and Installation Guides, and a hosted copy of
  the System Administration Guide); they were not re-read for this file, so treat
  section and page as the citation and the wording as reported.
* **Not in the documents verified** - nobody could show it, so the connector does
  not act as if it were true. These are listed explicitly rather than silently
  assumed.

| Source | Status | What it establishes, and what it does not |
| --- | --- | --- |
| Search Administration Guide, "Defining Search Results Counts", p. 313 (guide stamped CE 25.4, carries forward unless superseded) | **Documented elsewhere** (server-side row filtering) | An administrator configures how many extra search results Content Server checks permissions for; the guide distinguishes the rows a user can see from the unpermissioned count and documents an administrator bypass. That is permission filtering performed by the server before rows are returned. `POST /v2/search` in the YAML does not restate the rule (operation lines 24847–24850, 24969–24975) and reserves user impersonation for system administrators (lines 24903–24908). For a connector, the identity it authenticates as therefore decides what search can return: mirror mode's service account sees everything it can see, and the connector's own gate is the protection. |
| System Administration Guide CE 26.1, §18.1, Table 18-1 "Auditable Events", pp. 346–366 | **Documented elsewhere** (audit IDs); **not in the documents verified** (a complete 26.4 mapping) | Event → Audit ID mapping: 0 deprecated/unregistered, 1 create, 2 delete, 4 copy, 5 rename, 9 permissions changed, 11 version added, 12 version deleted, 16 rendition created, 17 rendition deleted, plus the rest of that edition's table; the guide says it applies to later releases unless superseded and that optional modules add events. A release-specific 26.4 mapping, and any explicit statement equating every administration Audit ID with REST `event_type`, are **not in the documents verified**. The YAML keeps `event_type` an integer with no enum and retains `audit_name` (lines 3821–3835), so the connector stores the integer and offers the labels as optional advice only (`content_server_mcp/audit_labels.py`). |
| Rendition `rendition_type`; YAML lines 9369–9390 and 27029–27038; Installation Guide §7.7.10, p. 148; p. 137; Release Notes §3.1, p. 24 | **Confirmed (REST document)** that it is a string; **not in the documents verified** (a factory-default list) | `rendition_type` is a string, separate from the file extension and MIME type. No factory-default list of rendition types is published anywhere verified. The installation guide gives PDF as an example, not as a rendition every document has. Generating a PDF rendition needs a configured rendition engine (p. 137 recommends Intelligent Viewing, or Blazon on premises; the release notes say Blazon needs a dedicated key, §3.1 p. 24), and that is distinct from downloading a rendition that already exists. A blanket extra-license requirement for every PDF workflow, or for retrieving an existing PDF, is **not in the documents verified**. The connector therefore uses the type the rendition list returned and never defaults to `pdf`. |
| Rendition content GET failure status; YAML lines 27269–27303 | **Confirmed (REST document)**: generic 500, no 404 | The operation documents a generic 500 ("Unable to get node rendition") and no 404 for a rendition that is not there. A distinct status or body guaranteed specifically for an absent rendition is **not in the documents verified**, so the connector reads a 500 on that path as `rendition_missing` (a 502/503/504 stays an outage). |
| Permission entry types, YAML lines 5696–5712; See vs See Contents, System Administration Guide §2.3, pp. 16–17 | **Confirmed (REST document)** for the four types; **documented elsewhere** for the right definitions; **not in the documents verified** for the rest | The YAML enumerates exactly `owner` (Owner Access), `group` (Owner Group Access), `public` (Public Access) and `custom` (Assigned Access for a named user or group). The administration guide defines See as seeing the item's name and See Contents as opening or downloading the item, which is the product-level basis for requiring `see_contents` on every path that returns bytes. The effective-rights rule when those entries overlap on one node, including precedence or exceptions, is **not in the documents verified** (the guide's ACL-combination example is a database maintenance operation, not a runtime authorization rule), and neither is an exact minimum right for every field `GET /v2/nodes/{id}` returns or an endpoint-level permission declaration for the rendition content GET (YAML lines 18989–19060, 27269–27303). |
| REST setup: Installation Guide pp. 11, 13, 38–43, 70, 75–76; p. 50; YAML lines 103–111, 12148–12177 | **Confirmed (REST document + guide)** | REST is a Content Server interface served through the configured IIS or application-server endpoint. A separate REST module, enable switch or dedicated API port is **not in the documents verified**. Use the site's HTTP(S) listener: typically 80/443 or its configured port - 2099 is the Content Server service port, not the HTTP API port (p. 50). The default IIS alias is `OTCS`, so the usual base is `https://<host>/OTCS/cs.exe/api`; the guide shows `/otcs/cs` as a Linux/Tomcat example (append `/api`) and `livelink` as the Linux installer's default CGI alias (p. 70), so no single context path may be hard-coded. Authentication is `POST /api/v1/auth` for an `OTCSTicket` (YAML lines 103–111, 12148–12177); the Implementation Notes (Overview → Authentication) document OTDS as an alternative, an OTDS ticket is not mandatory, and the YAML declares no `OTDSTicket` header scheme. The installer's IIS Anonymous Authentication instruction (p. 41) is about System Center Manager connectivity at the web-server layer and does not make REST calls unauthenticated. |

## Findings

| REST surface / schema or lines | Status | What the document establishes, and what it does not |
| --- | --- | --- |
| `POST /v2/search`, operation lines 24861–24863; search fields around lines 7612–7619, 7655–7662 and 7956–7968 | **Undefined** (modified-date predicate) | The operation defines `where` as a string and gives `test or OTSubType: 189` as its example. The referenced search metadata includes `OTObjectDate` for sorting/response metadata, but does not define it as a modified-date predicate. The “Modified Date” facet is documented under the separate `GET /v2/facets/{id}` operation (lines 13849–13881), which does not define a `where` expression for search. The reviewed YAML audit found no modified-date search region or date-range / “modified since” expression. Therefore the connector's delta clause is an **assumption**, not a REST-spec guarantee; keep it configurable with `CSM_SYNC_DELTA_WHERE` and validate it against a live server. |
| `GET /v2/members/memberof`, parameters and response lines 16689–16727; `members_V2ResponseGroupsSearch` | **Confirmed** (page inputs, no published paging block) | The operation exposes integer `page` and `limit` query parameters. Its response references `members_V2ResponseGroupsSearch` (lines 3189–3209), whose root schema has `results[]` and `links.data.self`, but no paging block, next-page link, or total count. The YAML does not specify a default page size or promise that one response contains every group. The connector stops the walk when a page is short; that stop condition is client policy, not documented server behavior, and does not prove completeness on a live instance. |
| `GET /v2/nodes/{id}/versions/{version_number}/renditions`, operation lines 27088–27093 and 27138–27143; `versions_V2ResultRenditions` lines 9274–9294 | **Confirmed conflict within the document; wire shape undefined** | The operation's 200 response references `versions_V2ResultRenditions` directly. That schema declares a root object with `data` as an array of `versions_RenditionInfo` (lines 9274–9281). The prose instead describes `results.data` as an array when unfiltered and an object when `rendition_type` is supplied. `versions_V2ResponseRenditions` (lines 9282–9294), which has `results[]` and `links[]`, is a different schema and is not the operation's referenced 200 schema. Do not present either description as a verified live response. |
| `GET /v2/nodes/{id}/nodes`, operation ID `getSubnodes2`, response lines 20231–20235 and 20327–20332; `nodes_BrowseResult2` lines 3895–3905, referenced node schemas lines 4719–4755, 4787–4962, 5198–5203 and 5229–5236 | **Confirmed** (schema declares one `results.data` object); **client example differs; wire shape undefined** | The referenced `nodes_BrowseResult2` declares `results` as one object referencing `nodes_V2Result`; `nodes_V2Result.data` is one `nodes_V2Data` object. `nodes_V2Data` declares `columns` as an array and `properties` as one object. The response also declares `collection` (including paging) and `links`. OpenText pyxecm usage iterates `response["results"]`, which differs from the schema's single-object declaration. Neither the schema nor client example verifies a live 26.4 response. Keep parsing defensive and confirm against a live folder with zero, one and multiple children. The similarly named v1 `getSubnodes` operation uses a different schema (`nodes_BrowseResult`, lines 20126–20130 and 20209–20214); do not conflate it with `getSubnodes2`. |
| Audit row `event_type`, schema lines 3821–3823; audit filter `where_type`, lines 19576–19580 | **Confirmed** (integer type); **undefined** (enum meanings) | `event_type` is an integer with no OpenAPI enum. The `where_type` filter is also an integer without an enum. The document gives no mapping from values to event names; pass values through rather than assigning guessed meanings. The administration guide's table (see the second pass above) supplies advisory labels, not a 26.4 enum. |
| `GET /v1/auth`, `GetCurrentUserInfo` response lines 11345 onward | **Confirmed** (no nested `properties` field); **wire shape undefined** | The operation's 200 response references `auth_UserInfo`; that schema declares a `data` object referring to `auth_Data`, whose fields include `id`, `name` and `display_name`. There is no nested `properties` field in that identity response schema. This confirms the absence of a `data.properties` wrapper, but the actual wire response still needs a live-instance check. |

## Wire shapes still requiring a live 26.4 instance

- The accepted LQL region and exact expression for an incremental modified-date
  window, and whether it filters as intended.
- Whether `memberof` pages as requested, and how a complete group list can be
  recognized without a documented paging block.
- The actual rendition-list envelope for an unfiltered request and for a request
  with `rendition_type`.
- Which `rendition_type` values a given deployment actually stores, since no
  factory-default list is published.
- Whether a 500 on the rendition content path is the only "no such rendition"
  signal a deployed server sends, and whether any build sends a 404 there after
  all.
- The actual v2 subnode response for zero, one and multiple children, and which
  of the conflicting schema/client envelopes the server uses.
- The identity response's top-level keys and available field names.
- Whether a site's search configuration (the permission-checked result count)
  changes what a given identity sees in practice, and what the administrator
  bypass is set to.
- A release-specific 26.4 audit ID mapping beyond the administration guide's
  table, and confirmation that the REST `event_type` values are those IDs.
- The effective-rights rule when several ACL entries apply to one identity on one
  node.

## Additional comparison source

OpenText's pyxecm usage example iterates over `nodes["results"]` and reads each
item's `data.properties`: [OpenText pyxecm on GitHub](https://github.com/opentext/pyxecm).
It demonstrates the client's expected usage, not a substitute for the 26.4 OpenAPI
contract or a live response.
