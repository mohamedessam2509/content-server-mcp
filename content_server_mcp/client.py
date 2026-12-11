"""Content Server REST client: the only place that knows the wire format.

The client is deliberately small and typed. It normalizes the envelope shapes
that the Content Server 26.4 specification publishes, which are *not* the same
for every call:

* ``{"results": {"data": {"properties": {...}}}}``            - one node
* ``{"results": [{"data": {"properties": {...}}}, ...]}``    - a list (search, subnodes)
* ``{"results": [{"data": {"versions": {...}}}, ...]}``      - versions
* ``{"results": {"data": {"audit": [...]}}}``                - audit
* ``{"results": [{"data": {"permissions": [...]}}]}``        - node permissions
* ``{"data": [{...}, ...]}`` and ``{"results": {"data": [...]}}`` - renditions,
  because 26.4 documents the list one way in its schema and another in its prose
* ``{"collection": {"paging": {"total_count": n}}}``         - paging, on most list calls

A release that answers in the older v1-style ``{"results": {"collection":
[...]}}`` shape is still read, because a connector that throws away a whole
page of results over an envelope difference is worse than one that accepts both.
Anything else is a ``ProtocolError`` with the URL and status attached, because
"the server answered something we cannot read" must not look like "there are no
documents" to an agent. That distinction is load-bearing for the sync engine: an
empty result is "nothing changed", an unreadable one is "I do not know", and only
the first of those may move a cursor forward.

Read-only by construction: this client has no create/update/delete methods. See
``ReadOnlyViolation`` in errors.py for the reasoning.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Iterable, Sequence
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
    RenditionMissing,
    UpstreamUnavailable,
)
from .models import (
    AuditEvent,
    AuditListing,
    Node,
    NodeVersion,
    PermissionEntry,
    Rendition,
    RenditionFile,
    SearchPage,
    VersionHistory,
)
from .transport import Transport, check_deadline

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
# Group membership and node ACLs are paged without a published paging block, so
# they are followed until a short page and bounded here.
MAX_GROUP_PAGES = 50
MAX_ACL_PAGES = 50
# One audit page. The call is paged upstream, so the size is the caller's to pick
# within a bound; the answer says whether more follow.
MAX_AUDIT_PAGE_SIZE = 500

# The envelopes this client knows how to read. A response carrying none of them is
# a protocol error, not an empty result.
_ENVELOPE_KEYS = ("results", "collection", "data")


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


def require_results_envelope(
    payload: Any, call: str, *, keys: Sequence[str] = _ENVELOPE_KEYS
) -> None:
    """Refuse a response that carries none of the envelopes this client reads.

    An empty list is an answer; a body with no ``results``, ``collection`` or
    ``data`` key is not. Without this check an unrecognised envelope reads as
    "nothing matched", and the sync engine would record "nothing changed" and move
    its cursor forward instead of reporting a protocol error.
    """
    if not isinstance(payload, dict):
        raise ProtocolError(
            f"{call} answered with {type(payload).__name__}, not a JSON object",
            details={"call": call},
        )
    if not any(key in payload for key in keys):
        raise ProtocolError(
            f"{call} answered without a recognised results envelope",
            details={"call": call, "keys": sorted(payload)},
        )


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
    return block_items_report(payload, key)[0]


def block_items_report(payload: Any, key: str) -> tuple[list[dict[str, Any]], int]:
    """The records in a named block, and how many entries could not be read.

    ``block_items`` keeps only the entries it can parse, which is the right shape for
    a caller that just wants rows. The count of what it dropped is what a
    completeness check needs: an entry discarded here never reaches the parser, so a
    listing with malformed entries looks whole and a partial history was returned as
    the history.

    Every layer is counted, not just the records inside the block:

    * an entry of the block that is not a record counts as one;
    * a key that is present but holds neither a record nor a list of them counts as
      one;
    * an outer ``results[]`` element that is not an object, whose ``data`` is not an
      object, or that carries no block at all counts as one. Those became ``None``
      and were counted as zero unreadable records, so a response whose outer record
      was malformed - or which answered a versions request with no versions block -
      came back as a complete history of whatever happened to be readable;
    * a body that is not an object counts as one, not as an empty block.

    The fallback to the top-level block only happens when no outer record mentioned
    the key *and* nothing was unreadable - a malformed block is evidence about this
    answer, not a reason to look elsewhere and forget it.
    """
    found: list[dict[str, Any]] = []
    unreadable = 0

    def take(value: Any) -> tuple[list[dict[str, Any]], int]:
        if isinstance(value, dict):
            return [value], 0
        if isinstance(value, list):
            records = [item for item in value if isinstance(item, dict)]
            return records, len(value) - len(records)
        if value is None:
            return [], 0
        return [], 1

    if not isinstance(payload, dict):
        return found, 1

    blocks: list[dict[str, Any]] = []
    results = payload.get("results")
    if isinstance(results, dict):
        data = results.get("data")
        if isinstance(data, dict):
            blocks.append(data)
        elif data is not None:
            unreadable += 1
    elif isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                # A record that is not even an object: nothing here can read it.
                unreadable += 1
                continue
            data = item.get("data")
            if isinstance(data, dict):
                blocks.append(data)
            elif data is None:
                # The element carries the block itself.
                blocks.append(item)
            else:
                unreadable += 1

    seen_block = False
    for block in blocks:
        if key not in block:
            # An outer record with no block in it is a record this reader could not
            # read, not a record that is not there.
            unreadable += 1
            continue
        seen_block = True
        records, dropped = take(block.get(key))
        found.extend(records)
        unreadable += dropped
    if not seen_block and not unreadable:
        records, dropped = take(payload.get(key))
        found.extend(records)
        unreadable += dropped
    return found, unreadable


def rendition_items(payload: Any) -> list[dict[str, Any]]:
    """Rendition records from whichever envelope this release used.

    26.4 documents the rendition list three ways, and a given release picks one:

    * ``{"data": [{...}, ...]}``                 - the 200 response schema
    * ``{"results": {"data": [{...}, ...]}}``    - the operation text, unfiltered
    * ``{"results": {"data": {...}}}``           - the operation text, filtered by
      ``rendition_type``

    The v2 list shape ``{"results": [{"data": [...]}, ...]}`` is read as well. A
    parser that knew only the first would report "no renditions" for a server that
    answered in the second, which reads to an agent as "this document has no
    preview" rather than "I could not read the answer".
    """
    if not isinstance(payload, dict):
        return []
    found: list[dict[str, Any]] = []

    def take(value: Any) -> None:
        if isinstance(value, dict):
            if "rendition_type" in value or "file_name" in value:
                found.append(value)
        elif isinstance(value, list):
            for item in value:
                take(_data_of(item))

    results = payload.get("results")
    if isinstance(results, dict):
        take(results.get("data"))
        if not found:
            take(results.get("collection"))
    elif isinstance(results, list):
        for item in results:
            data = item.get("data") if isinstance(item, dict) else None
            take(data if data is not None else item)
    if not found:
        take(payload.get("data"))
    if not found:
        take(payload.get("collection"))
    return found


def rendition_listing_is_empty(payload: Any) -> bool:
    """Whether a rendition response genuinely carries no records.

    "No records" and "records I could not read" are different answers, and only the
    first may be used to confirm that a rendition is absent. An envelope this client
    does not recognise, or records without a ``rendition_type``/``file_name``, mean
    the answer could not be read - so this returns False for them and the caller
    keeps the upstream error instead of reporting "this document has no PDF".
    """
    if not isinstance(payload, dict):
        return False

    def empty(value: Any) -> bool:
        if value is None:
            return True
        if isinstance(value, (list, dict, str)):
            return len(value) == 0
        return False

    blocks: list[Any] = []
    results = payload.get("results")
    if isinstance(results, dict):
        blocks.extend([results.get("data"), results.get("collection")])
    elif isinstance(results, list):
        blocks.extend(item.get("data") if isinstance(item, dict) else None for item in results)
    blocks.extend([payload.get("data"), payload.get("collection")])
    return all(empty(block) for block in blocks)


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

        26.4 answers ``GET /api/v1/auth`` with ``{"data": {...}}``: ``id``,
        ``name`` (the login) and ``display_name``. The ``fields`` projection this
        call documents is a top-level one (``fields=data``); the response has no
        top-level ``properties`` field, so ``fields=properties`` - which is a *node*
        projection - selected nothing and belongs on a node call, not here. The
        projection is omitted entirely rather than guessed at.

        Group membership is a second call, ``GET /api/v2/members/memberof``, which
        takes ``page`` and ``limit`` and publishes no paging block. It is read page
        by page and the answer says whether the list is complete: a mirror that
        matched a partial group list denies access the identity really has, and
        calling that list complete is how a silent under-grant starts.
        """
        try:
            response = self.transport.get(self.endpoints.auth)
        except NotFound as exc:
            raise CapabilityUnsupported(
                "whoami",
                "this Content Server does not expose GET /api/v1/auth; "
                "set CSM_IDENTITY_USER instead",
            ) from exc
        body = response.json()
        require_results_envelope(body, "GET /api/v1/auth", keys=("data",))
        data = body.get("data")
        if not isinstance(data, dict):
            raise ProtocolError(
                "GET /api/v1/auth answered without a data object",
                details={"keys": sorted(body)},
            )
        user = _first(data, ("name", "login", "user_name", "user"))
        groups: list[str] = []
        group_ids: list[int] = []
        groups_complete = False
        groups_error: str | None = None
        try:
            groups, group_ids, groups_complete = self.list_groups()
        except ConnectorError as exc:
            groups_error = exc.code
        return {
            "user": user,
            "display_name": _first(data, ("display_name", "full_name", "name")),
            "groups": groups,
            "group_ids": group_ids,
            "groups_complete": groups_complete,
            "id": _as_int(_first(data, _ID_KEYS)),
            "groups_error": groups_error,
        }

    def list_groups(
        self, *, page_size: int = 100, max_pages: int = MAX_GROUP_PAGES
    ) -> tuple[list[str], list[int], bool]:
        """Groups of the authenticated user, as ``(names, ids, complete)``.

        ``GET /api/v2/members/memberof`` returns ``results[].data.properties``
        member objects and accepts ``page`` and ``limit``; its published schema has
        no paging block, so pages are followed until one comes back short, and the
        caller is told whether that happened before the page budget ran out.
        """
        names: list[str] = []
        ids: list[int] = []
        page = 1
        while True:
            response = self.transport.get(
                self.endpoints.member_groups,
                params=[("page", str(page)), ("limit", str(page_size))],
            )
            payload = response.json()
            require_results_envelope(payload, "GET /api/v2/members/memberof")
            items = node_items(payload)
            for item in items:
                props = properties_of(item)
                name = _first(props, _NAME_KEYS)
                if name:
                    names.append(str(name))
                member_id = _as_int(_first(props, _ID_KEYS))
                if member_id is not None:
                    ids.append(member_id)
            if len(items) < page_size:
                return names, ids, True
            page += 1
            if page > max_pages:
                logger.warning(
                    "GET /api/v2/members/memberof still returns full pages after %s pages; "
                    "treating the group list as incomplete",
                    max_pages,
                )
                return names, ids, False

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
        response = self.transport.get(
            node_path(self.endpoints, node_id), params=params, node_id=node_id
        )
        return single(response.json())

    def list_children(
        self, node_id: int, *, page: int = 1, limit: int = 100, show_hidden: bool = True
    ) -> SearchPage:
        """One page of a container's children.

        ``show_hidden`` defaults to on and is not cosmetic. The mirror treats a
        child that is missing from this listing as gone, and 26.4 leaves hidden
        objects out unless the caller asks for them (``show_hidden`` is a
        documented query parameter on this call). Listing without it would
        tombstone every hidden node below the sync root.

        26.4 publishes this response with ``results`` as a single object
        (``results.data``) and ``collection.paging`` for the paging block, while
        OpenText's own client library shows two children as
        ``results[].data.properties``. Both are read, because the published schema
        is not evidence that a folder with two children returns one.
        """
        params: list[tuple[str, str]] = [
            ("fields", self.node_fields),
            ("fields", "versions.element(0)"),
            ("page", str(page)),
            ("limit", str(limit)),
        ]
        if show_hidden:
            params.append(("show_hidden", "true"))
        response = self.transport.get(children_path(self.endpoints, node_id), params=params)
        payload = response.json()
        require_results_envelope(payload, "GET /api/v2/nodes/{id}/nodes")
        nodes = tuple(node_from(item) for item in node_items(payload))
        return _page(payload, nodes, page=page, limit=limit, call="GET /api/v2/nodes/{id}/nodes")

    def search(
        self,
        *,
        query: str | None = None,
        where: str | None = None,
        parent_id: int | None = None,
        sort: str | None = None,
        select: Sequence[str] | str | None = None,
        page: int = 1,
        limit: int = 25,
    ) -> SearchPage:
        """Run a v2 search.

        26.4 documents ``POST /v2/search`` with a form body of ``where`` (an LQL
        clause), ``sort``, ``page``, ``limit`` and ``select``. ``select`` is a
        *list of region names* (``OTName``, ``OTFileSize``, ...) and is sent as a
        repeated form field; it is not one free-form string. There is no ``query``
        parameter and no ``regions`` parameter: free text belongs inside the LQL
        clause, and a folder scope is the ``OTLocation`` region, also inside the
        clause. ``regions`` appears in the *response*, which is the other half of
        this confusion.
        """
        limit = max(1, min(limit, self.settings.max_search_limit))
        # Only documented body fields: page, limit, where, sort, select.
        form: dict[str, str | list[str]] = {"page": str(page), "limit": str(limit)}
        clause = lql_where(query=query, where=where, parent_id=parent_id)
        if clause:
            form["where"] = clause
        if select:
            regions = [select] if isinstance(select, str) else list(select)
            cleaned = [region.strip() for region in regions if region and region.strip()]
            if cleaned:
                form["select"] = cleaned
        if sort:
            form["sort"] = sort
        response = self.transport.post_form(self.endpoints.search, form)
        payload = response.json()
        require_results_envelope(payload, "POST /api/v2/search")
        nodes = tuple(node_from(item) for item in node_items(payload))
        return _page(payload, nodes, page=page, limit=limit, call="POST /api/v2/search")

    # ---- versions and renditions --------------------------------------

    def list_versions(self, node_id: int) -> VersionHistory:
        """Version history, oldest first, with whether it is the whole history.

        26.4 returns ``{"results": [{"data": {"versions": {...}}}, ...]}`` with
        paging under ``collection[0].paging[0]`` as ``limit``, ``page`` and
        ``page_total`` - note what is *not* there: no ``total_count``. ``order=asc``
        asks for oldest first and the loop follows ``page_total`` within a bounded
        number of pages.

        The answer says whether the walk saw everything. A listing that stops at the
        page limit, that cannot tell whether more pages exist, or that lost a record
        the block reader or this parser could not read, is returned as partial: its
        last entry is not the latest version, and a caller that assumed otherwise
        would download an older version and call it current.

        A version's ``owner_id`` is the id of the version owner; the schema
        publishes no creator name, so ``created_by`` stays empty unless something
        upstream expands it. Mapping ``owner_id`` into a "created by" field would
        invent an attribution.
        """
        versions: list[NodeVersion] = []
        complete = True
        reason: str | None = None
        page = 1
        page_size = 100
        unnumbered = 0
        discarded_records = 0
        while True:
            # A version history is followed page by page inside one tool call, so each
            # page checks the operation's budget rather than only its own request.
            check_deadline(f"version page {page} of node {node_id}")
            response = self.transport.get(
                versions_path(self.endpoints, node_id),
                params=[("order", "asc"), ("page", str(page)), ("limit", str(page_size))],
            )
            payload = response.json()
            require_results_envelope(payload, "GET /api/v2/nodes/{id}/versions")
            items, discarded = block_items_report(payload, "versions")
            # An entry the block reader could not turn into a record was dropped before
            # this loop ever saw it, so it is counted here: a listing that lost records
            # on the way in is not the whole history either.
            discarded_records += discarded
            for props in items:
                number = _as_int(_first(props, ("version_number", "version", "number")))
                if number is None:
                    # A record this parser cannot read is not a record that is not there:
                    # dropping it and still claiming the whole history is how a partial
                    # listing came back complete.
                    unnumbered += 1
                    continue
                versions.append(
                    NodeVersion(
                        node_id=node_id,
                        version_number=number,
                        name=_first(props, _NAME_KEYS),
                        description=_first(props, _DESCRIPTION_KEYS),
                        created_at=_first(props, ("create_date", *_MODIFIED_KEYS)),
                        created_by=_as_str(_first(props, ("created_by", "user_name"))),
                        owner_id=_as_int(_first(props, ("owner_id", "owner_user_id"))),
                        size=_as_int(_first(props, _SIZE_KEYS)),
                        mime_type=_first(props, _MIME_KEYS),
                    )
                )
            info = paging_info(payload)
            page_total = info.get("page_total")
            if not items:
                if page_total is not None and page < int(page_total):
                    # An empty page that says more pages follow contradicts itself: the
                    # walk stopped at the end of nothing, so it did not see the history.
                    complete = False
                    reason = (
                        f"page {page} of {page_total} came back empty, so the listing "
                        "contradicts its own paging"
                    )
                    logger.warning("node %s: %s", node_id, reason)
                break
            if page_total is not None:
                if page >= page_total:
                    break
            elif len(items) < page_size:
                # No paging block, but a short page: the server has nothing more.
                break
            page += 1
            if page > MAX_VERSION_PAGES:
                complete = False
                reason = f"the listing stopped at its {MAX_VERSION_PAGES}-page limit" + (
                    f" with {page_total} pages reported" if page_total is not None else ""
                )
                logger.warning("node %s: %s", node_id, reason)
                break
        if complete and (discarded_records or unnumbered):
            complete = False
            # Two different failures, said separately: a record that arrived in a shape
            # nothing here could read, and a record that read fine but carries no version
            # number. Either one means the listing lost something.
            parts = []
            if discarded_records:
                parts.append(
                    f"{discarded_records} version record(s) in the listing could not be read"
                )
            if unnumbered:
                parts.append(f"{unnumbered} version record(s) carried no version number")
            reason = " and ".join(parts)
            logger.warning("node %s: %s", node_id, reason)
        return VersionHistory(
            versions=tuple(sorted(versions, key=lambda version: version.version_number)),
            complete=complete,
            reason=reason,
        )

    def list_renditions(self, node_id: int, version_number: int) -> tuple[Rendition, ...]:
        """Renditions of one version.

        26.4 documents this list in two different shapes and does not say which a
        given release emits: the response schema puts the records in a top-level
        ``data[]``, while the operation text says ``results.data`` is a list when
        unfiltered and a single object when ``rendition_type`` filters it. All of
        them are read (:func:`rendition_items`), and the shape that arrived is
        logged, so an unexpected envelope shows up in a log instead of as "this
        document has no renditions".
        """
        response = self.transport.get(
            version_renditions_path(self.endpoints, node_id, version_number)
        )
        payload = response.json()
        require_results_envelope(payload, "GET /api/v2/nodes/{id}/versions/{n}/renditions")
        records = rendition_items(payload)
        if not records and not rendition_listing_is_empty(payload):
            # The envelope was recognised but its records were not readable: that is
            # a protocol error, not "this version has no renditions", and the caller
            # must not use it to confirm absence.
            raise ProtocolError(
                f"the rendition listing for node {node_id} v{version_number} could not be read",
                details={"node_id": node_id, "version_number": version_number},
            )
        logger.debug(
            "renditions for node %s v%s: %d record(s) from envelope %s",
            node_id,
            version_number,
            len(records),
            _rendition_envelope(payload),
        )
        renditions: list[Rendition] = []
        for props in records:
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
        """Stream one rendition to the cache directory with a byte cap.

        ``rendition_type`` is whatever the rendition list returned for this
        version: the specification treats it as a free string, separate from the
        file extension and MIME type, and publishes no factory-default list, so
        this method never assumes one exists.

        A 500 on this path is *usually* "no such rendition": the published 26.4
        operation documents a generic 500 ("Unable to get node rendition") and no
        404 for a rendition that is not there. It is also what a genuine internal
        failure looks like, so the status alone decides nothing. The rendition
        list is the independent check: a valid listing for this version that does
        not carry the requested type confirms absence, and only then is the
        answer ``rendition_missing``. If the listing cannot be read, or it does
        carry the type, the original upstream error stands - an outage reported
        as "this document has no PDF" is a wrong answer an agent cannot check.
        """
        target_dir = Path(cache_dir or self.settings.rendition_cache_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        params = [("rendition_type", rendition_type)]
        try:
            response = self.transport.get_stream(
                rendition_content_path(self.endpoints, node_id, version_number),
                params=params,
                max_bytes=self.settings.rendition_max_bytes,
            )
        except UpstreamUnavailable as exc:
            status = _as_int(exc.details.get("status")) if exc.details else None
            if status != 500:
                raise
            if not self._rendition_confirmed_absent(node_id, version_number, rendition_type):
                raise
            raise RenditionMissing(
                node_id,
                version_number=version_number,
                rendition_type=rendition_type,
                status=status,
                upstream=exc.message,
            ) from exc
        mime_type = response.headers.get("content-type", "").split(";")[0].strip() or None
        allowed = tuple(item.strip().lower() for item in self.settings.rendition_mime_allowlist)
        if allowed:
            # An allowlist that passes a missing Content-Type is not an allowlist:
            # the whole point is to decide what may land on disk, and "the server
            # did not say" is not one of the permitted answers. Matching is exact
            # so ``text/html-fake`` cannot ride in on a ``text/`` prefix.
            if not mime_type:
                raise CapabilityUnsupported(
                    "rendition",
                    "the rendition download carried no Content-Type, so the configured "
                    "allowlist cannot be applied",
                )
            if mime_type.lower() not in allowed:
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

    def _rendition_confirmed_absent(
        self, node_id: int, version_number: int, rendition_type: str
    ) -> bool:
        """Whether a valid rendition listing says this version has no such type.

        Returns False when the listing cannot be read: an unreadable answer is not
        evidence of absence, so the caller keeps the original upstream error.
        """
        try:
            renditions = self.list_renditions(node_id, version_number)
        except ConnectorError:
            return False
        return not any(rendition.rendition_type == rendition_type for rendition in renditions)

    # ---- permissions and audit ----------------------------------------

    def get_permissions(self, node_id: int, *, page_size: int = 100) -> tuple[PermissionEntry, ...]:
        """The node's ACL: default access plus assigned access.

        26.4 answers ``GET /v2/nodes/{id}/permissions`` with
        ``{"results": [{"data": {"permissions": [ ... ]}}, ...]}``. An entry is
        ``{"permissions": "see,see_contents", "right_id": 12, "type": "owner"}``:

        * the rights are a **comma separated string**, not a list, so a parser that
          only accepts a list reads every entry as "no rights" and a fail-closed
          mirror then denies everything;
        * the member is identified by ``right_id``. No name is returned, so the
          entry's ``name`` is the id as a string and matching happens on the id;
        * ``type`` is one of ``owner``, ``group``, ``public``, ``custom``. It is
          kept exactly as sent: it says which kind of grant this is, and flattening
          it to "user" threw that away.

        The call takes ``page`` and ``limit`` and its published schema has no paging
        block, so pages are followed until one comes back short. An ACL that cannot
        be shown to be complete is not returned as if it were: a caller that treats
        a partial ACL as the whole one under-grants silently, and the mirror must
        fail closed on something it can see is incomplete.
        """
        entries: list[PermissionEntry] = []
        page = 1
        while True:
            # An ACL refresh is a page walk of its own, and it spends the same
            # operation budget as the call that triggered it.
            check_deadline(f"ACL page {page} of node {node_id}")
            response = self.transport.get(
                node_permissions_path(self.endpoints, node_id),
                params=[("page", str(page)), ("limit", str(page_size))],
            )
            payload = response.json()
            require_results_envelope(payload, "GET /api/v2/nodes/{id}/permissions")
            items = block_items(payload, "permissions")
            for item in items:
                right_id = _as_int(_first(item, ("right_id", "id", "member_id")))
                kind = str(_first(item, ("type", "kind", "grantee_type")) or "custom").lower()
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
            if len(items) < page_size:
                return tuple(entries)
            page += 1
            if page > MAX_ACL_PAGES:
                raise ProtocolError(
                    f"permission list for node {node_id} still returns full pages after "
                    f"{MAX_ACL_PAGES} pages; refusing to treat it as complete",
                    details={"node_id": node_id, "pages": MAX_ACL_PAGES},
                )

    def audit_listing(
        self,
        node_id: int,
        *,
        since: str | None = None,
        until: str | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> AuditListing:
        """One page of audit rows for a node, and whether it is the whole trail.

        26.4 answers ``GET /v2/nodes/{id}/audit`` with
        ``{"results": {"data": {"audit": [{...}]}}}``. In that row ``id`` is the
        **node** the record belongs to ("The node ID (which these audit records
        belong to)"), not an event id, and the response publishes no unique event
        id at all - so none is invented. ``event_type`` is an integer whose enum is
        not published and is passed through as one; ``audit_name`` is a separate
        human-readable field.

        ``where_audit_date_start`` / ``where_audit_date_end`` are OpenAPI *date*
        values (``YYYY-MM-DD``), not timestamp filters: the schema says
        ``format: date``. So the filter has day precision and nothing here pretends
        otherwise: a full timestamp is truncated to its date, and the answer says the
        window was applied as whole days.

        The call is paged. Returning one page and calling it the trail is how a
        caller read a window as complete while rows sat on a later page, so the
        answer says whether more follow (from the paging block when the server sends
        one, otherwise from "the page came back full"), and counts the records that
        could not be read as making the listing incomplete.
        """
        page = max(1, page)
        limit = max(1, min(limit, MAX_AUDIT_PAGE_SIZE))
        params: list[tuple[str, str]] = [("page", str(page)), ("limit", str(limit))]
        if since:
            params.append(("where_audit_date_start", _as_date(since)))
        if until:
            params.append(("where_audit_date_end", _as_date(until)))
        try:
            response = self.transport.get(audit_path(self.endpoints, node_id), params=params)
        except NotFound as exc:
            raise CapabilityUnsupported(
                "audit",
                "node audit is not available (auditing may be disabled on this Content Server)",
            ) from exc
        payload = response.json()
        require_results_envelope(payload, "GET /api/v2/nodes/{id}/audit")
        records, discarded = block_items_report(payload, "audit")
        events: list[AuditEvent] = []
        undated = 0
        for props in records:
            occurred = _first(props, ("audit_date", "date", "occurred_at"))
            if not occurred:
                # A record without a date is not an event this can place in the
                # window; dropping it silently is what made a partial trail look whole.
                undated += 1
                continue
            events.append(
                AuditEvent(
                    node_id=_as_int(_first(props, ("id",))) or node_id,
                    event_type=_as_int(_first(props, ("event_type", "audit_type"))),
                    occurred_at=str(occurred),
                    user=_as_str(_first(props, ("user_id", "user_name", "user", "performed_by"))),
                    version_number=_as_int(_first(props, ("version_number", "version"))),
                    audit_name=_as_str(_first(props, ("audit_name",))),
                )
            )
        info = paging_info(payload)
        total = info.get("total_count")
        page_total = info.get("page_total")
        effective_limit = info.get("limit") or limit
        if page_total is not None:
            has_more = page < page_total
        elif total is not None:
            has_more = page * effective_limit < total
        else:
            # No paging block: a full page is the only evidence that more may exist,
            # and it is reported as such rather than as "this is everything".
            has_more = len(records) >= effective_limit
        next_page = page + 1 if has_more else None

        complete = True
        reason: str | None = None
        lost = discarded + undated
        if lost:
            complete = False
            parts = []
            if discarded:
                parts.append(f"{discarded} audit record(s) could not be read")
            if undated:
                parts.append(f"{undated} audit record(s) carried no date")
            reason = " and ".join(parts)
        if not records and (total or 0) > 0:
            complete = False
            reason = (
                f"page {page} came back empty while the response reports {total} "
                "record(s), so the trail contradicts itself"
            )
        if has_more:
            complete = False
            pages = f" of {page_total}" if page_total is not None else ""
            more = f"page {page}{pages} is one page of a longer trail"
            reason = f"{reason}; {more}" if reason else more
        if reason:
            logger.warning("node %s: audit listing incomplete: %s", node_id, reason)
        return AuditListing(
            events=tuple(events),
            page=page,
            limit=limit,
            total=total,
            has_more=has_more,
            next_page=next_page,
            complete=complete,
            reason=reason,
        )

    def audit_events(
        self,
        node_id: int,
        *,
        since: str | None = None,
        until: str | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> tuple[AuditEvent, ...]:
        """The audit rows on one page. :meth:`audit_listing` also says if it is all."""
        listing = self.audit_listing(node_id, since=since, until=until, page=page, limit=limit)
        return listing.events

    def ping(self, probe_node_id: int | None = None) -> dict[str, Any]:
        """Cheapest possible authenticated round trip, used by the health check."""
        node_id = probe_node_id or self.settings.sync_roots[0]
        node = self.get_node(node_id)
        return {"probe_node_id": node_id, "probe_node_name": node.name, "reachable": True}


def _page(
    payload: Any, nodes: tuple[Node, ...], *, page: int, limit: int, call: str = "list"
) -> SearchPage:
    """Wrap one page of results with the totals the server reported.

    26.4 reports paging in ``collection.paging`` (``total_count``,
    ``page_total``). When it is absent - a proxy that strips it, or an older
    release - ``total`` stays ``None`` and ``has_more`` falls back to "the page
    came back full", which is a guess the caller can see for what it is.

    A page that contradicts its own paging block is a protocol error, not an
    empty page. That distinction is load-bearing for sync: "this page is empty"
    ends a walk and can move a cursor forward, while a body that says "there are
    5 results" and carries none is a truncated or mangled answer - the one thing
    a sync must never read as "nothing changed".
    """
    info = paging_info(payload)
    total = info.get("total_count")
    page_total = info.get("page_total")
    # A body that contradicts its own paging block is a mangled or truncated
    # answer, not a short page. Reading it as one would end a walk early and move a
    # cursor past rows nobody saw.
    if page_total is not None and page_total > 0 and page > page_total:
        raise ProtocolError(
            f"{call} answered page {page} of a body that reports {page_total} pages",
            details={"call": call, "page": page, "page_total": page_total},
        )
    if total is not None and len(nodes) > total:
        raise ProtocolError(
            f"{call} answered {len(nodes)} rows for a body that reports total_count={total}",
            details={"call": call, "page": page, "rows": len(nodes), "total_count": total},
        )
    # The page size the *server* used, when it says so: a proxy or a release that
    # caps the page size would otherwise make every page look short (or full) and
    # the completion arithmetic would be wrong in both directions.
    effective_limit = info.get("limit") or limit
    if page_total is not None and page < page_total and 0 < len(nodes) < effective_limit:
        # The server says there are more pages and this one is short: rows are
        # missing from a page that claims to be full.
        raise ProtocolError(
            f"{call} answered page {page} of {page_total} with {len(nodes)} of "
            f"{limit} requested rows",
            details={
                "call": call,
                "page": page,
                "page_total": page_total,
                "rows": len(nodes),
                "limit": limit,
            },
        )
    if not nodes:
        # An empty page is a real answer for an empty container or a search with
        # no hits. It is a contradiction when the same body says there are rows
        # on this page, which is what a truncated or mangled answer looks like.
        within_pages = page_total is None or page <= page_total
        if total is not None and total > 0 and within_pages:
            raise ProtocolError(
                f"{call} answered page {page} with no rows while reporting total_count={total}",
                details={
                    "call": call,
                    "page": page,
                    "page_total": page_total,
                    "total_count": total,
                },
            )
        if total is None and page_total is not None and page_total >= page and page_total > 1:
            raise ProtocolError(
                f"{call} answered page {page} of {page_total} with no rows",
                details={"call": call, "page": page, "page_total": page_total},
            )
    has_more = False
    next_page = None
    if page_total is not None:
        has_more = page < page_total
        next_page = page + 1 if has_more else None
    elif total is not None:
        has_more = page * limit < total
        next_page = page + 1 if has_more else None
    elif nodes:
        has_more = len(nodes) >= effective_limit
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

    The three things a caller can express are folded into one clause because that
    is the only place the 26.4 search accepts them:

    * ``where`` - Content Server syntax such as ``{OTName:contract}``;
    * ``query`` - free text, which LQL treats as full-text terms;
    * ``parent_id`` - the ``OTLocation`` region, which matches an item whose
      container path contains that node, so a folder search includes its
      subfolders. That is a subtree scope, not a direct-children filter.

    Every caller-supplied expression is grouped before anything is ANDed onto it.
    ``where="OTName:a OR OTName:b"`` with a folder scope has to become
    ``(OTName:a OR OTName:b) AND OTLocation:2000``; without the parentheses the
    scope binds to the second branch alone and the search quietly returns hits from
    the whole repository. The free-text term is grouped for the same reason: it is
    LQL too, and a caller is allowed to send ``contract OR agreement``.
    """
    clauses: list[str] = []
    if where:
        clauses.append(_grouped(where.strip()))
    if query:
        clauses.append(_grouped(query.strip()))
    if parent_id is not None:
        clauses.append(f"OTLocation:{parent_id}")
    return " AND ".join(clause for clause in clauses if clause) or None


def _grouped(expression: str) -> str:
    """Parenthesise an expression that carries a top-level ``OR``."""
    return f"({expression})" if _has_top_level_or(expression) else expression


def _has_top_level_or(text: str) -> bool:
    lowered = text.lower()
    return " or " in lowered or "||" in lowered


def modify_date_clause(from_date: str, to_date: str, template: str) -> str:
    """The modified-date clause for one bounded delta window.

    No date-range region is documented anywhere in the 26.4 REST specification, so
    this follows the region name and calendar-date form OpenText's own LQL material
    uses - ``OTModifyDate``, ``YYYYMMDD``, the ``QLRANGE`` operator - and remains an
    assumption until a live instance confirms it. That is exactly why the template
    is configuration (``CSM_SYNC_DELTA_WHERE``) and why the sync pass treats an
    unreadable answer as "unknown" rather than "nothing changed".
    """
    # Substituted, not formatted: the template carries LQL braces around the
    # region name, which str.format would try to read as a field.
    return template.replace("{from_date}", from_date).replace("{to_date}", to_date)


def _as_date(value: str) -> str:
    """The ``YYYY-MM-DD`` form an OpenAPI ``format: date`` parameter wants."""
    text = value.strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    digits = "".join(ch for ch in text if ch.isdigit())
    if len(digits) >= 8:
        return f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
    return text


def _rendition_envelope(payload: Any) -> str:
    """Name the envelope a rendition list arrived in, for the debug log."""
    if not isinstance(payload, dict):
        return "not-an-object"
    results = payload.get("results")
    if isinstance(results, dict):
        data = results.get("data")
        if isinstance(data, list):
            return "results.data[]"
        if isinstance(data, dict):
            return "results.data{}"
    if isinstance(results, list):
        return "results[]"
    if isinstance(payload.get("data"), list):
        return "data[]"
    return "unrecognised"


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
    "modify_date_clause",
    "node_from",
    "node_items",
    "paging_info",
    "rendition_items",
    "require_results_envelope",
    "single",
    "unwrap",
]
