"""Typed models for what the connector moves around.

These are deliberately plain dataclasses with ``to_dict``: MCP tool results are
JSON, the mirror is SQLite, and both want dicts. Keeping one canonical shape
means the permission layer, the store and the tool handlers all agree on field
names, which is where connector code usually rots.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .audit_labels import label_for


def _clean(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if value is not None}


@dataclass(frozen=True)
class Node:
    """A Content Server node, reduced to what an agent can use."""

    id: int
    name: str
    type: int = 0
    subtype: int = 0
    parent_id: int | None = None
    mime_type: str | None = None
    size: int | None = None
    modified_at: str | None = None
    created_at: str | None = None
    owner: str | None = None
    description: str | None = None
    version_count: int | None = None
    container: bool = False

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "id": self.id,
                "name": self.name,
                "type": self.type,
                "subtype": self.subtype,
                "parent_id": self.parent_id,
                "mime_type": self.mime_type,
                "size": self.size,
                "modified_at": self.modified_at,
                "created_at": self.created_at,
                "owner": self.owner,
                "description": self.description,
                "version_count": self.version_count,
                "container": self.container,
            }
        )


@dataclass(frozen=True)
class NodeVersion:
    node_id: int
    version_number: int
    name: str | None = None
    description: str | None = None
    created_at: str | None = None
    created_by: str | None = None
    owner_id: int | None = None
    size: int | None = None
    mime_type: str | None = None
    rendition_types: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "node_id": self.node_id,
                "version_number": self.version_number,
                "name": self.name,
                "description": self.description,
                "created_at": self.created_at,
                "created_by": self.created_by,
                "owner_id": self.owner_id,
                "size": self.size,
                "mime_type": self.mime_type,
                "rendition_types": list(self.rendition_types),
            }
        )


@dataclass(frozen=True)
class Rendition:
    node_id: int
    version_number: int
    rendition_type: str
    mime_type: str | None = None
    size: int | None = None
    created_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "node_id": self.node_id,
                "version_number": self.version_number,
                "rendition_type": self.rendition_type,
                "mime_type": self.mime_type,
                "size": self.size,
                "created_at": self.created_at,
            }
        )


@dataclass(frozen=True)
class PermissionEntry:
    """One ACL entry as Content Server stores it.

    Content Server 26.4 returns an entry as ``{"permissions": "see,see_contents",
    "right_id": 12, "type": "owner"}``: the rights are a comma separated string,
    the member is an **id**, and no member name is included. ``right_id`` is
    therefore the reliable handle and is what the mirror matches on; ``name`` is
    kept because it is what an operator and a log line can read, and because a
    deployment that expands the entry upstream can still supply it. When the
    upstream does not send a name, ``name`` falls back to the numeric id.

    ``kind`` is kept exactly as Content Server sends it: ``owner``, ``group``,
    ``public`` or ``custom``, the four values the 26.4 schema enumerates. It is
    not collapsed to "user", because an owner grant and an explicitly assigned
    grant are different things and a log line that cannot tell them apart is a log
    line an operator cannot act on. ``rights`` are lower-cased Content Server
    right names (``see``, ``see_contents``, ...).
    """

    name: str
    kind: str
    rights: tuple[str, ...] = ()
    right_id: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "name": self.name,
                "kind": self.kind,
                "rights": list(self.rights),
                "right_id": self.right_id,
            }
        )


@dataclass(frozen=True)
class SearchPage:
    nodes: tuple[Node, ...]
    total: int | None = None
    page: int = 1
    limit: int = 100
    has_more: bool = False
    next_page: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "nodes": [node.to_dict() for node in self.nodes],
                "total": self.total,
                "page": self.page,
                "limit": self.limit,
                "has_more": self.has_more,
                "next_page": self.next_page,
            }
        )


@dataclass(frozen=True)
class AuditEvent:
    """One audit row.

    Content Server 26.4 returns ``{"audit_date", "event_type", "id", "user_id",
    "target_user_id", "audit_name", ...}``. Three things are easy to get wrong and
    are pinned here:

    * ``id`` is **the node the record belongs to**, not an event id ("The node ID
      (which these audit records belong to)"). It is never used as an event id.
    * ``event_type`` is an integer whose enum the specification does not publish,
      so it is passed through as an integer rather than mapped to a name this
      connector cannot verify.
    * the actor is a user **id**; ``audit_name`` is the separate human-readable
      audit name and is kept apart from it.

    The 26.4 audit row carries no unique event id, so none is invented.

    ``event_type_label`` is an optional convenience: the Content Server 26.4
    specification publishes no enum for ``event_type``, and the labels come from
    the OpenText System Administration Guide (see :mod:`audit_labels`). It is
    only added when the caller asks for it, an unlisted code gets no label, and
    the integer is always present and always the authoritative value.
    """

    node_id: int
    event_type: int | None
    occurred_at: str
    user: str | None = None
    version_number: int | None = None
    audit_name: str | None = None

    def to_dict(self, *, include_label: bool = False) -> dict[str, Any]:
        payload = _clean(
            {
                "node_id": self.node_id,
                "event_type": self.event_type,
                "occurred_at": self.occurred_at,
                "user": self.user,
                "version_number": self.version_number,
                "audit_name": self.audit_name,
            }
        )
        if include_label:
            label = label_for(self.event_type)
            if label is not None:
                payload["event_type_label"] = label
        return payload


@dataclass(frozen=True)
class AuditListing:
    """One page of audit rows, with whether it is the whole trail.

    The upstream call is paged (``page`` and ``limit``, paging under
    ``collection.paging``) and its date filters are dates, so an answer that returned
    a page and called it the trail let a caller read a window as complete when rows
    were still on later pages. ``complete`` means *everything the server holds for
    this window is in* ``events``: a page with more behind it, a record nothing could
    read, and an empty page under a non-zero total are all incomplete, each with a
    ``reason`` a caller can act on.
    """

    events: tuple[AuditEvent, ...]
    page: int
    limit: int
    total: int | None
    has_more: bool
    next_page: int | None
    complete: bool
    reason: str | None = None


@dataclass(frozen=True)
class RenditionFile:
    node_id: int
    version_number: int
    rendition_type: str
    path: str
    mime_type: str | None
    bytes_written: int
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "node_id": self.node_id,
                "version_number": self.version_number,
                "rendition_type": self.rendition_type,
                "path": self.path,
                "mime_type": self.mime_type,
                "bytes": self.bytes_written,
                "sha256": self.sha256,
            }
        )


@dataclass(frozen=True)
class ChangeRecord:
    """One row of the mirror's change log - what an agent can poll cheaply."""

    seq: int
    node_id: int
    kind: str  # added | updated | deleted
    at: str
    source: str  # sync strategy that produced it

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "node_id": self.node_id,
            "kind": self.kind,
            "at": self.at,
            "source": self.source,
        }


