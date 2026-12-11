"""Content Server REST client: the only place that knows the wire format.

The client is deliberately small and typed. It normalizes the envelope shapes
that the Content Server 26.4 specification publishes, which are *not* the same
for every call:

* ``{"results": {"data": {"properties": {...}}}}``            - one node
* ``{"results": [{"data": {"properties": {...}}}, ...]}``    - a list (search, subnodes)
* ``{"results": [{"data": {"versions": {...}}}, ...]}``      - versions
* ``{"results": {"data": {"audit": [...]}}}``                - audit
* ``{"results": {"data": {"permissions": [...]}}}``          - node permissions
* ``{"data": [{...}, ...]}``                                  - renditions
* ``{"collection": {"paging": {"total_count": n}}}``         - paging, on most list calls

A release that answers in the older v1-style ``{"results": {"collection":
[...]}}`` shape is still read, because a connector that throws away a whole
page of results over an envelope difference is worse than one that accepts both.
Anything else is a ``ProtocolError`` with the URL and status attached, because
"the server answered something we cannot read" must not look like "there are no
documents" to an agent.

Read-only by construction: this client has no create/update/delete methods. See
``ReadOnlyViolation`` in errors.py for the reasoning.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .config import Settings
from .endpoints import (
    DEFAULT_ENDPOINTS,
    Endpoints,
    audit_path,
    children_path,
    node_path,
    node_permissions_path,
    rendition_content_path,
    version_renditions_path,
    versions_path,
)
from .errors import (
    CapabilityUnsupported,
    ConnectorError,
    NotFound,
    ProtocolError,
)
from .models import (
    AuditEvent,
    Node,
    NodeVersion,
    PermissionEntry,
    Rendition,
    RenditionFile,
    SearchPage,
)
from .transport import Transport

logger = logging.getLogger(__name__)

# Content Server returns these property names in different releases; we accept
# the whole family rather than betting on one.
_NAME_KEYS = ("name", "file_name")
_ID_KEYS = ("id", "data_id", "node_id")
_TYPE_KEYS = ("type", "type_id")
_SUBTYPE_KEYS = ("subtype", "sub_type")
_PARENT_KEYS = ("parent_id", "parentid", "parentID")
_MIME_KEYS = ("mime_type", "mimetype", "content_type")
_SIZE_KEYS = ("size", "file_size")
_MODIFIED_KEYS = ("modify_date", "modified_date", "modified", "modifyDate")
_CREATED_KEYS = ("create_date", "created_date", "created", "createDate")
_OWNER_KEYS = ("owner", "owner_user_id", "owner_name")
_DESCRIPTION_KEYS = ("description", "desc")
_VERSION_COUNT_KEYS = ("version_count", "versions_count", "num_versions")
# A version listing is followed for this many pages at most: a node with more
# than 10,000 versions is a modelling problem, not something to page through
# inside a tool call.
MAX_VERSION_PAGES = 100


def _first(payload: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
    return None


def _as_str(value: Any) -> str | None:
    """String form of a scalar the release may send as a number (ids, dates)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return str(value)


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def unwrap(payload: Any) -> dict[str, Any]:
    """Return the top-level object of a response, whatever wraps it."""
    if not isinstance(payload, dict):
        raise ProtocolError(
            "expected a JSON object from Content Server",
            details={"received": type(payload).__name__},
        )
    results = payload.get("results")
    if isinstance(results, dict):
        return results
    return payload


def _data_of(item: Any) -> dict[str, Any]:
    """The ``data`` object of one list element, or the element itself."""
    if not isinstance(item, dict):
        return {}
    data = item.get("data")
    return data if isinstance(data, dict) else item


