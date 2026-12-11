"""Incremental sync with deletion propagation.

The hard part of mirroring Content Server is not reading nodes, it is knowing
what *stopped existing*. Content Server's search returns what exists, so a
delta query can never report a deletion, and per-node audit is both expensive
and frequently switched off in production.

This engine uses three mechanisms, in increasing cost:

1. **Delta by modified date** (every pass). ``where={OTModifiedDate:<since>..}``
   returns everything created or changed since the last completed pass. The
   cursor is the *start time of the pass*, never the newest timestamp seen, so a
   node modified while the pass is running is picked up next time. Re-reading a
   few nodes is cheap; missing one is not.

2. **Targeted deletion check** (every delta pass). Content Server bumps a
   container's modify date when a child is added or removed. Every container
   touched by the delta is therefore re-listed once, and mirrored children that
   are no longer there are tombstoned. Bounded by the number of changed
   containers, not by the size of the tree.

3. **Full walk** (``mode=full``, or automatically every
   ``CSM_FULL_RESYNC_INTERVAL_SECONDS``). Breadth-first over the sync roots,
   used as the backstop for deployments where (2) does not hold, and for the
   first pass.

The safety rule that matters more than any of them: **a tombstone is only ever
written by a walk that completed.** If a pass hits its page budget, its
deadline, or an upstream error, deletions are skipped and the pass is recorded
as incomplete. A half-finished walk that deleted "missing" nodes would quietly
empty an agent's view of the repository, which is worse than a stale entry.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .client import ContentServerClient
from .config import Settings
from .errors import ConnectorError, SyncBusy
from .models import Node, SyncStats
from .permissions import PermissionMirror
from .store import Store, utc_now

logger = logging.getLogger(__name__)

STATE_CURSOR = "search_cursor"
STATE_LAST_OK = "last_ok_at"
STATE_LAST_FULL = "last_full_at"
STATE_LAST_ERROR = "last_error"
STATE_LAST_ERROR_AT = "last_error_at"
STATE_FAILED_PASSES = "failed_passes"


@dataclass
class _WalkResult:
    seen: set[int]
    complete: bool
    reason: str | None = None


class SyncEngine:
    """Mirrors Content Server metadata into SQLite."""

    def __init__(
        self,
        settings: Settings,
        client: ContentServerClient,
        store: Store,
        *,
        mirror: PermissionMirror | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self.mirror = mirror
        self._lock = threading.Lock()
        self._monotonic = monotonic
        self._last_run: SyncStats | None = None

    # ---- public -------------------------------------------------------

    def status(self) -> dict[str, Any]:
        """Everything an operator or an agent needs to judge freshness."""
        counts = self.store.counts()
        cursor = self.store.get_state(STATE_CURSOR)
        last_ok = self.store.get_state(STATE_LAST_OK)
        lag = _age_seconds(last_ok)
        passes = self.store.last_passes(limit=5)
        last = passes[0] if passes else None
        return {
            "mirror": counts,
            "cursor": cursor,
            "cursor_age_seconds": _age_seconds(cursor),
            "last_ok_at": last_ok,
            "lag_seconds": lag,
            "last_full_at": self.store.get_state(STATE_LAST_FULL),
            "last_error": self.store.get_state(STATE_LAST_ERROR),
            "last_error_at": self.store.get_state(STATE_LAST_ERROR_AT),
            "failed_passes": int(self.store.get_state(STATE_FAILED_PASSES, "0") or 0),
            "last_pass": last,
            "running": self._lock.locked(),
            "strategy": self.settings.sync_strategy,
            "change_seq": self.store.last_seq(),
        }

    def run(self, *, mode: str = "incremental", deadline_seconds: float | None = None) -> SyncStats:
        """Run one pass.

        An upstream failure is recorded in the pass and returned as an incomplete
        result rather than raised: a scheduled sync and an agent-initiated
        ``cs_sync_now`` both want to know *what happened*, and the health check
        reads the same record. The only exception is :class:`SyncBusy`, because
        refusing a second concurrent pass is a caller mistake, not a state.
        """
        if not self._lock.acquire(blocking=False):
            raise SyncBusy()
        started_at = utc_now()
        stats = SyncStats(mode=mode, started_at=started_at)
        deadline = self._monotonic() + deadline_seconds if deadline_seconds else None
        try:
            try:
                if (
                    mode == "full"
                    or self.settings.sync_strategy == "full"
                    or not self.store.get_state(STATE_CURSOR)
                ):
                    stats.mode = "full"
                    self._run_full(stats, deadline)
                else:
                    self._run_delta(stats, deadline)
            except ConnectorError as exc:
                stats.errors.append(f"{exc.code}: {exc.message}")
                stats.complete = False
            except Exception as exc:  # pragma: no cover - defensive
                stats.errors.append(f"{type(exc).__name__}: {exc}")
                stats.complete = False
            stats.finished_at = utc_now()
            self._persist(stats, started_at)
            return stats
        finally:
            self._last_run = stats
            self._lock.release()

    # ---- delta --------------------------------------------------------

    def _run_delta(self, stats: SyncStats, deadline: float | None) -> None:
        since = self.store.get_state(STATE_CURSOR) or _iso_seconds_ago(3600)
        page = 1
        touched_containers: set[int] = set()
        newest: str | None = None
        while True:
            if _expired(deadline, self._monotonic):
                stats.complete = False
                stats.errors.append("deadline reached before the delta finished")
                return
            result = self.client.search(
                where=f"{{OTModifiedDate:{since}..}}",
                page=page,
                limit=self.settings.sync_page_size,
            )
            stats.pages += 1
            if not result.nodes:
                break
            for node in result.nodes:
                self._apply(node, stats)
                if node.container:
                    touched_containers.add(node.id)
                if node.modified_at and (newest is None or node.modified_at > newest):
                    newest = node.modified_at
            if not result.has_more:
                break
            page += 1
            if page > self.settings.sync_max_pages_per_pass:
                stats.complete = False
                stats.errors.append(
                    f"page budget of {self.settings.sync_max_pages_per_pass} reached in the delta"
                )
                return

        # Targeted deletion check: a container whose modify date moved may have
        # lost children. Only containers that appear in the delta are re-listed.
        for container_id in sorted(touched_containers):
            if _expired(deadline, self._monotonic):
                stats.complete = False
                stats.errors.append("deadline reached before the deletion check finished")
                return
            walk = self._walk_container(container_id, stats, deadline, apply=False)
            if not walk.complete:
                stats.complete = False
                stats.errors.append(
                    f"deletion check for container {container_id} was incomplete: {walk.reason}"
                )
                continue
            self._tombstone_missing(container_id, walk.seen, stats)

        stats.cursor = since
        self.store.set_state("delta_newest_modified", newest or "")

    # ---- full walk ----------------------------------------------------

    def _run_full(self, stats: SyncStats, deadline: float | None) -> None:
        seen: set[int] = set()
        complete = True
        for root in self.settings.sync_roots:
            if _expired(deadline, self._monotonic):
                stats.complete = False
                stats.errors.append("deadline reached before the walk finished")
                return
            try:
                root_node = self.client.get_node(root)
            except ConnectorError as exc:
                stats.errors.append(f"root {root}: {exc.code}: {exc.message}")
                complete = False
                continue
            self._apply(root_node, stats)
            seen.add(root_node.id)
            walk = self._walk_container(root, stats, deadline, apply=True)
            seen |= walk.seen
            if not walk.complete:
                complete = False
                stats.errors.append(f"walk of root {root} incomplete: {walk.reason}")

        if not complete:
            stats.complete = False
            stats.errors.append("deletions skipped: the walk did not complete")
            return

        # Every node the walk did not see is gone upstream. This is the only
        # place a tombstone is written from a walk, and the walk completed.
        for node_id in self.store.live_node_ids():
            if node_id not in seen and self.store.mark_deleted(node_id, source="full"):
                stats.deleted += 1
        self.store.set_state(STATE_LAST_FULL, stats.started_at)

    def _walk_container(
        self,
        container_id: int,
        stats: SyncStats,
        deadline: float | None,
        *,
        apply: bool,
    ) -> _WalkResult:
        """Breadth-first walk below a container.

        ``apply=False`` is the cheap deletion check: it collects the ids that
        still exist without writing anything.
        """
        seen: set[int] = set()
        queue: list[int] = [container_id]
        pages = 0
        while queue:
            current = queue.pop(0)
            page = 1
            while True:
                if _expired(deadline, self._monotonic):
                    return _WalkResult(seen=seen, complete=False, reason="deadline reached")
                try:
                    result = self.client.list_children(
                        current, page=page, limit=self.settings.sync_page_size
                    )
                except ConnectorError as exc:
                    return _WalkResult(
                        seen=seen, complete=False, reason=f"{exc.code}: {exc.message}"
                    )
                pages += 1
                stats.pages += 1
                for node in result.nodes:
                    seen.add(node.id)
                    if apply:
                        self._apply(node, stats)
                    if node.container:
                        queue.append(node.id)
                if not result.has_more:
                    break
                page += 1
                if pages > self.settings.sync_max_pages_per_pass:
                    return _WalkResult(
                        seen=seen,
                        complete=False,
                        reason=f"page budget of {self.settings.sync_max_pages_per_pass} reached",
                    )
        return _WalkResult(seen=seen, complete=True)

    def _tombstone_missing(self, parent_id: int, seen: set[int], stats: SyncStats) -> None:
        for child_id in self.store.children_ids(parent_id):
            if child_id not in seen and self.store.mark_deleted(child_id, source="delta"):
                stats.deleted += 1
                logger.info("tombstoned node %s (no longer under %s)", child_id, parent_id)

    # ---- persistence --------------------------------------------------

    def _apply(self, node: Node, stats: SyncStats) -> None:
        stats.scanned += 1
        acl = None
        if self.mirror is not None and self.mirror.enabled:
            try:
                acl = self.client.get_permissions(node.id)
            except ConnectorError as exc:
                # A node whose ACL we cannot read must not enter the mirror as
                # "no ACL": the permission layer would deny it, which is safe but
                # would silently hide the node. Record it and keep going.
                stats.errors.append(f"acl for {node.id}: {exc.code}")
                acl = ()
        outcome = self.store.upsert_node(node, source="sync", acl=acl)
        if outcome == "added":
            stats.added += 1
        elif outcome == "updated":
            stats.updated += 1

    def _persist(self, stats: SyncStats, started_at: str) -> None:
        payload = {
            "mode": stats.mode,
            "strategy": self.settings.sync_strategy,
            "started_at": started_at,
            "finished_at": stats.finished_at,
            "scanned": stats.scanned,
            "added": stats.added,
            "updated": stats.updated,
            "deleted": stats.deleted,
            "pages": stats.pages,
            "complete": stats.complete,
            "errors": stats.errors,
            "cursor": stats.cursor,
        }
        self.store.record_pass(payload)
        if stats.complete:
            # The cursor is the pass start time, so anything modified while the
            # pass ran is re-read next time rather than skipped.
            self.store.set_state(STATE_CURSOR, started_at)
            self.store.set_state(STATE_LAST_OK, utc_now())
            self.store.set_state(STATE_LAST_ERROR, "")
            self.store.set_state(STATE_FAILED_PASSES, "0")
        else:
            failed = int(self.store.get_state(STATE_FAILED_PASSES, "0") or 0) + 1
            self.store.set_state(STATE_FAILED_PASSES, str(failed))
            self.store.set_state(STATE_LAST_ERROR, "; ".join(stats.errors) or "pass incomplete")
            self.store.set_state(STATE_LAST_ERROR_AT, utc_now())


def _expired(deadline: float | None, monotonic: Callable[[], float]) -> bool:
    return deadline is not None and monotonic() >= deadline


def _age_seconds(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - moment).total_seconds())


def _iso_seconds_ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat(timespec="seconds")


def containers_in(nodes: Iterable[Node]) -> set[int]:
    return {node.id for node in nodes if node.container}
