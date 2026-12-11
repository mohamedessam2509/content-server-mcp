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

## Findings

| REST surface / schema or lines | Status | What the document establishes, and what it does not |
| --- | --- | --- |
| `POST /v2/search`, operation lines 24861–24863; search fields around lines 7612–7619, 7655–7662 and 7956–7968 | **Undefined** (modified-date predicate) | The operation defines `where` as a string and gives `test or OTSubType: 189` as its example. The referenced search metadata includes `OTObjectDate` for sorting/response metadata, but does not define it as a modified-date predicate. The “Modified Date” facet is documented under the separate `GET /v2/facets/{id}` operation (lines 13849–13881), which does not define a `where` expression for search. The reviewed YAML audit found no modified-date search region or date-range / “modified since” expression. Therefore the connector's delta clause is an **assumption**, not a REST-spec guarantee; keep it configurable with `CSM_SYNC_DELTA_WHERE` and validate it against a live server. |
| `GET /v2/members/memberof`, parameters and response lines 16689–16727; `members_V2ResponseGroupsSearch` | **Confirmed** (page inputs, no published paging block) | The operation exposes integer `page` and `limit` query parameters. Its response references `members_V2ResponseGroupsSearch` (lines 3189–3209), whose root schema has `results[]` and `links.data.self`, but no paging block, next-page link, or total count. The YAML does not specify a default page size or promise that one response contains every group. The connector stops the walk when a page is short; that stop condition is client policy, not documented server behavior, and does not prove completeness on a live instance. |
| `GET /v2/nodes/{id}/versions/{version_number}/renditions`, operation lines 27088–27093 and 27138–27143; `versions_V2ResultRenditions` lines 9274–9294 | **Confirmed conflict within the document; wire shape undefined** | The operation's 200 response references `versions_V2ResultRenditions` directly. That schema declares a root object with `data` as an array of `versions_RenditionInfo` (lines 9274–9281). The prose instead describes `results.data` as an array when unfiltered and an object when `rendition_type` is supplied. `versions_V2ResponseRenditions` (lines 9282–9294), which has `results[]` and `links[]`, is a different schema and is not the operation's referenced 200 schema. Do not present either description as a verified live response. |
| `GET /v2/nodes/{id}/nodes`, operation ID `getSubnodes2`, response lines 20231–20235 and 20327–20332; `nodes_BrowseResult2` lines 3895–3905, referenced node schemas lines 4719–4755, 4787–4962, 5198–5203 and 5229–5236 | **Confirmed** (schema declares one `results.data` object); **client example differs; wire shape undefined** | The referenced `nodes_BrowseResult2` declares `results` as one object referencing `nodes_V2Result`; `nodes_V2Result.data` is one `nodes_V2Data` object. `nodes_V2Data` declares `columns` as an array and `properties` as one object. The response also declares `collection` (including paging) and `links`. OpenText pyxecm usage iterates `response["results"]`, which differs from the schema's single-object declaration. Neither the schema nor client example verifies a live 26.4 response. Keep parsing defensive and confirm against a live folder with zero, one and multiple children. The similarly named v1 `getSubnodes` operation uses a different schema (`nodes_BrowseResult`, lines 20126–20130 and 20209–20214); do not conflate it with `getSubnodes2`. |
| Audit row `event_type`, schema lines 3821–3823; audit filter `where_type`, lines 19576–19580 | **Confirmed** (integer type); **undefined** (enum meanings) | `event_type` is an integer with no OpenAPI enum. The `where_type` filter is also an integer without an enum. The document gives no mapping from values to event names; pass values through rather than assigning guessed meanings. |
| `GET /v1/auth`, `GetCurrentUserInfo` response lines 11345 onward | **Confirmed** (no nested `properties` field); **wire shape undefined** | The operation's 200 response references `auth_UserInfo`; that schema declares a `data` object referring to `auth_Data`, whose fields include `id`, `name` and `display_name`. There is no nested `properties` field in that identity response schema. This confirms the absence of a `data.properties` wrapper, but the actual wire response still needs a live-instance check. |

## Wire shapes still requiring a live 26.4 instance

- The accepted LQL region and exact expression for an incremental modified-date
  window, and whether it filters as intended.
- Whether `memberof` pages as requested, and how a complete group list can be
  recognized without a documented paging block.
- The actual rendition-list envelope for an unfiltered request and for a request
  with `rendition_type`.
- The actual v2 subnode response for zero, one and multiple children, and which
  of the conflicting schema/client envelopes the server uses.
- The identity response's top-level keys and available field names.
- The meanings of integer audit `event_type` values.

## Additional comparison source

OpenText's pyxecm usage example iterates over `nodes["results"]` and reads each
item's `data.properties`: [OpenText pyxecm on GitHub](https://github.com/opentext/pyxecm).
It demonstrates the client's expected usage, not a substitute for the 26.4 OpenAPI
contract or a live response.