@dataclass(frozen=True)
class VersionHistory:
    """A version listing plus whether it is the whole listing.

    ``complete=False`` means the walk stopped at a page limit or could not tell
    whether more pages existed. That matters more than it sounds: the last entry of a
    partial listing is not the latest version, so a caller that takes ``versions[-1]``
    as "latest" downloads the wrong document version while reporting success.
    """

    versions: tuple[NodeVersion, ...]
    complete: bool = True
    reason: str | None = None

    @property
    def latest(self) -> NodeVersion | None:
        """The newest version, or ``None`` when the listing cannot establish it."""
        if not self.complete or not self.versions:
            return None
        return self.versions[-1]


@dataclass
class SyncStats:
    mode: str = "incremental"
    started_at: str = ""
    finished_at: str | None = None
    scanned: int = 0
    added: int = 0
    updated: int = 0
    deleted: int = 0
    moved: int = 0
    unverified: int = 0
    out_of_scope: int = 0
    pages: int = 0
    errors: list[str] = field(default_factory=list)
    complete: bool = True
    cursor: str | None = None
    cursor_to: str | None = None
    window: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "mode": self.mode,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "scanned": self.scanned,
                "added": self.added,
                "updated": self.updated,
                "deleted": self.deleted,
                "moved": self.moved,
                "unverified": self.unverified,
                "out_of_scope": self.out_of_scope,
                "pages": self.pages,
                "errors": self.errors,
                "complete": self.complete,
                "cursor": self.cursor,
                "cursor_to": self.cursor_to,
                "window": self.window,
            }
        )
