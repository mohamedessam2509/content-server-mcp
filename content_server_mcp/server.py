"""The MCP server: tool and resource surface over :class:`ConnectorService`.

Design notes that matter to a client author:

* **Every tool returns a dict with ``ok``.** A failure is
  ``{"ok": false, "error": {"code": ..., "message": ..., "hint": ..., "retryable": ...}}``
  rather than a protocol error, so an agent can decide whether to retry, ask the
  user, or report a permission problem - three very different next steps that
  would otherwise all look like "the tool failed".
* **Read-only.** There is no upload, move, delete or permission-write tool.
  Adding one would mean an agent can change a records repository, which needs a
  different authority model than this connector has.
* **Search has two doors.** ``cs_search`` asks Content Server live;
  ``cs_local_search`` asks the mirror and is fast but only as fresh as the last
  sync. Every local answer carries ``mirror_lag_seconds`` so an agent can say how
  stale it might be.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse

from . import __version__
from .caller import CallerIdentityMiddleware
from .errors import ConnectorError
from .service import ConnectorService

logger = logging.getLogger(__name__)

INSTRUCTIONS = """\
Read-only access to an OpenText Content Server repository.

Typical flow: cs_search (or cs_local_search for a fast, possibly stale answer),
then cs_get_node for metadata, cs_list_versions for history and
cs_list_renditions followed by cs_fetch_rendition for a readable file of a
document.

Search rows are filtered by Content Server itself, using the permissions of the
identity the connector authenticates as. In mirror mode that identity is a
service account that can read the mirrored subtree, so search returns everything
that account can see and the connector's own permission gate is what removes
what the mirrored identity may not see.

Access is enforced upstream and, when the connector runs in mirror mode, also
locally. A node the acting identity may not see comes back as permission_denied
with none of its metadata; in a search it is silently left out, and the count of
what was filtered is reported as filtered_out. Opening or downloading anything -
cs_list_renditions, cs_fetch_rendition - needs see_contents, not see.

A document need not have a PDF rendition, and rendition_type is whatever the
rendition list reports. A missing rendition comes back as rendition_missing.

Check cs_health before reporting "nothing found": a degraded or down connector
cannot be trusted to answer that question.

By default this server acts as one process identity: every session it accepts is
that same identity with the same Content Server credential, and in mirror mode the
same mirrored principal. It is built for a single trusted caller (a private stdio
session); do not expose it to several callers over a shared HTTP listener. See
"Honest limits" in the README.