def node_items(payload: Any) -> list[dict[str, Any]]:
    """Node payloads from a node list response.

    Covers the two shapes 26.4 uses for lists - ``results`` as an array of
    ``{"data": {...}}`` (search) and ``results.data`` as a single object
    (the schema published for ``GET /v2/nodes/{id}/nodes``) - plus the older
    ``results.collection`` array, so one odd envelope cannot silently empty a
    folder listing.
    """
    if not isinstance(payload, dict):
        return []
    items: list[dict[str, Any]] = []
    results = payload.get("results")
    if isinstance(results, list):
        items.extend(_data_of(item) for item in results)
    elif isinstance(results, dict):
        data = results.get("data")
        if isinstance(data, dict):
            items.append(data)
        elif isinstance(data, list):
            items.extend(_data_of(item) for item in data)
        nested = results.get("collection")
        if isinstance(nested, list):
            items.extend(_data_of(item) for item in nested)
    collection = payload.get("collection")
    if isinstance(collection, list):
        items.extend(_data_of(item) for item in collection)
    elif isinstance(collection, dict):
        data = collection.get("data")
        if isinstance(data, list):
            items.extend(_data_of(item) for item in data)
    if not items and isinstance(payload.get("data"), list):
        items.extend(_data_of(item) for item in payload["data"])
    return [item for item in items if item]


def block_items(payload: Any, key: str) -> list[dict[str, Any]]:
    """Records held in a named block: ``versions``, ``audit``, ``permissions``.

    26.4 puts these in different places per call, so the block is looked for in
    ``results.data.<key>`` (audit, permissions), in each ``results[]`` element's
    ``data`` (versions), and finally at the top level.
    """
    found: list[dict[str, Any]] = []

    def take(value: Any) -> None:
        if isinstance(value, dict):
            found.append(value)
        elif isinstance(value, list):
            found.extend(item for item in value if isinstance(item, dict))

    if not isinstance(payload, dict):
        return found
    results = payload.get("results")
    if isinstance(results, dict):
        data = results.get("data")
        if isinstance(data, dict):
            take(data.get(key))
    if isinstance(results, list):
        for item in results:
            data = _data_of(item)
            take(data.get(key))
    if not found:
        take(payload.get(key))
    return found


def paging_info(payload: Any) -> dict[str, int | None]:
    """``total_count`` and ``page_total`` from wherever the release put paging.

    26.4 wraps paging as ``collection.paging`` (search, subnodes) or
    ``collection[0].paging[0]`` (versions). A response with no paging block
    yields ``None`` for both rather than a made-up total.
    """

    def walk(node: Any, depth: int) -> dict[str, Any] | None:
        if depth > 5:
            return None
        if isinstance(node, dict):
            if "total_count" in node or "page_total" in node:
                return node
            for value in node.values():
                found = walk(value, depth + 1)
                if found is not None:
                    return found
        elif isinstance(node, list):
            for value in node[:3]:
                found = walk(value, depth + 1)
                if found is not None:
                    return found
        return None

    block = walk(payload, 0) or {}
    return {
        "total_count": _as_int(block.get("total_count")),
        "page_total": _as_int(block.get("page_total")),
        "limit": _as_int(block.get("limit")),
        "page": _as_int(block.get("page")),
    }


def collection(payload: Any) -> list[dict[str, Any]]:
    """Every record in a response, whichever envelope carried it."""
    items = node_items(payload)
    if items:
        return items
    for key in ("versions", "audit", "permissions"):
        block = block_items(payload, key)
        if block:
            return block
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return [item for item in payload["data"] if isinstance(item, dict)]
    return []


def single(payload: Any) -> dict[str, Any]:
    """Extract one record from a single-object response."""
    body = unwrap(payload)
    data = body.get("data")
    if isinstance(data, dict):
        nested = data.get("data")
        return nested if isinstance(nested, dict) else data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return _data_of(data[0])
    if "properties" in body:
        return body
    raise ProtocolError("response did not contain a node object", details={"keys": sorted(body)})


