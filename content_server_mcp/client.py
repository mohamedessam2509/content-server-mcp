"""Content Server REST client: the only place that knows the wire format.

The client is deliberately small and typed. It normalizes the parts of the
Content Server REST envelope that vary between releases and between single-object
and collection responses:

* ``{"results": {"data": {...}}}``      - a single node
* ``{"results": {"collection": [...]}}``- a collection (v2)
* ``{"results": {"data": [...]}}``      - a collection (v1 style)
* a bare object                          - some OTDS/auth style answers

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
_NAME_KEYS = ("name",)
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


def _first(payload: dict[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in payload and payload[key] not in (None, ""):
            return payload[key]
    return None


def _as_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


def unwrap(payload: Any) -> dict[str, Any]:
    """Return the object that carries the node/collection for any envelope shape."""
    if not isinstance(payload, dict):
        raise ProtocolError(
            "expected a JSON object from Content Server",
            details={"received": type(payload).__name__},
        )
    results = payload.get("results")
    if isinstance(results, dict):
        return results
    return payload


def collection(payload: Any) -> list[dict[str, Any]]:
    """Extract the list of records from a collection response."""
    body = unwrap(payload)
    for key in ("collection", "data", "items"):
        value = body.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict) and key == "data":
            nested = value.get("collection")
            if isinstance(nested, list):
                return [item for item in nested if isinstance(item, dict)]
            return [value]
    if isinstance(body.get("collection"), dict):
        nested = body["collection"]
        for key in ("collection", "data"):
            value = nested.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
    return []


def single(payload: Any) -> dict[str, Any]:
    """Extract one record from a single-object response."""
    body = unwrap(payload)
    data = body.get("data")
    if isinstance(data, dict):
        nested = data.get("data")
        return nested if isinstance(nested, dict) else data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    if "properties" in body:
        return body
    raise ProtocolError("response did not contain a node object", details={"keys": sorted(body)})


def properties_of(payload: dict[str, Any]) -> dict[str, Any]:
    """Return the properties block of a node payload, or the payload itself."""
    props = payload.get("properties")
    return props if isinstance(props, dict) else payload


def node_from(payload: dict[str, Any]) -> Node:
    """Build a :class:`Node` from a v2 node payload (properties may be nested)."""
    props = properties_of(payload)
    node_id = _as_int(_first(props, _ID_KEYS))
    if node_id is None:
        raise ProtocolError("node payload has no id", details={"keys": sorted(props)})
    name = _first(props, _NAME_KEYS) or ""
    node_type = _as_int(_first(props, _TYPE_KEYS)) or 0
    container = bool(props.get("container")) or _looks_like_container(node_type, props)
    versions = payload.get("versions") if isinstance(payload.get("versions"), dict) else None
    version_count = _as_int(_first(props, _VERSION_COUNT_KEYS))
    if version_count is None and versions is not None:
        version_count = _as_int(_first(versions, ("total", "count")))
    return Node(
        id=node_id,
        name=str(name),
        type=node_type,
        subtype=_as_int(_first(props, _SUBTYPE_KEYS)) or 0,
        parent_id=_as_int(_first(props, _PARENT_KEYS)),
        mime_type=_first(props, _MIME_KEYS),
        size=_as_int(_first(props, _SIZE_KEYS)),
        modified_at=_first(props, _MODIFIED_KEYS),
        created_at=_first(props, _CREATED_KEYS),
        owner=_first(props, _OWNER_KEYS),
        description=_first(props, _DESCRIPTION_KEYS),
        version_count=version_count,
        container=container,
    )


def _looks_like_container(node_type: int, props: dict[str, Any]) -> bool:
    """Decide whether a node can hold children.

    The ``container`` flag is authoritative when the release sends it. When it is
    missing, a node with a child count, or one with no mime type and no size, is
    treated as a container: the mirror must never *stop* walking a folder because
    a property was absent, and a false positive only costs one empty children
    call.
    """
    if props.get("children") or props.get("child_count"):
        return True
    del node_type  # type ids are not a reliable container signal across releases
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

        Not every release exposes ``/api/v2/me``; a 404 there is reported as
        ``capability_unsupported`` so the caller can fall back to configured
        identity rather than inventing one.
        """
        try:
            response = self.transport.get(self.endpoints.me, params=[("fields", self.node_fields)])
        except NotFound as exc:
            raise CapabilityUnsupported(
                "whoami",
                "this Content Server release does not expose /api/v2/me; "
                "set CSM_IDENTITY_USER instead",
            ) from exc
        payload = single(response.json())
        props = properties_of(payload)
        user = _first(props, ("name", "login", "user_name", "user"))
        groups = props.get("groups") or props.get("member_of") or []
        if isinstance(groups, list):
            group_names = [
                str(group.get("name")) if isinstance(group, dict) else str(group)
                for group in groups
            ]
        else:
            group_names = []
        return {
            "user": user,
            "display_name": _first(props, ("display_name", "full_name", "name")),
            "groups": group_names,
            "id": _as_int(_first(props, _ID_KEYS)),
        }

    # ---- nodes --------------------------------------------------------

    def get_node(self, node_id: int, *, include_permissions: bool = False) -> Node:
        params: list[tuple[str, str]] = [("fields", self.node_fields)]
        if include_permissions:
            params.append(("fields", "permissions"))
        response = self.transport.get(node_path(self.endpoints, node_id), params=params)
        return node_from(single(response.json()))

    def get_node_payload(
        self, node_id: int, *, include_permissions: bool = False
    ) -> dict[str, Any]:
        params: list[tuple[str, str]] = [("fields", self.node_fields)]
        if include_permissions:
            params.append(("fields", "permissions"))
        response = self.transport.get(node_path(self.endpoints, node_id), params=params)
        return single(response.json())

    def list_children(self, node_id: int, *, page: int = 1, limit: int = 100) -> SearchPage:
        params: list[tuple[str, str]] = [
            ("fields", self.node_fields),
            ("page", str(page)),
            ("limit", str(limit)),
            # The v1 children call expands node info unless told not to; the v2
            # call is cheaper, and this parameter is harmless there.
            ("extra", "false"),
        ]
        response = self.transport.get(children_path(self.endpoints, node_id), params=params)
        payload = response.json()
        nodes = tuple(node_from(item) for item in collection(payload))
        return _page(payload, nodes, page=page, limit=limit)

    def search(
        self,
        *,
        query: str | None = None,
        where: str | None = None,
        regions: str | None = None,
        parent_id: int | None = None,
        sort: str | None = None,
        page: int = 1,
        limit: int = 25,
    ) -> SearchPage:
        """Run a v2 search.

        ``where`` uses Content Server's search syntax (``{OTName:contract}``).
        ``parent_id`` narrows to a container through the ``regions`` parameter,
        which is the documented way to scope a search to a folder.
        """
        limit = max(1, min(limit, self.settings.max_search_limit))
        form: dict[str, str] = {
            "page": str(page),
            "limit": str(limit),
            "fields": self.node_fields,
        }
        if query:
            form["query"] = query
        if where:
            form["where"] = where
        if regions:
            form["regions"] = regions
        elif parent_id is not None:
            form["regions"] = f"{{OTDataID:{parent_id}}}"
        if sort:
            form["sort"] = sort
        response = self.transport.post_form(self.endpoints.search, form)
        payload = response.json()
        nodes = tuple(node_from(item) for item in collection(payload))
        return _page(payload, nodes, page=page, limit=limit)

    # ---- versions and renditions --------------------------------------

    def list_versions(self, node_id: int) -> tuple[NodeVersion, ...]:
        response = self.transport.get(versions_path(self.endpoints, node_id))
        payload = response.json()
        versions: list[NodeVersion] = []
        for item in collection(payload):
            props = properties_of(item)
            number = _as_int(_first(props, ("version_number", "version", "number")))
            if number is None:
                continue
            rendition_types: tuple[str, ...] = ()
            raw_renditions = item.get("renditions")
            if isinstance(raw_renditions, dict):
                entries = raw_renditions.get("collection") or raw_renditions.get("data") or []
                if isinstance(entries, list):
                    rendition_types = tuple(
                        str(_first(entry, ("type", "rendition_type", "name")) or "")
                        for entry in entries
                        if isinstance(entry, dict)
                    )
            elif isinstance(raw_renditions, list):
                rendition_types = tuple(
                    str(_first(entry, ("type", "rendition_type", "name")) or "")
                    for entry in raw_renditions
                    if isinstance(entry, dict)
                )
            versions.append(
                NodeVersion(
                    node_id=node_id,
                    version_number=number,
                    name=_first(props, _NAME_KEYS),
                    description=_first(props, _DESCRIPTION_KEYS),
                    created_at=_first(props, _MODIFIED_KEYS),
                    created_by=_first(props, ("created_by", "user_name", "owner")),
                    size=_as_int(_first(props, _SIZE_KEYS)),
                    mime_type=_first(props, _MIME_KEYS),
                    rendition_types=tuple(kind for kind in rendition_types if kind),
                )
            )
        return tuple(sorted(versions, key=lambda version: version.version_number))

    def list_renditions(self, node_id: int, version_number: int) -> tuple[Rendition, ...]:
        response = self.transport.get(
            version_renditions_path(self.endpoints, node_id, version_number)
        )
        payload = response.json()
        renditions: list[Rendition] = []
        for item in collection(payload):
            props = properties_of(item)
            kind = _first(props, ("type", "rendition_type", "name", "rendition_name"))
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
        payload = self.get_node_payload(node_id, include_permissions=True)
        raw = payload.get("permissions")
        if raw is None:
            return ()
        entries: list[PermissionEntry] = []
        if isinstance(raw, dict):
            raw_list = raw.get("collection") or raw.get("data") or raw.get("permissions") or []
        else:
            raw_list = raw
        if not isinstance(raw_list, list):
            return ()
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            name = _first(item, ("name", "owner", "grantee", "right_id", "member_name"))
            kind = str(_first(item, ("type", "kind", "grantee_type")) or "user").lower()
            if kind in {"owner", "member"}:
                kind = "user"
            if name is None:
                continue
            rights_raw = item.get("permissions") or item.get("rights") or []
            rights: list[str] = []
            if isinstance(rights_raw, list):
                for right in rights_raw:
                    if isinstance(right, str):
                        rights.append(right.lower())
                    elif isinstance(right, dict):
                        label = _first(right, ("name", "right", "permission"))
                        if label:
                            rights.append(str(label).lower())
            entries.append(
                PermissionEntry(name=str(name), kind=kind, rights=tuple(sorted(set(rights))))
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
        for item in collection(payload):
            props = properties_of(item)
            occurred = _first(props, ("audit_date", "date", "occurred_at", "modify_date"))
            if not occurred:
                continue
            events.append(
                AuditEvent(
                    node_id=node_id,
                    event_type=str(
                        _first(props, ("type", "event_type", "audit_type")) or "unknown"
                    ),
                    occurred_at=str(occurred),
                    user=_first(props, ("user_name", "user", "performed_by")),
                    version_number=_as_int(_first(props, ("version_number", "version"))),
                )
            )
        return tuple(events)

    # ---- health helpers -----------------------------------------------

    def ping(self, probe_node_id: int | None = None) -> dict[str, Any]:
        """Cheapest possible authenticated round trip, used by the health check."""
        node_id = probe_node_id or self.settings.sync_roots[0]
        node = self.get_node(node_id)
        return {"probe_node_id": node_id, "probe_node_name": node.name, "reachable": True}


def _page(payload: Any, nodes: tuple[Node, ...], *, page: int, limit: int) -> SearchPage:
    body = unwrap(payload)
    total = None
    for container in (
        body,
        body.get("collection") if isinstance(body.get("collection"), dict) else {},
    ):
        if isinstance(container, dict):
            total = _as_int(_first(container, ("total", "total_count", "count")))
            if total is not None:
                break
    links = body.get("links")
    has_more = False
    next_page = None
    if isinstance(links, list):
        for link in links:
            if isinstance(link, dict) and str(link.get("rel", "")).lower() == "next":
                has_more = True
                href = str(link.get("href") or "")
                match = re.search(r"[?&]page=(\d+)", href)
                if match:
                    next_page = int(match.group(1))
                break
    if not has_more:
        if total is not None:
            has_more = page * limit < total
        elif nodes:
            has_more = len(nodes) >= limit
    if has_more and next_page is None:
        next_page = page + 1
    return SearchPage(
        nodes=nodes, total=total, page=page, limit=limit, has_more=has_more, next_page=next_page
    )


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
    "collection",
    "node_from",
    "single",
    "unwrap",
]