With CSM_PER_CALLER_IDENTITY=true the caller supplies its own Content Server
ticket in the OTCSTicket header on each request, and every upstream call made
while handling that request uses it. A request without a ticket is refused with
caller_identity_required - there is no fallback to the process credential.
"""


def _safe(
    service: ConnectorService, call: Callable[..., dict[str, Any]], **kwargs: Any
) -> dict[str, Any]:
    """Run one tool call under the operation's deadline, and return failures as values.

    The deadline is per tool call, not per HTTP attempt: retries, page walks and ACL
    refreshes inside one call share it, so a call cannot take the product of all of
    them. A call that runs out of time comes back as ``upstream_timeout`` with what
    completed rather than as a hang.
    """
    try:
        with service.operation():
            return call(**kwargs)
    except ConnectorError as exc:
        logger.info("tool call failed: %s: %s", exc.code, exc.message)
        return {"ok": False, "error": exc.to_dict()}


def build_server(service: ConnectorService) -> MCPServer:
    server: MCPServer = MCPServer(
        name="content-server",
        title="OpenText Content Server",
        version=__version__,
        instructions=INSTRUCTIONS,
        middleware=(
            [CallerIdentityMiddleware(service.settings.ticket_header)]
            if service.settings.per_caller_identity
            else None
        ),
    )

    @server.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]
    async def http_health(_request: Request) -> JSONResponse:
        """Liveness only: the process is up and serving.

        It deliberately says nothing about the mirror, the upstream or the sync
        state, because a liveness probe that fails for those reasons would restart a
        connector that is working. Readiness is ``/ready``.
        """
        return JSONResponse({"status": "ok", "live": True})

    @server.custom_route("/ready", methods=["GET"])  # type: ignore[untyped-decorator]
    async def http_ready(_request: Request) -> JSONResponse:
        """Readiness: 200 only when every health check passed, 503 otherwise.

        A probe always gets an answer it can act on. Readiness can fail before there
        is a verdict at all - per-caller identity and a probe that carried no ticket,
        for instance - and an exception escaping a custom route becomes an unhandled
        500 with a traceback, which tells an orchestrator neither what is wrong nor
        whether the process should be restarted. Both cases answer 503 with the
        reason, in the same shape a normal verdict uses.
        """
        try:
            verdict = service.readiness()
        except ConnectorError as exc:
            logger.info("readiness probe refused: %s: %s", exc.code, exc.message)
            return JSONResponse(
                {
                    "ready": False,
                    "status": "down",
                    "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "reason": f"{exc.code}: {exc.message}",
                    "error": exc.to_dict(),
                },
                status_code=503,
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("readiness probe failed")
            return JSONResponse(
                {
                    "ready": False,
                    "status": "down",
                    "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "reason": f"{type(exc).__name__}: {exc}",
                },
                status_code=503,
            )
        return JSONResponse(verdict, status_code=200 if verdict["ready"] else 503)

    # ---- search -------------------------------------------------------

    @server.tool(
        name="cs_search",
        description=(
            "Search Content Server live. Use `query` for full text and/or `where` for "
            "Content Server search syntax, for example {OTName:contract*} or "
            "{OTSubType:144}. Narrow to a folder with `parent_id` (it scopes to the "
            "folder and everything below it). Content Server filters the rows by the "
            "permissions of the identity the connector authenticates as; in mirror mode "
            "that is a service identity, and the connector's own gate is what removes "
            "what the acting identity may not see (reported as filtered_out)."
        ),
    )
    def cs_search(
        query: str | None = None,
        where: str | None = None,
        parent_id: int | None = None,
        limit: int = 25,
        page: int = 1,
    ) -> dict[str, Any]:
        return _safe(
            service,
            service.search,
            query=query,
            where=where,
            parent_id=parent_id,
            limit=limit,
            page=page,
        )

    @server.tool(
        name="cs_local_search",
        description=(
            "Search the local metadata mirror. Much faster than cs_search and works when "
            "Content Server is unreachable, but only as fresh as the last sync: the answer "
            "includes mirror_lag_seconds. Its authorization is as fresh as that too - rows "
            "are gated against the ACLs the mirror holds and refreshes on a cooldown, so a "
            "grant or revocation made upstream may not be reflected in this answer yet. "
            "Not available with per-caller identity (it answers from the connector's shared "
            "mirror, which cannot be scoped to one caller; it fails with "
            "capability_unsupported - use cs_search there). Paging by `offset` is best "
            "effort: a sync pass that changes rows between pages can repeat or skip one. "
            "When the answer says has_more, it also carries next_offset: pass that back as "
            "offset to read the rows the scan budget or the limit left behind."
        ),
    )
    def cs_local_search(query: str, limit: int = 25, offset: int = 0) -> dict[str, Any]:
        return _safe(service, service.local_search, query=query, limit=limit, offset=offset)

    # ---- nodes --------------------------------------------------------

    @server.tool(
        name="cs_get_node",
        description=(
            "Metadata for one node: name, type, owner, size, mime type, modified date. "
            "Size and mime type come from the latest version."
        ),
    )
    def cs_get_node(node_id: int) -> dict[str, Any]:
        return _safe(service, service.get_node, node_id=node_id)

    @server.tool(
        name="cs_list_children",
        description="List the children of a folder or other container, one page at a time.",
    )
    def cs_list_children(node_id: int, page: int = 1, limit: int = 100) -> dict[str, Any]:
        return _safe(service, service.list_children, node_id=node_id, page=page, limit=limit)

    @server.tool(
        name="cs_list_versions",
        description=(
            "Version history of a document, oldest first. `latest` is reported only when "
            "the listing is complete (`versions_complete: true`): a listing that stopped at "
            "a page limit, contradicted its own paging, or lost a record ends with an older "
            "version, so its last entry is not the newest one and `versions_note` says why."
        ),
    )
    def cs_list_versions(node_id: int) -> dict[str, Any]:
        return _safe(service, service.list_versions, node_id=node_id)

    @server.tool(
        name="cs_list_renditions",
        description=(
            "Rendition types available for a document version, as the server reports "
            "them (there is no published list of defaults, and a document need not have "
            "a pdf). Requires see_contents. Omit `version` for the latest. Pass one of the "
            "returned `rendition_type` values to cs_fetch_rendition."
        ),
    )
    def cs_list_renditions(node_id: int, version: int | None = None) -> dict[str, Any]:
        return _safe(service, service.list_renditions, node_id=node_id, version=version)

    @server.tool(
        name="cs_fetch_rendition",
        description=(
            "Download one rendition to the connector's cache and return the file path, "
            "mime type, size and sha256. The path is on the host running this connector, "
            "not on the client's machine - `path_scope` says so in the answer - so a client "
            "on another host cannot open it directly. Requires see_contents, not see. Pass a "
            "`rendition_type` from cs_list_renditions; omit it to use the first type that "
            "list returns (reported as rendition_type_source). Subject to the configured "
            "byte limit and mime allowlist (an exact match, and a download with no "
            "Content-Type is refused). A version without that rendition comes back as "
            "rendition_missing only when the rendition list confirms the type is absent; "
            "an upstream 500 that the list contradicts stays an upstream error. Omit "
            "`version` for the latest."
        ),
    )
    def cs_fetch_rendition(
        node_id: int, rendition_type: str | None = None, version: int | None = None
    ) -> dict[str, Any]:
        return _safe(
            service,
            service.fetch_rendition,
            node_id=node_id,
            rendition_type=rendition_type,
            version=version,
        )

    @server.tool(
        name="cs_permissions",
        description=(
            "The ACL entries that apply to the acting identity on a node, plus where they "
            "came from and when they were read. `effective_rights` is a locally computed "
            "list in mirror mode only; with passthrough it is null, because Content Server "
            "decides and a local evaluation would be a guess - the `note` says so. Use it to "
            "explain why something is or is not visible."
        ),
    )
    def cs_permissions(node_id: int) -> dict[str, Any]:
        return _safe(service, service.permissions, node_id=node_id)

    @server.tool(
        name="cs_audit",
        description=(
            "Audit trail for one node (adds, version adds, updates, deletes). Requires "
            "auditing to be enabled on the server. `since` and `until` are dates "
            "(YYYY-MM-DD): Content Server filters audit by date, so a time of day is "
            "truncated and the window is whole days (`date_filter_precision` says so). The "
            "call is paged: `page` and `limit` choose the page, `audit_complete` says "
            "whether `events[]` is the whole trail for the window, and `has_more` / "
            "`next_page` / `audit_note` say what is missing and where it is. `event_type` "
            "is the integer Content Server sent; set `include_labels` for an advisory "
            "`event_type_label` on the codes the OpenText administration guide names "
            "(unlisted codes keep the integer and get no label)."
        ),
    )
    def cs_audit(
        node_id: int,
        since: str | None = None,
        until: str | None = None,
        page: int = 1,
        limit: int = 100,
        include_labels: bool = False,
    ) -> dict[str, Any]:
        return _safe(
            service,
            service.audit,
            node_id=node_id,
            since=since,
            until=until,
            page=page,
            limit=limit,
            include_labels=include_labels,
        )

    # ---- connector state ----------------------------------------------

    @server.tool(
        name="cs_whoami",
        description="Which identity and permission mode the connector is acting with.",
    )
    def cs_whoami() -> dict[str, Any]:
        return _safe(service, service.whoami)

    @server.tool(
        name="cs_health",
        description=(
            "Connector health: upstream reachability, authentication, mirror lag, mirror "
            "content and upstream error rate. `status` is ok, degraded or down. Call this "
            "before telling anyone that the repository has nothing on a topic."
        ),
    )
    def cs_health(deep: bool = False) -> dict[str, Any]:
        return _safe(service, service.health_check, deep=deep)

    @server.tool(
        name="cs_sync_status",
        description="Mirror freshness: node counts, cursor age, lag, last pass and last error.",
    )
    def cs_sync_status() -> dict[str, Any]:
        return _safe(service, service.sync_status)

    @server.tool(
        name="cs_sync_now",
        description=(
            "Run one sync pass now: mode incremental or full (any other value is refused "
            "with invalid_request, rather than silently run as a delta). Incremental re-reads "
            "a bounded modified-date window per configured root and re-checks the containers "
            "it touched, so it can tombstone children that disappeared; full walks the whole "
            "tree and propagates deletions when the walk completes. max_seconds is a soft "
            "budget - the pass stops at the next page boundary - it must be a finite number "
            "between 0 and 3600, and 0 disables it."
        ),
    )
    def cs_sync_now(mode: str = "incremental", max_seconds: float = 60.0) -> dict[str, Any]:
        return _safe(service, service.sync_now, mode=mode, max_seconds=max_seconds)

    @server.tool(
        name="cs_changes",
        description=(
            "Mirror change log since a sequence number: added, updated and removed nodes. "
            "Poll with `last_seq` from the previous answer: it is the last sequence this "
            "page scanned, not the newest sequence in the log. `has_more` says whether "
            "more remain. Rows the acting identity may not see are simply absent, and a "
            "removal notice does not say whether the node was deleted or left the "
            "configured roots."
        ),
    )
    def cs_changes(since_seq: int = 0, limit: int = 100) -> dict[str, Any]:
        return _safe(service, service.changes, since_seq=since_seq, limit=limit)

    # ---- resources ----------------------------------------------------

    @server.resource(
        "cs://health",
        name="connector health",
        description="The same report cs_health returns, as a readable resource.",
        mime_type="application/json",
    )
    def health_resource() -> str:
        # The same envelope the cs_health tool returns: a resource that answered in a
        # different shape made "the resource says degraded, the tool says ok" a real
        # question, and the ok flag was the part the resource dropped.
        return json.dumps(service.health_check(), indent=2, sort_keys=True)

    @server.resource(
        "cs://sync/state",
        name="mirror sync state",
        description="Mirror counts, cursor and lag.",
        mime_type="application/json",
    )
    def sync_resource() -> str:
        return json.dumps(service.sync_status()["sync"], indent=2, sort_keys=True)

    @server.resource(
        "cs://identity",
        name="acting identity",
        description="Which identity the connector acts with and how permissions are enforced.",
        mime_type="application/json",
    )
    def identity_resource() -> str:
        return json.dumps(service.whoami(), indent=2, sort_keys=True)

    return server