def properties_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the properties block of a node payload, or the payload itself."""
    props = payload.get("properties")
    return props if isinstance(props, dict) else payload


def node_from(payload: dict[str, Any]) -> Node:
    """Build a :class:`Node` from a v2 node payload (properties may be nested).

    In 26.4 the node properties carry ``id``, ``name``, ``type``, ``parent_id``,
    ``container`` and the dates; ``size`` and ``mime_type`` are **not** node
    properties, they live on the version. A search result includes a ``versions``
    block, so those two are read from it when the properties do not have them -
    otherwise every search hit would look like a container.
    """
    props = properties_of(payload)
    node_id = _as_int(_first(props, _ID_KEYS))
    if node_id is None:
        raise ProtocolError("node payload has no id", details={"keys": sorted(props)})
    name = _first(props, _NAME_KEYS) or ""
    node_type = _as_int(_first(props, _TYPE_KEYS)) or 0
    versions = payload.get("versions") if isinstance(payload.get("versions"), dict) else None
    version_block = versions or {}
    mime_type = _first(props, _MIME_KEYS) or _first(version_block, _MIME_KEYS)
    size = _as_int(_first(props, _SIZE_KEYS))
    if size is None:
        size = _as_int(_first(version_block, _SIZE_KEYS))
    if isinstance(props.get("container"), bool):
        container = bool(props["container"])
    else:
        container = _looks_like_container(node_type, props, version_block)
    version_count = _as_int(_first(props, _VERSION_COUNT_KEYS))
    if version_count is None and versions is not None:
        version_count = _as_int(_first(versions, ("total", "count")))
    return Node(
        id=node_id,
        name=str(name),
        type=node_type,
        subtype=_as_int(_first(props, _SUBTYPE_KEYS)) or 0,
        parent_id=_as_int(_first(props, _PARENT_KEYS)),
        mime_type=mime_type,
        size=size,
        modified_at=_first(props, _MODIFIED_KEYS),
        created_at=_first(props, _CREATED_KEYS),
        owner=_first(props, _OWNER_KEYS),
        description=_first(props, _DESCRIPTION_KEYS),
        version_count=version_count,
        container=container,
    )


def _looks_like_container(
    node_type: int, props: dict[str, Any], version_block: dict[str, Any]
) -> bool:
    """Decide whether a node can hold children when ``container`` is absent.

    ``container`` is authoritative when the release sends it, and 26.4 does. The
    fallback exists for a proxy or an older release that drops it: a node with a
    child count, or one with no version block and no mime type and no size, is
    treated as a container. The mirror must never *stop* walking a folder because
    a property was absent, and a false positive only costs one empty children
    call.
    """
    if props.get("children") or props.get("child_count"):
        return True
    del node_type  # type ids are not a reliable container signal across releases
    if version_block:
        return False
    return _first(props, _MIME_KEYS) is None and _first(props, _SIZE_KEYS) is None


class ContentServerClient:
    """Typed read API over the Content Server REST endpoints."""

    def __init__(
        self,
        settings: Settings,
        transport: Transport,
        endpoints: Endpoints = DEFAULT_ENDPOINTS,
        *,
        node_fields: str = "properties",
    ) -> None:
        self.settings = settings
        self.transport = transport
        self.endpoints = endpoints
        self.node_fields = node_fields

    # ---- identity -----------------------------------------------------

    def whoami(self) -> dict[str, Any]:
        """Return the acting identity as Content Server reports it.

        26.4 answers ``GET /api/v1/auth`` with the member object of the session
        (``results``-less ``{"data": {...}}``): ``id``, ``name`` (the login) and
        ``display_name``. It does **not** include group membership, so the groups
        are read from ``GET /api/v2/members/memberof`` - and if that call is not
        permitted for this identity, the answer says so with an empty list rather
        than inventing membership.
        """
        try:
            response = self.transport.get(
                self.endpoints.auth, params=[("fields", self.node_fields)]
            )
        except NotFound as exc:
            raise CapabilityUnsupported(
                "whoami",
                "this Content Server does not expose GET /api/v1/auth; "
                "set CSM_IDENTITY_USER instead",
            ) from exc
        props = properties_of(single(response.json()))
        user = _first(props, ("name", "login", "user_name", "user"))
        groups: list[str] = []
        group_ids: list[int] = []
        groups_error: str | None = None
        try:
            groups, group_ids = self.list_groups()
        except ConnectorError as exc:
            groups_error = exc.code
        return {
            "user": user,
            "display_name": _first(props, ("display_name", "full_name", "name")),
            "groups": groups,
            "group_ids": group_ids,
            "id": _as_int(_first(props, _ID_KEYS)),
            "groups_error": groups_error,
        }

    def list_groups(self) -> tuple[list[str], list[int]]:
        """Groups of the authenticated user, as ``(names, ids)``.

        ``GET /api/v2/members/memberof`` returns member objects for each group.
        Both the name and the id are kept: 26.4 ACL entries identify a member by
        id, so the ids are what mirror mode can match on.
        """
        response = self.transport.get(self.endpoints.member_groups)
        names: list[str] = []
        ids: list[int] = []
        for item in node_items(response.json()):
            props = properties_of(item)
            name = _first(props, _NAME_KEYS)
            if name:
                names.append(str(name))
            member_id = _as_int(_first(props, _ID_KEYS))
            if member_id is not None:
                ids.append(member_id)
        return names, ids

    # ---- nodes --------------------------------------------------------

    def get_node(self, node_id: int, *, include_permissions: bool = False) -> Node:
        return node_from(self.get_node_payload(node_id, include_permissions=include_permissions))

    def get_node_payload(
        self, node_id: int, *, include_permissions: bool = False
    ) -> dict[str, Any]:
        """One node's ``data`` object.

        ``fields=versions.element(0)`` asks for the latest version alongside the
        properties, because in 26.4 ``size`` and ``mime_type`` are version facts:
        a node read without it comes back with neither, and every document then
        looks like a container. ``element(0)`` is the documented way to ask for
        one element rather than the whole history.
        """
        params: list[tuple[str, str]] = [
            ("fields", self.node_fields),
            ("fields", "versions.element(0)"),
        ]
        if include_permissions:
            params.append(("fields", "permissions"))
        response = self.transport.get(node_path(self.endpoints, node_id), params=params)
        return single(response.json())

    def list_children(self, node_id: int, *, page: int = 1, limit: int = 100) -> SearchPage:
        params: list[tuple[str, str]] = [
            ("fields", self.node_fields),
            ("fields", "versions.element(0)"),
            ("page", str(page)),
            ("limit", str(limit)),
        ]
        response = self.transport.get(children_path(self.endpoints, node_id), params=params)
        payload = response.json()
        nodes = tuple(node_from(item) for item in node_items(payload))
        return _page(payload, nodes, page=page, limit=limit)

    def search(
        self,
        *,
        query: str | None = None,
        where: str | None = None,
        parent_id: int | None = None,
        sort: str | None = None,
        select: str | None = None,
        page: int = 1,
        limit: int = 25,
    ) -> SearchPage:
        """Run a v2 search.

        26.4 documents ``POST /v2/search`` with a form body of ``where`` (an LQL
        clause), ``sort``, ``page``, ``limit``, ``select`` and the search-mode
        knobs. There is no ``query`` parameter and no ``regions`` parameter: free
        text belongs *inside* the LQL clause (the spec's own example is
        ``test or OTSubType: 189``), and a folder scope is the ``OTLocation``
        region, also inside the clause. Sending ``query``/``regions`` as separate
        form fields, as this connector used to, is what an older GET-style search
        accepted and what 26.4 does not document.
        """
        limit = max(1, min(limit, self.settings.max_search_limit))
        # Only documented body fields: page, limit, where, sort, select. `fields`
        # is a *node* call parameter and is not part of the search contract, and
        # the response carries `properties` either way.
        form: dict[str, str] = {"page": str(page), "limit": str(limit)}
        clause = lql_where(query=query, where=where, parent_id=parent_id)
        if clause:
            form["where"] = clause
        if select:
            form["select"] = select
        if sort:
            form["sort"] = sort
        response = self.transport.post_form(self.endpoints.search, form)
        payload = response.json()
        nodes = tuple(node_from(item) for item in node_items(payload))
        return _page(payload, nodes, page=page, limit=limit)

    # ---- versions and renditions --------------------------------------

    def list_versions(self, node_id: int) -> tuple[NodeVersion, ...]:
        """Version history, oldest first.

        26.4 returns ``{"results": [{"data": {"versions": {...}}}, ...]}`` with
        paging under ``collection[0].paging[0]``, so a single GET only ever
        returns one page. ``order=asc`` asks for oldest first and the loop
        follows ``page_total`` within a bounded number of pages; a node with more
        versions than that is reported honestly in the docs rather than silently
        truncated.
        """
        versions: list[NodeVersion] = []
        page = 1
        while True:
            response = self.transport.get(
                versions_path(self.endpoints, node_id),
                params=[("order", "asc"), ("page", str(page)), ("limit", "100")],
            )
            payload = response.json()
            items = block_items(payload, "versions")
            for props in items:
                number = _as_int(_first(props, ("version_number", "version", "number")))
                if number is None:
                    continue
                versions.append(
                    NodeVersion(
                        node_id=node_id,
                        version_number=number,
                        name=_first(props, _NAME_KEYS),
                        description=_first(props, _DESCRIPTION_KEYS),
                        created_at=_first(props, ("create_date", *_MODIFIED_KEYS)),
                        created_by=_as_str(
                            _first(props, ("created_by", "user_name", "owner_id", "owner"))
                        ),
                        size=_as_int(_first(props, _SIZE_KEYS)),
                        mime_type=_first(props, _MIME_KEYS),
                    )
                )
            info = paging_info(payload)
            page_total = info.get("page_total")
            if not items or page_total is None or page >= page_total:
                break
            page += 1
            if page > MAX_VERSION_PAGES:
                logger.warning(
                    "node %s has more than %s version pages; listing stopped at page %s",
                    node_id,
                    MAX_VERSION_PAGES,
                    MAX_VERSION_PAGES,
                )
                break
        return tuple(sorted(versions, key=lambda version: version.version_number))

    def list_renditions(self, node_id: int, version_number: int) -> tuple[Rendition, ...]:
        """Renditions of one version.

        26.4 answers ``GET /v2/nodes/{id}/versions/{n}/renditions`` with the list
        directly under ``data``, and each entry names its kind in
        ``rendition_type``.
        """
        response = self.transport.get(
            version_renditions_path(self.endpoints, node_id, version_number)
        )
        payload = response.json()
        renditions: list[Rendition] = []
        for props in block_items(payload, "data"):
            kind = _first(props, ("rendition_type", "type", "rendition_name", "name"))
            if not kind:
                continue
            renditions.append(
                Rendition(
                    node_id=node_id,
                    version_number=version_number,
                    rendition_type=str(kind),
                    mime_type=_first(props, _MIME_KEYS),
                    size=_as_int(_first(props, _SIZE_KEYS)),
                    created_at=_first(props, _MODIFIED_KEYS),
                )
            )
        return tuple(renditions)

    def download_rendition(
        self,
        node_id: int,
        *,
        rendition_type: str,
        version_number: int = 0,
        cache_dir: str | None = None,
    ) -> RenditionFile:
        """Stream one rendition to the cache directory with a byte cap."""
        target_dir = Path(cache_dir or self.settings.rendition_cache_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        params = [("rendition_type", rendition_type)]
        response = self.transport.get_stream(
            rendition_content_path(self.endpoints, node_id, version_number),
            params=params,
            max_bytes=self.settings.rendition_max_bytes,
        )
        mime_type = response.headers.get("content-type", "").split(";")[0].strip() or None
        allowed = self.settings.rendition_mime_allowlist
        if mime_type and allowed and not any(mime_type.startswith(prefix) for prefix in allowed):
            raise CapabilityUnsupported(
                "rendition",
                f"rendition type {mime_type} is not in the configured allowlist",
            )
        suffix = _suffix_for(mime_type, rendition_type)
        safe_kind = re.sub(r"[^A-Za-z0-9_.-]", "_", rendition_type)[:40]
        destination = target_dir / f"node-{node_id}-v{version_number}-{safe_kind}{suffix}"
        digest = hashlib.sha256(response.body).hexdigest()
        destination.write_bytes(response.body)
        return RenditionFile(
            node_id=node_id,
            version_number=version_number,
            rendition_type=rendition_type,
            path=str(destination),
            mime_type=mime_type,
            bytes_written=len(response.body),
            sha256=digest,
        )

    # ---- permissions and audit ----------------------------------------

    def get_permissions(self, node_id: int) -> tuple[PermissionEntry, ...]:
        """The node's ACL: default access plus assigned access.

        26.4 answers ``GET /v2/nodes/{id}/permissions`` with
        ``{"results": {"data": {"permissions": [{"permissions": "see,see_contents",
        "right_id": 12, "type": "owner"}]}}}``. Two things matter for the mirror:

        * the rights are a **comma separated string**, not a list, so a parser
          that only accepts a list reads every entry as "no rights" and a
          fail-closed mirror then denies everything;
        * the member is identified by ``right_id``. No name is returned, so the
          entry's ``name`` is the id as a string and matching happens on the id.

        The dedicated permissions call is used rather than ``fields=permissions``
        on the node, because the published schema for the dedicated call states
        the entry shape and the node field group does not.
        """
        response = self.transport.get(node_permissions_path(self.endpoints, node_id))
        payload = response.json()
        entries: list[PermissionEntry] = []
        for item in block_items(payload, "permissions"):
            right_id = _as_int(_first(item, ("right_id", "id", "member_id")))
            kind = str(_first(item, ("type", "kind", "grantee_type")) or "user").lower()
            if kind in {"owner", "member"}:
                kind = "user"
            name = _first(item, ("name", "member_name", "grantee", "owner"))
            rights = _rights_from(item.get("permissions") or item.get("rights") or [])
            if name is None and right_id is None:
                continue
            entries.append(
                PermissionEntry(
                    name=str(name) if name is not None else str(right_id),
                    kind=kind,
                    rights=rights,
                    right_id=right_id,
                )
            )
        return tuple(entries)

    def audit_events(
        self,
        node_id: int,
        *,
        since: str | None = None,
        until: str | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> tuple[AuditEvent, ...]:
        """Audit rows for one node.

        26.4 answers ``GET /v2/nodes/{id}/audit`` with
        ``{"results": {"data": {"audit": [{"audit_date", "event_type", "id",
        "user_id", ...}]}}}``: the event type is an integer and the actor is a
        user id, so both are passed through as strings instead of being mapped to
        names this connector cannot resolve.
        """
        params: list[tuple[str, str]] = [("page", str(page)), ("limit", str(limit))]
        if since:
            params.append(("where_audit_date_start", since))
        if until:
            params.append(("where_audit_date_end", until))
        try:
            response = self.transport.get(audit_path(self.endpoints, node_id), params=params)
        except NotFound as exc:
            raise CapabilityUnsupported(
                "audit",
                "node audit is not available (auditing may be disabled on this Content Server)",
            ) from exc
        payload = response.json()
        events: list[AuditEvent] = []
        for props in block_items(payload, "audit"):
            occurred = _first(props, ("audit_date", "date", "occurred_at", "modify_date"))
            if not occurred:
                continue
            raw_type = _first(props, ("event_type", "type", "audit_type"))
            actor = _first(props, ("user_name", "user", "user_id", "performed_by"))
            events.append(
                AuditEvent(
                    node_id=node_id,
                    event_type=str(raw_type) if raw_type is not None else "unknown",
                    occurred_at=str(occurred),
                    user=str(actor) if actor is not None else None,
                    version_number=_as_int(_first(props, ("version_number", "version"))),
                    event_id=_as_int(_first(props, ("id", "audit_id"))),
                )
            )
        return tuple(events)

    def ping(self, probe_node_id: int | None = None) -> dict[str, Any]:
        """Cheapest possible authenticated round trip, used by the health check."""
        node_id = probe_node_id or self.settings.sync_roots[0]
        node = self.get_node(node_id)
        return {"probe_node_id": node_id, "probe_node_name": node.name, "reachable": True}


def _page(payload: Any, nodes: tuple[Node, ...], *, page: int, limit: int) -> SearchPage:
    """Wrap one page of results with the totals the server reported.

    26.4 reports paging in ``collection.paging`` (``total_count``,
    ``page_total``). When it is absent - a proxy that strips it, or an older
    release - ``total`` stays ``None`` and ``has_more`` falls back to "the page
    came back full", which is a guess the caller can see for what it is.
    """
    info = paging_info(payload)
    total = info.get("total_count")
    page_total = info.get("page_total")
    has_more = False
    next_page = None
    if page_total is not None:
        has_more = page < page_total
        next_page = page + 1 if has_more else None
    elif total is not None:
        has_more = page * limit < total
        next_page = page + 1 if has_more else None
    elif nodes:
        has_more = len(nodes) >= limit
        next_page = page + 1 if has_more else None
    return SearchPage(
        nodes=nodes, total=total, page=page, limit=limit, has_more=has_more, next_page=next_page
    )


def lql_where(
    *,
    query: str | None = None,
    where: str | None = None,
    parent_id: int | None = None,
) -> str | None:
    """Build the LQL ``where`` clause 26.4 documents for a search.

    The three things a caller can express are folded into one clause because
    that is the only place the 26.4 search accepts them:

    * ``where`` - Content Server syntax such as ``{OTName:contract}``;
    * ``query`` - free text, which LQL treats as full-text terms;
    * ``parent_id`` - the ``OTLocation`` region, which matches an item whose
      container path contains that node, so a folder search includes its
      subfolders.

    Clauses are joined with ``AND``. A ``where`` that itself contains an ``or``
    is wrapped in parentheses first, so ``a OR b`` combined with a folder scope
    cannot turn into ``a OR (b AND folder)``.
    """
    clauses: list[str] = []
    if where:
        text = where.strip()
        if _has_top_level_or(text):
            text = f"({text})"
        clauses.append(text)
    if query:
        clauses.append(query.strip())
    if parent_id is not None:
        clauses.append(f"OTLocation:{parent_id}")
    return " AND ".join(clause for clause in clauses if clause) or None


def _has_top_level_or(text: str) -> bool:
    lowered = text.lower()
    return " or " in lowered or "||" in lowered


def _rights_from(raw: Any) -> tuple[str, ...]:
    """Parse a rights value into lower-cased right names.

    26.4 sends one comma separated string (``"see,see_contents"``); a list of
    strings or of ``{"name": ...}`` objects is accepted too, because an expanded
    response can deliver either.
    """
    rights: list[str] = []
    if isinstance(raw, str):
        for chunk in re.split(r"[,;\s]+", raw):
            label = chunk.strip().lower()
            if label:
                rights.append(label)
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                label = item.strip().lower()
                if label:
                    rights.append(label)
            elif isinstance(item, dict):
                label = _first(item, ("name", "right", "permission"))
                if label:
                    rights.append(str(label).lower())
    return tuple(sorted(set(rights)))


_SUFFIX_BY_MIME = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "text/plain": ".txt",
    "text/html": ".html",
}


def _suffix_for(mime_type: str | None, rendition_type: str) -> str:
    if mime_type:
        for prefix, suffix in _SUFFIX_BY_MIME.items():
            if mime_type.startswith(prefix):
                return suffix
    lowered = rendition_type.lower()
    if "pdf" in lowered:
        return ".pdf"
    if "thumb" in lowered:
        return ".png"
    return ".bin"


__all__ = [
    "ConnectorError",
    "ContentServerClient",
    "block_items",
    "collection",
    "lql_where",
    "node_from",
    "node_items",
    "paging_info",
    "single",
    "unwrap",
]
