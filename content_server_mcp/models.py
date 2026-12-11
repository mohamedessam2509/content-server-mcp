"""Typed models for what the connector moves around.

These are deliberately plain dataclasses with ``to_dict``: MCP tool results are
JSON, the mirror is SQLite, and both want dicts. Keeping one canonical shape
means the permission layer, the store and the tool handlers all agree on field
names, which is where connector code usually rots.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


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

    ``name`` is the user or group name, ``kind`` is ``user``, ``group`` or
    ``public``, and ``rights`` are lower-cased Content Server right names
    (``see``, ``see_contents``, ``edit_attributes``, ...).
    """

    name: str
    kind: str
    rights: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "kind": self.kind, "rights": list(self.rights)}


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
    node_id: int
    event_type: str
    occurred_at: str
    user: str | None = None
    version_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return _clean(
            {
                "node_id": self.node_id,
                "event_type": self.event_type,
                "occurred_at": self.occurred_at,
                "user": self.user,
                "version_number": self.version_number,
            }
        )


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


@dataclass
class SyncStats:
    mode: str = "incremental"
    started_at: str = ""
    finished_at: str | None = None
    scanned: int = 0
    added: int = 0
    updated: int = 0
    deleted: int = 0
    pages: int = 0
    errors: list[str] = field(default_factory=list)
    complete: bool = True
    cursor: str | None = None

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
                "pages": self.pages,
                "errors": self.errors,
                "complete": self.complete,
                "cursor": self.cursor,
            }
        )
