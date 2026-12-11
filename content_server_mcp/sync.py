"""Incremental sync with deletion propagation.

The hard part of mirroring Content Server is not reading nodes, it is knowing
what *stopped existing*. Content Server's search returns what exists, so a
delta query can never report a deletion, and per-node audit is both expensive
and frequently switched off in production.

This engine uses three mechanisms, in increasing cost:

1. **Delta by modified date** (every pass). A single bounded clause asks for
   everything modified in a closed window that starts a little before the stored
   cursor and ends at the moment the pass began, and the nodes it returns are
   applied once each (deduplicated by node id) even where the window overlaps the
   previous pass. The cursor is the *start time of the pass*, never the newest
   timestamp seen, so a node modified while the pass is running is picked up next
   time. Re-reading a few nodes is cheap; missing one is not.

   That clause is an assumption, not a documented 26.4 contract: the REST
   specification publishes no date-range region, so the default follows OpenText's
   LQL form (``OTModifyDate``, ``YYYYMMDD``, ``QLRANGE``), is overridable with
   ``CSM_SYNC_DELTA_WHERE``, and is verified on a live instance before anyone
   trusts it (docs/live-instance-checklist.md). What the engine does *not* do is
   guess in the other direction: an answer it cannot read, or a pass that hit its
   page budget or deadline, leaves the cursor exactly where it was.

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

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .client import ContentServerClient, modify_date_clause
from .config import Settings
from .errors import CapabilityUnsupported, ConnectorError, NotFound, SyncBusy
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
STATE_ROOT_FAILURES = "root_failures"
STATE_RECONCILE = "reconcile_requested_at"
STATE_CONTINUATION = "walk_continuation"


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
            "stalled_roots": self.stalled_roots(),
            "reconcile_requested_at": self.store.get_state(STATE_RECONCILE),
            "strategy": self.settings.sync_strategy,
            "change_seq": self.store.last_seq(),
        }

    def _full_resync_due(self) -> bool:
        """Whether the periodic full pass is due.

        ``CSM_FULL_RESYNC_INTERVAL_SECONDS`` is the deployment's reconciliation
        backstop: a delta window can miss a change (index lag, clock skew, an
        unsupported clause), and a walk is the only mechanism that can notice. A
        configured interval that nothing reads is not a backstop.
        """
        interval = self.settings.full_resync_interval_seconds
        if interval <= 0:
            return False
        last_full = self.store.get_state(STATE_LAST_FULL)
        age = _age_seconds(last_full)
        if age is None:
            # Never completed a full pass: a mirror that has only ever run deltas
            # needs the walk, and the first pass is full anyway.
            return bool(self.store.get_state(STATE_CURSOR))
        return age >= interval

    # ---- per-root health and recovery ---------------------------------

    def root_failures(self) -> dict[str, dict[str, Any]]:
        raw = self.store.get_state(STATE_ROOT_FAILURES, "{}") or "{}"
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:  # pragma: no cover - written here only
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def stalled_roots(self) -> list[dict[str, Any]]:
        """Roots that have failed often enough to need an operator.

        A root that keeps failing stalls every delta pass (the cursor does not
        advance, which is the safe direction) but nothing told the operator, so the
        mirror just went quietly stale. These are the roots to reconcile.
        """
        threshold = self.settings.root_failure_threshold
        return [
            {"root": int(root), **record}
            for root, record in sorted(self.root_failures().items(), key=lambda item: int(item[0]))
            if int(record.get("failures", 0)) >= threshold
        ]

    def request_reconciliation(self, *, reason: str = "operator request") -> dict[str, Any]:
        """Ask for a full walk, and say so, instead of silently advancing a cursor.

        This is the recovery path for a root that cannot be trusted: the next pass
        walks the tree from the roots again (the only mechanism that can re-establish
        which nodes exist), and the request is recorded so it is visible in
        ``status()`` and in health rather than living in someone's memory.
        """
        now = utc_now()
        self.store.set_state(STATE_RECONCILE, now)
        self.store.set_state("reconcile_reason", reason)
        return {"ok": True, "reconcile_requested_at": now, "reason": reason}

    def _record_root_failure(self, root: int, reason: str) -> None:
        failures = self.root_failures()
        record = failures.get(str(root)) or {"failures": 0}
        record["failures"] = int(record.get("failures", 0)) + 1
        record["last_error"] = reason
        record["last_at"] = utc_now()
        failures[str(root)] = record
        self.store.set_state(STATE_ROOT_FAILURES, json.dumps(failures, sort_keys=True))
        if record["failures"] == self.settings.root_failure_threshold:
            logger.error(
                "sync root %s has failed %d times in a row (%s); the mirror is stale for that "
                "root. Run `content-server-mcp sync --reconcile` once it is reachable again.",
                root,
                record["failures"],
                reason,
            )

    def _clear_root_failure(self, root: int) -> None:
        failures = self.root_failures()
        if failures.pop(str(root), None) is not None:
            self.store.set_state(STATE_ROOT_FAILURES, json.dumps(failures, sort_keys=True))

    def run(self, *, mode: str = "incremental", deadline_seconds: float | None = None) -> SyncStats:
        """Run one pass.

        An upstream failure is recorded in the pass and returned as an incomplete
        result rather than raised: a scheduled sync and an agent-initiated
        ``cs_sync_now`` both want to know *what happened*, and the health check
        reads the same record. The only exception is :class:`SyncBusy`, because
        refusing a second concurrent pass is a caller mistake, not a state.
        """
        if self.settings.per_caller_identity:
            # Per-caller mode has no process credential, so nothing can populate a
            # mirror and nothing may answer from one: every read is live and
            # authorized as the caller. Saying so is better than a pass that fails
            # halfway with an authentication error.
            raise CapabilityUnsupported(
                "sync",
                "per-caller identity has no process credential, so there is no mirror to "
                "sync; every read is live and authorized as the caller",
            )
        if not self._lock.acquire(blocking=False):
            raise SyncBusy()
        started_at = utc_now()
        stats = SyncStats(mode=mode, started_at=started_at)
        deadline = self._monotonic() + deadline_seconds if deadline_seconds else None
        try:
            # One writer per database, not just one per process: a cron pass and an
            # agent-triggered pass in two processes would otherwise interleave their
            # reads and writes, and a tombstone written by one could be overwritten
            # by a stale read in the other.
            with self.store.sync_writer_lock(
                timeout_seconds=self.settings.sync_writer_lock_seconds
            ):
                # The pass record opens before anything is applied, so a pass that dies
                # halfway leaves evidence instead of looking like no pass at all.
                pass_id = self.store.start_pass(
                    {
                        "mode": mode,
                        "strategy": self.settings.sync_strategy,
                        "started_at": started_at,
                    }
                )
                try:
                    continuation = self._load_continuation()
                    if continuation is not None and continuation.get("kind") == "full":
                        # A full walk that ran out of budget is still owed: the record
                        # is what makes the next pass finish it instead of waiting for
                        # the interval to come round.
                        logger.info("resuming an unfinished full walk")
                        mode = "full"
                    if mode != "full" and self._full_resync_due():
                        # The configured backstop: a delta cannot be a reconciliation,
                        # so the interval has to reach the dispatcher or the setting is
                        # decoration.
                        logger.info(
                            "a full resync is due (interval %ss); walking the roots",
                            self.settings.full_resync_interval_seconds,
                        )
                        mode = "full"
                    if self.store.get_state(STATE_RECONCILE) and mode != "full":
                        # A reconciliation was asked for: walk the roots again rather
                        # than advance a cursor nobody can trust.
                        mode = "full"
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
                self._persist(stats, started_at, pass_id)
                return stats
        finally:
            self._last_run = stats
            self._lock.release()

    # ---- continuation -------------------------------------------------

    def _load_continuation(self) -> dict[str, Any] | None:
        """What the last pass did not finish, if anything."""
        raw = self.store.get_state(STATE_CONTINUATION)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:  # pragma: no cover - written here only
            return None
        return parsed if isinstance(parsed, dict) else None

    def _save_continuation(self, payload: dict[str, Any]) -> None:
        self.store.set_state(STATE_CONTINUATION, json.dumps(payload, sort_keys=True))

    def _clear_continuation(self) -> None:
        self.store.set_state(STATE_CONTINUATION, "")

    def continuation(self) -> dict[str, Any] | None:
        """The persisted continuation, for status and tests."""
        return self._load_continuation()

    # ---- delta --------------------------------------------------------

    def _run_delta(self, stats: SyncStats, deadline: float | None) -> None:
        """One incremental pass over a bounded modified-date window.

        The window is closed at both ends on purpose. An open-ended "everything
        since X" clause is what the connector used to send, and it has two failure
        modes: a server that does not understand the region answers with everything
        (or nothing), and neither answer is distinguishable from a real one. A
        closed window that starts before the cursor and ends when the pass started
        is recoverable - anything modified while the pass runs falls inside the next
        window - and every id it returns is applied once.

        An unreadable response raises out of the search call, which the caller
        records as an incomplete pass: the cursor is not advanced, tombstones are
        not written, and the health check reports the mirror as stale rather than
        current.
        """
        pass_start = stats.started_at
        cursor = self.store.get_state(STATE_CURSOR)
        since = _overlap_start(cursor, self.settings.sync_delta_overlap_seconds)
        continuation = self._load_continuation()
        resumed = continuation is not None and continuation.get("kind") == "delta"
        roots_done: set[int] = set()
        pending_containers: set[int] = set()
        resume_cursor: dict[str, Any] = {}
        if resumed and continuation is not None:
            # A window bigger than the page budget never finished, so the cursor never
            # advanced and every pass redid the same pages. Resuming the stored window
            # from where it stopped is what turns that livelock into progress.
            window = continuation.get("window") or {}
            since = str(window.get("since") or since)
            pass_start = str(window.get("until") or pass_start)
            roots_done = {int(root) for root in continuation.get("roots_done") or ()}
            pending_containers = {
                int(node_id) for node_id in continuation.get("containers_pending") or ()
            }
            resume_cursor = continuation.get("root_cursor") or {}
            logger.info("resuming the unfinished delta window %s..%s", since, pass_start)
        from_date, to_date = _window_dates(since, pass_start)
        where = modify_date_clause(from_date, to_date, self.settings.sync_delta_where)
        stats.window = f"{from_date}..{to_date}"
        # The window's upper bound is where the cursor belongs once this pass
        # completes. On a resumed pass that is the *original* window's end, not this
        # run's start time: advancing to the run's start would step over everything
        # between the two, and nothing searched that interval.
        stats.cursor_to = pass_start
        touched_containers: set[int] = set(pending_containers)
        applied: set[int] = set()
        newest: str | None = None
        pages = 0
        # One search per configured root, each scoped with ``OTLocation``. A date
        # window alone returns everything the acting identity can see that moved,
        # including nodes outside the mirrored subtree, which the mirror would
        # then carry as live rows no configured root accounts for.
        for root in self.settings.sync_roots:
            if root in roots_done:
                continue
            resuming_root = resume_cursor.get("root") == root
            page = int(resume_cursor.get("page") or 1) if resuming_root else 1
            # A page number only means something with the page size it was counted in,
            # so a resumed root keeps the size the interrupted pass was using.
            page_limit = (
                int(resume_cursor.get("page_size") or self.settings.sync_page_size)
                if resuming_root
                else self.settings.sync_page_size
            )
            received = 0
            # Rows on the pages before a resumed page were applied by the pass that
            # stopped there, so they count towards the server's total.
            skipped_rows = (page - 1) * page_limit if resuming_root else 0
            reported_total: int | None = None
            root_failed = False
            while True:
                if _expired(deadline, self._monotonic):
                    stats.complete = False
                    stats.errors.append("deadline reached before the delta finished")
                    self._save_continuation(
                        {
                            "kind": "delta",
                            "window": {"since": since, "until": pass_start},
                            "roots_done": sorted(roots_done),
                            "root_cursor": {
                                "root": root,
                                "page": page,
                                "page_size": page_limit,
                            },
                            "containers_pending": sorted(touched_containers),
                        }
                    )
                    return
                try:
                    result = self.client.search(
                        where=where,
                        parent_id=root,
                        page=page,
                        limit=page_limit,
                    )
                except ConnectorError as exc:
                    # One root failing does not excuse the others, and it does not
                    # advance the cursor either: the pass is incomplete either way.
                    self._record_root_failure(root, f"{exc.code}: {exc.message}")
                    stats.complete = False
                    stats.errors.append(f"delta of root {root} failed: {exc.code}: {exc.message}")
                    root_failed = True
                    break
                if reported_total is None:
                    reported_total = result.total
                received += len(result.nodes)
                stats.pages += 1
                pages += 1
                if not result.nodes:
                    if result.has_more:
                        # An empty page that claims more pages is a truncated or
                        # mangled answer. Ending the walk here would report a
                        # successful sync that saw nothing.
                        stats.complete = False
                        stats.errors.append(
                            f"delta page {page} of root {root} came back empty while the "
                            "server reported more pages"
                        )
                        self._save_continuation(
                            {
                                "kind": "delta",
                                "window": {"since": since, "until": pass_start},
                                "roots_done": sorted(roots_done),
                                "root_cursor": {
                                    "root": root,
                                    "page": page,
                                    "page_size": page_limit,
                                },
                                "containers_pending": sorted(touched_containers),
                            }
                        )
                        return
                    break
                for node in result.nodes:
                    if node.id in applied:
                        # The window deliberately overlaps the previous pass, and a
                        # node can also shift between pages while the pass runs.
                        # Applying it twice would double-count it and re-stamp it.
                        continue
                    applied.add(node.id)
                    # A search hit is indexed data: it may be older than the node's
                    # own state, so it may not clear a tombstone, may not overwrite a
                    # newer mirrored row, and may not insert a row that predates the
                    # window it arrived in.
                    self._apply(node, stats, revive=False, index_hit=True, not_before=since)
                    if node.container:
                        touched_containers.add(node.id)
                    if node.modified_at and (newest is None or node.modified_at > newest):
                        newest = node.modified_at
                if not result.has_more:
                    break
                page += 1
                if pages > self.settings.sync_max_pages_per_pass:
                    stats.complete = False
                    stats.errors.append(
                        f"page budget of {self.settings.sync_max_pages_per_pass} reached "
                        "in the delta"
                    )
                    self._save_continuation(
                        {
                            "kind": "delta",
                            "window": {"since": since, "until": pass_start},
                            "roots_done": sorted(roots_done),
                            "root_cursor": {
                                "root": root,
                                "page": page,
                                "page_size": page_limit,
                            },
                            "containers_pending": sorted(touched_containers),
                        }
                    )
                    return

            if root_failed:
                continue
            if reported_total is not None and received + skipped_rows < reported_total:
                # The server said how many rows the window holds and the walk saw
                # fewer. That is a short or filtered answer, not a complete one, and
                # the root is therefore not done: registering it as done first is how
                # a root that returned less than it reported came to look complete,
                # and a later pass then skipped it and reported a success nobody had
                # established. Its recorded failure stays too, for the same reason.
                stats.complete = False
                stats.errors.append(
                    f"delta of root {root} returned {received + skipped_rows} of the "
                    f"{reported_total} rows the server reported"
                )
                continue
            roots_done.add(root)
            self._clear_root_failure(root)

        # Targeted deletion check: a container whose modify date moved may have
        # lost children. Only containers that appear in the delta are re-listed.
        remaining = sorted(touched_containers)
        unresolved: set[int] = set()
        for position, container_id in enumerate(remaining):
            if _expired(deadline, self._monotonic):
                stats.complete = False
                stats.errors.append("deadline reached before the deletion check finished")
                # Only roots whose search actually finished count as done, and every
                # container this pass did not clear stays pending. The continuation is
                # what the next pass resumes from, so it may not claim work that failed
                # or never ran: marking a failed root done let the next pass skip it and
                # report a success nobody established.
                self._save_continuation(
                    {
                        "kind": "delta",
                        "window": {"since": since, "until": pass_start},
                        "roots_done": sorted(roots_done),
                        "containers_pending": sorted(unresolved | set(remaining[position:])),
                    }
                )
                return
            before_unverified = stats.unverified
            walk = self._walk_container(container_id, stats, deadline, apply=False)
            if not walk.complete:
                stats.complete = False
                stats.errors.append(
                    f"deletion check for container {container_id} was incomplete: {walk.reason}"
                )
                # A check that failed is still owed; dropping it off the pending list
                # is how a later pass came to report success without it.
                unresolved.add(container_id)
                continue
            self._tombstone_missing(container_id, walk.seen, stats)
            if stats.unverified > before_unverified:
                # A child that could not be confirmed is work the next pass owes too.
                unresolved.add(container_id)

        self._note_unverified_candidates(stats)
        if unresolved:
            # The search part of the window finished, so only the deletion checks are
            # carried over: the next pass resumes them instead of re-reading the whole
            # window or, worse, forgetting them.
            self._save_continuation(
                {
                    "kind": "delta",
                    "window": {"since": since, "until": pass_start},
                    "roots_done": sorted(roots_done),
                    "containers_pending": sorted(unresolved),
                }
            )
        stats.cursor = since
        if newest is not None:
            self.store.set_state("delta_newest_modified", newest)

    # ---- full walk ----------------------------------------------------

    def _run_full(self, stats: SyncStats, deadline: float | None) -> None:
        """Walk every root, then confirm every node the walk did not see.

        A walk that runs out of budget is resumed, not restarted: the continuation
        records the roots that finished and every node the walk has accounted for, so
        the next pass picks up at the first unfinished root instead of spending its
        whole budget on the pages it already read. A walk that always restarted from
        the beginning could never finish under a budget smaller than the tree, which
        is the opposite of what a continuation is for.

        ``seen`` travels with the continuation because the deletion phase is
        ``everything live minus everything seen``: rebuilding it from the walk alone
        would leave the roots walked in an earlier pass looking like candidates, and
        re-reading every one of them is both expensive and a wrong "moved" count.

        So does the moment the walk began. A walk split across passes is one walk, and
        the cursor it earns is the first pass's start: advancing it to a later pass's
        start declares the interval between the two read, and nothing searched it.
        """
        continuation = self._load_continuation()
        resumed = continuation is not None and continuation.get("kind") == "full"
        roots_done: set[int] = set()
        seen: set[int] = set()
        walk_start = stats.started_at
        if resumed and continuation is not None:
            roots_done = {int(root) for root in continuation.get("roots_done") or ()}
            seen = {int(node_id) for node_id in continuation.get("seen") or ()}
            walk_start = str(continuation.get("started_at") or stats.started_at)
            logger.info(
                "resuming an unfinished full walk: %d root(s) already walked, %d node(s) "
                "already accounted for",
                len(roots_done),
                len(seen),
            )
        complete = True
        for root in self.settings.sync_roots:
            if root in roots_done:
                continue
            if _expired(deadline, self._monotonic):
                stats.complete = False
                stats.errors.append("deadline reached before the walk finished")
                self._save_walk_continuation(
                    roots_done, seen, walk_start, "the walk did not finish"
                )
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
                continue
            roots_done.add(root)

        if not complete:
            stats.complete = False
            stats.errors.append("deletions skipped: the walk did not complete")
            self._save_walk_continuation(roots_done, seen, walk_start, "the walk did not complete")
            return

        # Every node the walk did not see is a candidate deletion, and each one is
        # confirmed against the node itself before it is tombstoned: a node can be
        # absent from the walk because it was deleted, because it moved outside the
        # synced roots, or because this identity may no longer see it.
        for node_id in self.store.live_node_ids():
            if node_id in seen:
                continue
            if _expired(deadline, self._monotonic):
                stats.complete = False
                stats.errors.append("deadline reached before the deletion check finished")
                self._save_walk_continuation(
                    roots_done, seen, walk_start, "the deletion check did not finish"
                )
                return
            if self._confirm_gone(node_id, stats):
                # Resolved, either way: tombstoned, out of scope, or re-applied as
                # present. An unverified node stays a candidate for the next pass.
                seen.add(node_id)
        if self._note_unverified_candidates(stats):
            # A walk that could not confirm every candidate is not a reconciliation, so
            # it does not get to say the tree was walked: the interval keeps the walk
            # owed instead of waiting for the next one.
            self._save_walk_continuation(
                roots_done, seen, walk_start, "deletion candidates could not be verified"
            )
            return
        # The walk finished, so the cursor is the moment it began: everything modified
        # after that is either in the mirror or owed to the next delta, and a walk that
        # took several passes leaves nothing in the gaps between them.
        stats.cursor_to = walk_start
        self.store.set_state(STATE_LAST_FULL, stats.started_at)

    def _save_walk_continuation(
        self, roots_done: set[int], seen: set[int], started_at: str, reason: str
    ) -> None:
        """Persist where the walk got to, so the next pass continues instead of restarting.

        ``started_at`` is the moment the walk began, not the moment this pass began:
        the resumed passes carry the first one forward so the cursor it eventually
        earns is still the right one.
        """
        self._save_continuation(
            {
                "kind": "full",
                "roots_done": sorted(roots_done),
                "seen": sorted(seen),
                "started_at": started_at,
                "reason": reason,
            }
        )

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
                if not result.nodes and result.has_more:
                    return _WalkResult(
                        seen=seen,
                        complete=False,
                        reason=(
                            f"page {page} of container {current} came back empty while the "
                            "server reported more pages"
                        ),
                    )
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
            if child_id in seen:
                continue
            self._confirm_gone(child_id, stats)

    def _confirm_gone(self, node_id: int, stats: SyncStats) -> bool:
        """Tombstone a node only once the node itself says it is gone.

        Absence from a child listing is not evidence of deletion. A node can be
        hidden from a listing, moved outside the synced roots, or withheld from this
        identity by an ACL, and tombstoning any of those would tell an agent that a
        document it can still open has been deleted - a wrong answer the agent has
        no way to check. So the node is read directly:

        * an *authoritative* 404 is a deletion, and the only thing that writes a
          tombstone - a 404 without a Content Server error body is what a proxy or
          a gateway returns for a path it does not route, and the node may be fine;
        * a node that still reads back is re-applied, which records the move -
          unless it has left the configured roots, in which case it is removed
          from the mirror as out of scope rather than kept as a live row;
        * a read that fails any other way (403, 5xx, timeout) leaves the mirror
          untouched and is counted as unverified, because "I could not check" is
          not "it is gone".

        Returns whether the node's state was established. ``False`` means the caller
        still owes this node a look, which is what keeps it on the next pass's
        candidate list instead of being treated as accounted for.
        """
        try:
            node = self.client.get_node(node_id)
        except NotFound as exc:
            if not exc.details.get("authoritative", False):
                stats.unverified += 1
                logger.warning(
                    "node %s answered 404 without a Content Server error body, which is what a "
                    "proxy in front of the server returns; not treating it as a deletion",
                    node_id,
                )
                return False
            if self.store.mark_deleted(node_id, source="verify"):
                stats.deleted += 1
                logger.info("tombstoned node %s: the node itself answers 404", node_id)
            self._tombstone_descendants(node_id, "verify", stats)
            return True
        except ConnectorError as exc:
            stats.unverified += 1
            logger.warning(
                "cannot confirm node %s is gone (%s: %s); leaving it in the mirror",
                node_id,
                exc.code,
                exc.message,
            )
            return False
        # The node's own mirrored chain describes where it used to be. Scope is
        # decided from the parent the server just reported.
        scope = self.store.in_scope_from(node.parent_id, self.settings.sync_roots)
        if scope is False:
            if self.store.mark_deleted(node_id, source="out-of-scope"):
                stats.out_of_scope += 1
                logger.info(
                    "node %s still exists but is outside every configured sync root; "
                    "removed from the mirror as out of scope",
                    node_id,
                )
            self._tombstone_descendants(node_id, "out-of-scope", stats)
            return True
        if scope is None:
            # The fresh parent is not in the mirror, so where the node now lives
            # cannot be decided. Withholding the row would be a deletion claim the
            # connector cannot support, and re-applying it would assert a scope it
            # does not know, so the row is left as it is and counted.
            stats.unverified += 1
            logger.warning(
                "node %s moved under a parent that is not mirrored (parent %s); leaving the "
                "row as it is rather than guessing its scope",
                node_id,
                node.parent_id,
            )
            return False
        mirrored = self.store.get_node(node_id, include_deleted=True)
        moved = mirrored is None or mirrored.node.parent_id != node.parent_id
        self._apply(node, stats)
        if moved:
            stats.moved += 1
            logger.info("node %s still exists but is no longer under its mirrored parent", node_id)
        else:
            # Confirming a candidate that never moved is normal after a resumed walk;
            # counting it as a move reported movement that did not happen.
            logger.debug("node %s is still present under its mirrored parent", node_id)
        return True

    def _tombstone_descendants(self, node_id: int, source: str, stats: SyncStats) -> None:
        """A container that is gone takes its mirrored children with it.

        Tombstoning only the container left its descendants live and searchable under
        a parent the mirror no longer had - documents reported as present whose
        folder is gone.
        """
        for child_id in self.store.descendant_ids(node_id):
            if self.store.mark_deleted(child_id, source=source):
                stats.deleted += 1

    def _note_unverified_candidates(self, stats: SyncStats) -> bool:
        """A deletion candidate nobody could check keeps the pass unfinished.

        The cursor is the window's start time, so advancing it is a claim that
        everything in that window was accounted for. An unverified candidate is not: it
        may be deleted, or it may be a document the connector could not read, and
        moving on leaves a row in the mirror that nothing will look at again - a
        document reported as present with no way to find out otherwise. So the pass
        stays incomplete and the window is re-read, which is the safe direction.
        """
        if not stats.unverified:
            return False
        stats.complete = False
        stats.errors.append(
            f"{stats.unverified} deletion candidate(s) could not be verified, so this pass is "
            "incomplete and the cursor stays where it is"
        )
        return True

    # ---- persistence --------------------------------------------------

    def _apply(
        self,
        node: Node,
        stats: SyncStats,
        *,
        revive: bool = True,
        index_hit: bool = False,
        not_before: str | None = None,
    ) -> None:
        stats.scanned += 1
        acl = None
        if self.mirror is not None and self.mirror.enabled:
            try:
                acl = self.client.get_permissions(node.id)
            except ConnectorError as exc:
                # An ACL that could not be read - or could not be shown to be
                # complete - must not be written as an empty one. Writing () would
                # look like "this node grants nothing" and silently hide it from
                # every identity; passing None keeps the ACL this node was last
                # synced with, so the gate keeps failing closed on its own freshness
                # bound while the error is recorded.
                stats.errors.append(f"acl for {node.id}: {exc.code}")
                acl = None
        outcome = self.store.upsert_node(
            node,
            source="sync",
            acl=acl,
            revive=revive,
            index_hit=index_hit,
            not_before=not_before,
        )
        if outcome == "added":
            stats.added += 1
        elif outcome == "updated":
            stats.updated += 1

    def _persist(self, stats: SyncStats, started_at: str, pass_id: int | None = None) -> None:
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
        if pass_id is None:  # pragma: no cover - run() always opens the record
            self.store.record_pass(payload)
        else:
            self.store.finish_pass(pass_id, payload)
        if stats.complete:
            self._clear_continuation()
            # The cursor is the upper bound of the window this pass actually read, not
            # the moment the run began. A resumed delta re-reads an older window, and
            # advancing to the new run's start skipped the interval between the two -
            # changes nothing ever searched, worst across a day boundary where the
            # window and the run are not even on the same date.
            self.store.set_state(STATE_CURSOR, stats.cursor_to or started_at)
            if stats.mode == "full":
                # A completed walk read every root, so every per-root failure it
                # disproved is cleared - that is what makes the reconciliation a
                # recovery rather than a marker that stays red for ever.
                self.store.set_state(STATE_ROOT_FAILURES, "{}")
                self.store.set_state(STATE_RECONCILE, "")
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


def _overlap_start(cursor: str | None, overlap_seconds: int) -> str:
    """Start of the delta window: the cursor minus a deliberate overlap.

    With no cursor yet, an hour back is enough for the first incremental pass; the
    first pass after a fresh start is a full walk anyway.
    """
    if not cursor:
        return _iso_seconds_ago(3600 + overlap_seconds)
    try:
        moment = datetime.fromisoformat(cursor.replace("Z", "+00:00"))
    except ValueError:
        return _iso_seconds_ago(3600 + overlap_seconds)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return (moment - timedelta(seconds=overlap_seconds)).isoformat(timespec="seconds")


def _window_dates(since: str, until: str) -> tuple[str, str]:
    """The ``YYYYMMDD`` bounds of a window, as OpenText's LQL date form wants them."""
    return _date_of(since), _date_of(until)


def _date_of(stamp: str) -> str:
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc).strftime("%Y%m%d")
    return moment.strftime("%Y%m%d")


def containers_in(nodes: Iterable[Node]) -> set[int]:
    return {node.id for node in nodes if node.container}
