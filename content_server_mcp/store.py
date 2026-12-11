"""SQLite mirror: nodes, mirrored ACLs, a change log, and sync state.

Why a mirror at all, when Content Server is the source of truth? Three reasons,
all of them about an agent's experience rather than convenience:

* **Cheap paging.** ``cs_local_search`` answers over metadata in milliseconds,
  so an agent can ask "what do we have about X" without a 4-second upstream
  search on a slow CS instance.
* **A change log.** ``cs_changes`` lets a client poll "what changed since seq
  1024" instead of re-reading a tree.
* **Deletion memory.** Content Server has no cheap "what disappeared" answer in
  search, so the mirror keeps tombstones.

The mirror is metadata plus ACLs only. It never stores document bodies. Every
row keeps the ACL it was synced with and when, so the permission layer can fail
closed on a stale ACL instead of trusting an old copy.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # POSIX file locking; absent on Windows, where the in-process lock still holds
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]

from .errors import MirrorBindingMismatch, SyncBusy
from .models import ChangeRecord, Node, PermissionEntry

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

LOCAL_SEARCH_MAX_LIMIT = 200
"""Rows one local search query returns at most.

The service asks for one row more than the page it will show, because that is how
it establishes whether a continuation exists. Capping the store at the page size
made the lookahead row unreachable at the maximum page size, so a full page at the
cap reported itself as the whole match set.
"""

LOCAL_SEARCH_LOOKAHEAD = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    type          INTEGER NOT NULL DEFAULT 0,
    subtype       INTEGER NOT NULL DEFAULT 0,
    parent_id     INTEGER,
    mime_type     TEXT,
    size          INTEGER,
    modified_at   TEXT,
    created_at    TEXT,
    owner         TEXT,
    description   TEXT,
    version_count INTEGER,
    container     INTEGER NOT NULL DEFAULT 0,
    deleted       INTEGER NOT NULL DEFAULT 0,
    deleted_at    TEXT,
    acl_json      TEXT,
    acl_synced_at TEXT,
    synced_at     TEXT NOT NULL,
    source        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS nodes_parent ON nodes(parent_id);
CREATE INDEX IF NOT EXISTS nodes_modified ON nodes(modified_at);
CREATE INDEX IF NOT EXISTS nodes_deleted ON nodes(deleted);

CREATE TABLE IF NOT EXISTS changes (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id INTEGER NOT NULL,
    kind    TEXT NOT NULL,
    at      TEXT NOT NULL,
    source  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS changes_at ON changes(at);

CREATE TABLE IF NOT EXISTS sync_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_passes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    mode        TEXT NOT NULL,
    strategy    TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    scanned     INTEGER NOT NULL DEFAULT 0,
    added       INTEGER NOT NULL DEFAULT 0,
    updated     INTEGER NOT NULL DEFAULT 0,
    deleted     INTEGER NOT NULL DEFAULT 0,
    pages       INTEGER NOT NULL DEFAULT 0,
    complete    INTEGER NOT NULL DEFAULT 0,
    errors      TEXT NOT NULL DEFAULT '[]',
    cursor      TEXT
);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    name, description, owner,
    content='nodes', content_rowid='id', tokenize='unicode61'
);
CREATE TRIGGER IF NOT EXISTS nodes_ai AFTER INSERT ON nodes BEGIN
    INSERT INTO nodes_fts(rowid, name, description, owner)
    VALUES (new.id, new.name, coalesce(new.description, ''), coalesce(new.owner, ''));
END;
CREATE TRIGGER IF NOT EXISTS nodes_ad AFTER DELETE ON nodes BEGIN
    INSERT INTO nodes_fts(nodes_fts, rowid, name, description, owner)
    VALUES ('delete', old.id, old.name, coalesce(old.description, ''), coalesce(old.owner, ''));
END;
CREATE TRIGGER IF NOT EXISTS nodes_au AFTER UPDATE ON nodes BEGIN
    INSERT INTO nodes_fts(nodes_fts, rowid, name, description, owner)
    VALUES ('delete', old.id, old.name, coalesce(old.description, ''), coalesce(old.owner, ''));
    INSERT INTO nodes_fts(rowid, name, description, owner)
    VALUES (new.id, new.name, coalesce(new.description, ''), coalesce(new.owner, ''));
END;
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class NodeRow:
    node: Node
    deleted: bool
    acl: tuple[PermissionEntry, ...]
    acl_synced_at: str | None
    synced_at: str


BINDING_KEY = "mirror_binding"


class Store:
    """SQLite-backed metadata mirror.

    A mirror belongs to one repository, one root scope, one permission mode and
    one principal: its rows are that deployment's cached metadata and ACLs. Opening
    the same file for a different server - or with a different mirrored identity -
    would evaluate one deployment's cached grants for another, so the store is
    bound on first open and refuses a file bound to something else. The operator
    gets a refusal naming the difference, not a silently shared mirror.
    """

    def __init__(self, path: str, *, binding: dict[str, Any] | None = None) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.executescript(_SCHEMA)
        self.fts_available = self._enable_fts()
        self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        if binding is not None:
            self._bind(binding)

    def _enable_fts(self) -> bool:
        try:
            self._conn.executescript(_FTS_SCHEMA)
            return True
        except sqlite3.OperationalError as exc:  # pragma: no cover - build dependent
            logger.warning("SQLite FTS5 is unavailable (%s); local search falls back to LIKE", exc)
            return False

    def close(self) -> None:
        self._conn.close()

    # ---- binding ------------------------------------------------------

    def _bind(self, binding: dict[str, Any]) -> None:
        """Record what this mirror belongs to, or refuse a file bound elsewhere.

        Written once, on first open, and compared on every later open. A
        difference in any field is a refusal: the file carries tombstones and ACLs
        that describe the deployment that wrote them, and reusing them for another
        server or another principal would answer questions about one deployment
        from another deployment's data.
        """
        stored = self.get_state(BINDING_KEY)
        wanted = _canonical_binding(binding)
        if stored is None:
            self.set_state(BINDING_KEY, json.dumps(wanted, sort_keys=True))
            return
        try:
            existing = json.loads(stored)
        except json.JSONDecodeError:
            raise MirrorBindingMismatch(
                f"the mirror at {self.path} carries an unreadable binding record",
                details={"path": self.path},
            ) from None
        if not isinstance(existing, dict):
            raise MirrorBindingMismatch(
                f"the mirror at {self.path} carries an unreadable binding record",
                details={"path": self.path},
            )
        differences = {
            field: {"mirror": existing.get(field), "requested": wanted.get(field)}
            for field in sorted(set(existing) | set(wanted))
            if existing.get(field) != wanted.get(field)
        }
        if differences:
            fields = ", ".join(sorted(differences))
            raise MirrorBindingMismatch(
                f"the mirror at {self.path} was opened for a different deployment "
                f"({fields} differ); refusing to reuse it",
                details={"path": self.path, "differences": differences},
            )

    def binding(self) -> dict[str, Any] | None:
        stored = self.get_state(BINDING_KEY)
        if stored is None:
            return None
        try:
            parsed = json.loads(stored)
        except json.JSONDecodeError:  # pragma: no cover - written by _bind
            return None
        return parsed if isinstance(parsed, dict) else None

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # ---- nodes --------------------------------------------------------

    def upsert_node(
        self,
        node: Node,
        *,
        source: str,
        acl: Sequence[PermissionEntry] | None = None,
        acl_synced_at: str | None = None,
        revive: bool = True,
        index_hit: bool = False,
        not_before: str | None = None,
    ) -> str:
        """Insert or update a node. Returns ``added``, ``updated`` or ``unchanged``.

        ``revive=False`` refuses to clear a tombstone. A node that is already
        mirrored as deleted is only brought back by a live read or a live listing,
        never by an indexed search hit: the search index lags the node, so a hit
        can describe a document that was deleted after it was indexed, and
        reviving on it would resurrect a row the mirror already knows is gone.
        """
        now = utc_now()
        acl_json = json.dumps([entry.to_dict() for entry in acl]) if acl is not None else None
        with self.transaction() as conn:
            # The read that decides "may this row be revived" happens inside the
            # write transaction, and the UPDATE itself refuses a tombstoned row.
            # A check made before BEGIN IMMEDIATE can be overtaken: another writer
            # tombstones the row after the check, then this unconditional UPDATE
            # clears the tombstone and reports a deleted document as live. Doing
            # both here means a concurrent tombstone either lands first (and this
            # write becomes a no-op) or lands after (and wins).
            existing = conn.execute(
                "SELECT name, type, subtype, parent_id, mime_type, size, modified_at, created_at, "
                "owner, description, version_count, container, deleted, acl_json "
                "FROM nodes WHERE id=?",
                (node.id,),
            ).fetchone()
            if existing is not None and existing["deleted"] and not revive:
                return "unchanged"
            if (
                existing is not None
                and index_hit
                and _is_older(node.modified_at, existing["modified_at"])
            ):
                # A search hit is indexed data, so it can describe a node as it was
                # before a later change. Overwriting the newer mirrored row with it
                # would move the mirror backwards.
                return "unchanged"
            if (
                existing is None
                and index_hit
                and not_before
                and _is_older(node.modified_at, not_before)
            ):
                # An indexed row that predates the window it arrived in describes a
                # node the mirror has never had - most likely one that was deleted
                # after it was indexed. Inserting it would resurrect it as live.
                return "unchanged"
            if existing is None:
                conn.execute(
                    "INSERT INTO nodes (id, name, type, subtype, parent_id, mime_type, size, "
                    "modified_at, created_at, owner, description, version_count, container, "
                    "deleted, acl_json, acl_synced_at, synced_at, source) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?)",
                    (
                        node.id,
                        node.name,
                        node.type,
                        node.subtype,
                        node.parent_id,
                        node.mime_type,
                        node.size,
                        node.modified_at,
                        node.created_at,
                        node.owner,
                        node.description,
                        node.version_count,
                        1 if node.container else 0,
                        acl_json,
                        acl_synced_at or (now if acl is not None else None),
                        now,
                        source,
                    ),
                )
                self._append_change(conn, node.id, "added", now, source)
                return "added"

            # Every field the mirror reports is compared. Leaving one out is how a real
            # change went unrecorded: a document whose type, subtype, version count or
            # creation time moved kept its old row and produced no change record, so
            # cs_changes never told anyone it had changed.
            changed = (
                existing["name"] != node.name
                or existing["type"] != node.type
                or existing["subtype"] != node.subtype
                or existing["parent_id"] != node.parent_id
                or existing["mime_type"] != node.mime_type
                or existing["size"] != node.size
                or existing["modified_at"] != node.modified_at
                or existing["created_at"] != node.created_at
                or existing["owner"] != node.owner
                or existing["description"] != node.description
                or existing["version_count"] != node.version_count
                or bool(existing["container"]) != bool(node.container)
                or bool(existing["deleted"])
                or (acl_json is not None and existing["acl_json"] != acl_json)
            )
            cursor = conn.execute(
                "UPDATE nodes SET name=?, type=?, subtype=?, parent_id=?, mime_type=?, size=?, "
                "modified_at=?, created_at=?, owner=?, description=?, version_count=?, "
                "container=?, deleted=0, deleted_at=NULL, "
                "acl_json=coalesce(?, acl_json), "
                "acl_synced_at=CASE WHEN ? IS NOT NULL THEN ? ELSE acl_synced_at END, "
                "synced_at=?, source=? WHERE id=? AND (? OR deleted=0)",
                (
                    node.name,
                    node.type,
                    node.subtype,
                    node.parent_id,
                    node.mime_type,
                    node.size,
                    node.modified_at,
                    node.created_at,
                    node.owner,
                    node.description,
                    node.version_count,
                    1 if node.container else 0,
                    acl_json,
                    acl_json,
                    acl_synced_at or now,
                    now,
                    source,
                    node.id,
                    1 if revive else 0,
                ),
            )
            if cursor.rowcount == 0:
                # A concurrent writer tombstoned this row after the read above; the
                # tombstone wins and this write does nothing.
                return "unchanged"
            if changed:
                self._append_change(conn, node.id, "updated", now, source)
            return "updated" if changed else "unchanged"

    def mark_deleted(self, node_id: int, *, source: str) -> bool:
        """Tombstone a node. Returns True when this call changed the row."""
        now = utc_now()
        with self.transaction() as conn:
            row = conn.execute("SELECT deleted FROM nodes WHERE id=?", (node_id,)).fetchone()
            if row is None or row["deleted"]:
                return False
            conn.execute(
                "UPDATE nodes SET deleted=1, deleted_at=?, synced_at=?, source=? WHERE id=?",
                (now, now, source, node_id),
            )
            self._append_change(conn, node_id, "deleted", now, source)
        return True

    @contextmanager
    def sync_writer_lock(self, *, timeout_seconds: float = 30.0) -> Iterator[None]:
        """Serialize sync writers for this database, across processes.

        The in-process lock stops two passes in one process. It does nothing about a
        cron pass and an agent-triggered pass in two processes sharing one file:
        SQLite serializes individual statements, not a pass, so the second writer's
        reads can interleave with the first's writes and a tombstone can be
        overwritten by a stale read. A lock file next to the database closes that
        gap; the in-process lock stays because it is cheaper and covers threads.

        ``:memory:`` needs none (one process owns it) and platforms without
        ``fcntl`` fall back to the in-process lock, which is stated in the README
        rather than pretended away.
        """
        if fcntl is None or self.path == ":memory:":  # pragma: no cover - platform
            yield
            return
        lock_path = Path(f"{self.path}.sync.lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+")
        deadline = time.monotonic() + timeout_seconds
        try:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise SyncBusy(
                            f"another process is syncing {self.path} (waited "
                            f"{timeout_seconds}s for its lock)"
                        ) from None
                    time.sleep(0.05)
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def get_node(self, node_id: int, *, include_deleted: bool = False) -> NodeRow | None:
        query = "SELECT * FROM nodes WHERE id=?"
        if not include_deleted:
            query += " AND deleted=0"
        row = self._conn.execute(query, (node_id,)).fetchone()
        return _row_to_node_row(row) if row is not None else None

    def get_acl(self, node_id: int) -> tuple[tuple[PermissionEntry, ...], str | None]:
        row = self._conn.execute(
            "SELECT acl_json, acl_synced_at FROM nodes WHERE id=?", (node_id,)
        ).fetchone()
        if row is None:
            return (), None
        return _parse_acl(row["acl_json"]), row["acl_synced_at"]

    def set_acl(
        self, node_id: int, acl: Sequence[PermissionEntry], *, synced_at: str | None = None
    ) -> None:
        now = synced_at or utc_now()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE nodes SET acl_json=?, acl_synced_at=? WHERE id=?",
                (json.dumps([entry.to_dict() for entry in acl]), now, node_id),
            )

    def children_ids(self, parent_id: int) -> tuple[int, ...]:
        rows = self._conn.execute(
            "SELECT id FROM nodes WHERE parent_id=? AND deleted=0 ORDER BY name", (parent_id,)
        ).fetchall()
        return tuple(row["id"] for row in rows)

    def live_node_ids(self) -> tuple[int, ...]:
        rows = self._conn.execute("SELECT id FROM nodes WHERE deleted=0").fetchall()
        return tuple(row["id"] for row in rows)

    def in_scope(self, node_id: int, roots: Sequence[int]) -> bool | None:
        """Whether a node sits under one of the configured sync roots.

        The answer comes from the mirrored parent chain, so it is only as good as
        the mirror:

        * ``True``  - the chain reaches a root, so the node is in scope;
        * ``False`` - the chain reaches a node with no parent that is not a root,
          so the node has moved out of the configured subtree;
        * ``None``  - the chain leaves the mirror, so membership cannot be decided
          and the caller must not act as if it knew.
        """
        wanted = set(roots)
        current: int | None = node_id
        seen: set[int] = set()
        while current is not None:
            if current in wanted:
                return True
            if current in seen or len(seen) > 1000:
                return None
            seen.add(current)
            row = self._conn.execute(
                "SELECT parent_id FROM nodes WHERE id=?", (current,)
            ).fetchone()
            if row is None:
                return None
            parent = row["parent_id"]
            if parent is None:
                return False
            current = int(parent)
        return False

    def in_scope_from(self, parent_id: int | None, roots: Sequence[int]) -> bool | None:
        """Whether a node whose *current* parent is ``parent_id`` sits under a root.

        The mirrored chain of the node itself is not evidence: a node that moved is
        still stored under its old parent, so asking about the node answers a
        question about where it used to be. This walks up from the parent the server
        just reported.
        """
        if parent_id is None:
            return False
        return self.in_scope(parent_id, roots)

    def descendant_ids(self, node_id: int) -> tuple[int, ...]:
        """Every mirrored descendant of a node, depth first."""
        found: list[int] = []
        queue: list[int] = [node_id]
        seen: set[int] = set()
        while queue:
            current = queue.pop(0)
            for child in self.children_ids(current):
                if child in seen:
                    continue
                seen.add(child)
                found.append(child)
                queue.append(child)
        return tuple(found)

    def counts(self) -> dict[str, int]:
        row = self._conn.execute(
            "SELECT count(*) AS total, sum(deleted) AS deleted, sum(container) AS containers "
            "FROM nodes"
        ).fetchone()
        total = row["total"] or 0
        deleted = row["deleted"] or 0
        return {
            "nodes": total,
            "live": total - deleted,
            "deleted": deleted,
            "containers": row["containers"] or 0,
        }

    def local_search(
        self,
        query: str,
        *,
        limit: int = 25,
        offset: int = 0,
        include_deleted: bool = False,
    ) -> tuple[NodeRow, ...]:
        """Search mirrored metadata. FTS5 when available, LIKE as a fallback.

        ``offset`` lets a caller walk past rows it will not show. The permission gate
        has to run before a page is cut, so a caller that may not see the first rows
        of a match set needs the next ones rather than an empty answer.

        ``limit`` is capped at :data:`LOCAL_SEARCH_MAX_LIMIT` plus the one lookahead
        row the service asks for. The page a caller sees is the service's business;
        this cap only keeps one query from returning an unbounded number of rows.
        """
        limit = max(1, min(limit, LOCAL_SEARCH_MAX_LIMIT + LOCAL_SEARCH_LOOKAHEAD))
        offset = max(0, offset)
        deleted_clause = "" if include_deleted else " AND n.deleted=0"
        if not query.strip():
            # An empty query means "everything mirrored", which is what an agent
            # asking "what do we have" is actually asking.
            rows = self._conn.execute(
                f"SELECT n.* FROM nodes n WHERE 1=1{deleted_clause} "
                "ORDER BY n.name, n.id LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
            return tuple(_row_to_node_row(row) for row in rows)
        if self.fts_available:
            try:
                rows = self._conn.execute(
                    "SELECT n.* FROM nodes_fts f JOIN nodes n ON n.id=f.rowid "
                    f"WHERE nodes_fts MATCH ?{deleted_clause} "
                    "ORDER BY bm25(nodes_fts), n.id LIMIT ? OFFSET ?",
                    (_fts_query(query), limit, offset),
                ).fetchall()
                return tuple(_row_to_node_row(row) for row in rows)
            except sqlite3.OperationalError:
                logger.debug("FTS query failed for %r, falling back to LIKE", query)
        pattern = f"%{query}%"
        rows = self._conn.execute(
            "SELECT n.* FROM nodes n WHERE (n.name LIKE ? OR n.description LIKE ? "
            f"OR n.owner LIKE ?){deleted_clause} ORDER BY n.name, n.id LIMIT ? OFFSET ?",
            (pattern, pattern, pattern, limit, offset),
        ).fetchall()
        return tuple(_row_to_node_row(row) for row in rows)

    # ---- change log ---------------------------------------------------

    def _append_change(
        self, conn: sqlite3.Connection, node_id: int, kind: str, at: str, source: str
    ) -> int:
        cursor = conn.execute(
            "INSERT INTO changes (node_id, kind, at, source) VALUES (?,?,?,?)",
            (node_id, kind, at, source),
        )
        return int(cursor.lastrowid or 0)

    def append_change(self, node_id: int, kind: str, *, source: str) -> int:
        return self._append_change(self._conn, node_id, kind, utc_now(), source)

    def changes_since(self, seq: int, *, limit: int = 100) -> tuple[ChangeRecord, ...]:
        rows = self._conn.execute(
            "SELECT seq, node_id, kind, at, source FROM changes WHERE seq > ? ORDER BY seq LIMIT ?",
            (seq, max(1, min(limit, 1000))),
        ).fetchall()
        return tuple(
            ChangeRecord(
                seq=row["seq"],
                node_id=row["node_id"],
                kind=row["kind"],
                at=row["at"],
                source=row["source"],
            )
            for row in rows
        )

    def last_seq(self) -> int:
        row = self._conn.execute("SELECT coalesce(max(seq), 0) AS seq FROM changes").fetchone()
        return int(row["seq"])

    # ---- sync state ---------------------------------------------------

    def set_state(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO sync_state (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self._conn.execute("SELECT value FROM sync_state WHERE key=?", (key,)).fetchone()
        return row["value"] if row is not None else default

    def start_pass(self, stats: dict[str, Any]) -> int:
        """Open a pass record before the pass applies anything, and close abandoned ones.

        A record written only at the end describes a pass that may have died halfway
        with nothing recorded at all: the row that would say "this pass did not
        finish" was written by the code that never ran, so the mirror looked current.
        Opening the row first means a crash leaves a visible unfinished pass, and the
        next pass closes it as abandoned - which is a verified statement, because only
        one writer holds the lock at a time.
        """
        now = utc_now()
        with self.transaction() as conn:
            abandoned = conn.execute(
                "SELECT id, mode, started_at FROM sync_passes WHERE finished_at IS NULL"
            ).fetchall()
            for row in abandoned:
                conn.execute(
                    "UPDATE sync_passes SET finished_at=?, complete=0, errors=? WHERE id=?",
                    (
                        now,
                        json.dumps(
                            [
                                f"abandoned: the process stopped before this {row['mode']} pass "
                                f"finished (started {row['started_at']})"
                            ]
                        ),
                        row["id"],
                    ),
                )
            cursor = conn.execute(
                "INSERT INTO sync_passes (mode, strategy, started_at, finished_at, scanned, "
                "added, updated, deleted, pages, complete, errors, cursor) "
                "VALUES (?,?,?,NULL,0,0,0,0,0,0,'[]',NULL)",
                (
                    stats.get("mode", "incremental"),
                    stats.get("strategy", "search"),
                    stats.get("started_at") or now,
                ),
            )
            return int(cursor.lastrowid or 0)

    def finish_pass(self, pass_id: int, stats: dict[str, Any]) -> None:
        """Close a pass record opened by :meth:`start_pass` with what it did."""
        with self.transaction() as conn:
            conn.execute(
                "UPDATE sync_passes SET mode=?, strategy=?, finished_at=?, scanned=?, added=?, "
                "updated=?, deleted=?, pages=?, complete=?, errors=?, cursor=? WHERE id=?",
                (
                    stats.get("mode", "incremental"),
                    stats.get("strategy", "search"),
                    stats.get("finished_at"),
                    stats.get("scanned", 0),
                    stats.get("added", 0),
                    stats.get("updated", 0),
                    stats.get("deleted", 0),
                    stats.get("pages", 0),
                    1 if stats.get("complete") else 0,
                    json.dumps(stats.get("errors", [])),
                    stats.get("cursor"),
                    pass_id,
                ),
            )

    def record_pass(self, stats: dict[str, Any]) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO sync_passes (mode, strategy, started_at, finished_at, scanned, "
                "added, updated, deleted, pages, complete, errors, cursor) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    stats.get("mode", "incremental"),
                    stats.get("strategy", "search"),
                    stats.get("started_at"),
                    stats.get("finished_at"),
                    stats.get("scanned", 0),
                    stats.get("added", 0),
                    stats.get("updated", 0),
                    stats.get("deleted", 0),
                    stats.get("pages", 0),
                    1 if stats.get("complete") else 0,
                    json.dumps(stats.get("errors", [])),
                    stats.get("cursor"),
                ),
            )

    def last_passes(self, limit: int = 5) -> tuple[dict[str, Any], ...]:
        rows = self._conn.execute(
            "SELECT * FROM sync_passes ORDER BY id DESC LIMIT ?", (max(1, limit),)
        ).fetchall()
        return tuple(
            {
                "mode": row["mode"],
                "strategy": row["strategy"],
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "scanned": row["scanned"],
                "added": row["added"],
                "updated": row["updated"],
                "deleted": row["deleted"],
                "pages": row["pages"],
                "complete": bool(row["complete"]),
                "errors": json.loads(row["errors"] or "[]"),
                "cursor": row["cursor"],
            }
            for row in rows
        )


def _row_to_node_row(row: sqlite3.Row) -> NodeRow:
    node = Node(
        id=row["id"],
        name=row["name"],
        type=row["type"],
        subtype=row["subtype"],
        parent_id=row["parent_id"],
        mime_type=row["mime_type"],
        size=row["size"],
        modified_at=row["modified_at"],
        created_at=row["created_at"],
        owner=row["owner"],
        description=row["description"],
        version_count=row["version_count"],
        container=bool(row["container"]),
    )
    return NodeRow(
        node=node,
        deleted=bool(row["deleted"]),
        acl=_parse_acl(row["acl_json"]),
        acl_synced_at=row["acl_synced_at"],
        synced_at=row["synced_at"],
    )


def parse_timestamp(raw: str | None) -> datetime | None:
    """One timestamp, always timezone-aware, or ``None`` when it cannot be read.

    Content Server timestamps arrive in both shapes - some carry an offset, some do
    not - and Python refuses to order a naive datetime against an aware one: the
    comparison raises ``TypeError``, which in the middle of a sync pass ends the pass
    rather than ordering two rows. A timestamp with no offset is read as UTC, which
    is what the server means by it.
    """
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _is_older(candidate: str | None, reference: str | None) -> bool:
    """Whether ``candidate`` is a strictly earlier timestamp than ``reference``."""
    left = parse_timestamp(candidate)
    right = parse_timestamp(reference)
    if left is None or right is None:
        return False
    return left < right


def _canonical_binding(binding: dict[str, Any]) -> dict[str, Any]:
    """A comparable form of a binding: no case, no ordering, no None-vs-missing."""
    canonical: dict[str, Any] = {}
    for field in ("server", "permission_mode", "identity", "account"):
        value = binding.get(field)
        canonical[field] = value.strip().lower() if isinstance(value, str) else None
    roots = binding.get("roots") or ()
    canonical["roots"] = sorted(int(root) for root in roots)
    return canonical


def _parse_acl(raw: str | None) -> tuple[PermissionEntry, ...]:
    if not raw:
        return ()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:  # pragma: no cover - defensive
        return ()
    entries: list[PermissionEntry] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("right_id")
        entries.append(
            PermissionEntry(
                name=str(item.get("name", "")),
                kind=str(item.get("kind", "user")),
                rights=tuple(str(right) for right in item.get("rights", [])),
                right_id=raw_id if isinstance(raw_id, int) else None,
            )
        )
    return tuple(entries)


def _fts_query(raw: str) -> str:
    """Turn user text into a safe FTS5 query.

    FTS5 treats ``-``, ``:``, ``*`` and friends as syntax; a node name like
    ``ACME-2024: contract`` must not raise. Tokens are quoted and OR-joined so a
    partial match still returns something useful.
    """
    tokens = [
        token for token in "".join(ch if ch.isalnum() else " " for ch in raw).split() if token
    ]
    if not tokens:
        return '""'
    return " OR ".join(f'"{token}"*' for token in tokens)
