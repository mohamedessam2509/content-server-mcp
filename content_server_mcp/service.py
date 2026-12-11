"""The connector's service layer: tool operations with permission gating.

Everything an MCP tool can do goes through one method here, and every method
that touches a specific node passes through :meth:`ConnectorService._gate`
first. Keeping that in one place is the difference between a permission model
and a permission hope: there is no code path from an MCP client to a node's
metadata that skips the gate.

Results are plain dicts with an explicit ``ok`` flag. An agent that gets
``{"ok": false, "error": {"code": "permission_denied", ...}}`` can act on it; an
agent that gets a raised exception in a tool result usually cannot.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .caller import caller_cache_namespace, current_caller_ticket
from .client import ContentServerClient
from .config import Identity, Settings
from .errors import (
    CallerIdentityRequired,
    CapabilityUnsupported,
    ConnectorError,
    InvalidRequest,
    PermissionDenied,
    PermissionUnknown,
    RenditionMissing,
    VersionHistoryIncomplete,
)
from .health import HealthService
from .models import ChangeRecord, Node, NodeVersion
from .permissions import SEE, SEE_CONTENTS, PermissionMirror, acl_age_seconds, entries_for_identity
from .store import Store
from .sync import SyncEngine
from .transport import Deadline, Transport, operation_deadline

logger = logging.getLogger(__name__)

# One in-flight ACL refresh per node needs one lock per node, and a caller chooses
# which nodes to name, so the registry of locks has to be bounded: an unbounded dict
# is memory a caller controls. A lock in use is never dropped; idle ones are evicted
# once the registry passes this size.
REFRESH_LOCK_CAP = 256

# How much of the mirror one local search may scan while it filters. The gate runs
# before the page is cut, so a search can read past rows the identity may not see;
# this bounds that work rather than letting a sparse query walk the whole mirror.
LOCAL_SEARCH_SCAN_LIMIT = 2000
LOCAL_SEARCH_CHUNK = 100
LOCAL_SEARCH_MAX_PAGE = 200

# What one sync pass may be asked to run for. ``0`` keeps its meaning: no budget.
SYNC_MAX_SECONDS = 3600.0
SYNC_MODES = ("incremental", "full")
"""Rows one page of a local search returns.

The store caps a single query one row above this, which is the lookahead that
establishes whether a continuation exists. Asking the store for ``limit + 1`` while
it capped at the page size made the lookahead row unreachable at the maximum page
size, so a full page at the cap reported itself as the whole match set.
"""


@dataclass
class _NodeLock:
    """One node's refresh lock plus how many threads are using or waiting for it."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    users: int = 0


class ConnectorService:
    """Composes transport, client, mirror, sync and health for the tool layer."""

    def __init__(
        self,
        settings: Settings,
        client: ContentServerClient,
        store: Store,
        sync: SyncEngine,
        health: HealthService,
        mirror: PermissionMirror,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self.sync = sync
        self.health = health
        self.mirror = mirror
        # Refresh coalescing: one in-flight refresh per node, a short failure
        # cooldown that keeps denying, and a budget so a caller cannot turn "this
        # ACL is stale" into a refresh storm against Content Server.
        self._refresh_guard = threading.Lock()
        self._refresh_locks: dict[int, _NodeLock] = {}
        self._refresh_failures: dict[int, tuple[float, str]] = {}
        self._refresh_attempts: deque[float] = deque()
        self._identity_lock = threading.Lock()

    # ---- construction -------------------------------------------------

    @classmethod
    def from_settings(cls, settings: Settings) -> ConnectorService:
        from .auth import build_auth
        from .caller import CallerTicketAuth

        transport = Transport(settings)
        # Per-caller identity replaces the process credential outright rather than
        # sitting in front of it: every upstream call then carries the caller's own
        # ticket, and a request that supplied none is refused instead of falling
        # back to the process account.
        transport.auth = (
            CallerTicketAuth(settings)
            if settings.per_caller_identity
            else build_auth(transport, settings)
        )
        client = ContentServerClient(settings, transport)
        store = Store(settings.db_path, binding=_mirror_binding(settings))
        identity = settings.identity
        identity_source = "configured"
        if settings.permission_mode == "mirror" and not identity.groups:
            resolved, _problem = _resolve_groups(client, identity)
            if resolved is not None and resolved != identity:
                identity = resolved
                # Read once from the upstream session, so it is a snapshot with an
                # age: a group removed after this read keeps its grant until the
                # snapshot is refreshed.
                identity_source = "upstream"
        effective = settings.with_overrides(identity=identity)
        mirror = PermissionMirror(effective, identity, identity_source=identity_source)
        sync = SyncEngine(effective, client, store, mirror=mirror)
        health = HealthService(effective, client, store, sync, mirror=mirror)
        return cls(effective, client, store, sync, health, mirror)

    def close(self) -> None:
        self.store.close()

    @contextmanager
    def operation(self) -> Iterator[Deadline]:
        """One budget for a whole tool call: retries, pages and ACL refreshes share it.

        Each layer used to bound itself, so one call could take as long as the product
        of them. Everything that talks to Content Server inside the block checks the
        same deadline, and a call that runs out of it fails as ``upstream_timeout``
        instead of spending minutes on retries nobody is waiting for.
        """
        with operation_deadline(self.settings.operation_deadline_seconds) as deadline:
            yield deadline

    # ---- caller identity ----------------------------------------------

    def _require_caller(self) -> None:
        """Refuse a call from a request that supplied no caller identity.

        In per-caller mode every tool - including the ones that never touch the
        upstream API, like the local mirror and the health report - has to establish
        who is calling first. Otherwise a request with no ticket at all still gets
        answers about the repository, which is the shared identity this mode exists
        to remove.
        """
        if not self.settings.per_caller_identity:
            return
        if current_caller_ticket():
            return
        raise CallerIdentityRequired(
            "per-caller identity is on and this request carried no Content Server ticket",
            hint=(
                f"Send the caller's own ticket in the {self.settings.ticket_header} header on "
                "every MCP request, including reads that answer from the mirror."
            ),
        )

    def _cached_surface(self, tool: str) -> None:
        """Refuse a tool that answers from the process's shared mirror.

        In per-caller mode the mirror is one shared snapshot written by the process
        account: its rows, its ACLs and its tombstones say nothing about what this
        caller may see, and a sync pass run with the caller's restricted visibility
        would rewrite metadata, cursors and deletion candidates for everybody. So the
        cached surfaces are refused rather than reauthorized, and the live tools are
        the way to ask.
        """
        if not self.settings.per_caller_identity:
            return
        raise CapabilityUnsupported(
            tool,
            f"{tool} answers from the connector's shared mirror, which per-caller identity "
            "cannot scope to one caller; use cs_search / cs_get_node / cs_list_children, "
            "which ask Content Server as the caller",
        )

    # ---- permission gate ----------------------------------------------

    def _acl_for(self, node_id: int, *, require: str = SEE) -> tuple[Sequence[Any], float | None]:
        """The ACL to evaluate for a node, read now when the mirror's copy is not enough.

        Four rules, and the last two are what keep a revoked grant from outliving its
        revocation:

        * a tombstoned node has no live ACL. The ACL it had before it was deleted
          describes a document that no longer exists, so it authorizes nothing.
        * a mirrored ACL is used for ``see`` only while it is inside the freshness
          bound and its age is actually known. An ACL with no timestamp has no
          freshness to report, and "unknown" is not "fresh".
        * **a content read is decided live.** ``see_contents`` is the right that opens
          or downloads an item, and a mirrored copy is trusted for up to the freshness
          window - so for that right the window is zero and the ACL is read from the
          server every time. The bound is a metadata tolerance, not a licence to hand
          out bytes after a revocation.
        * once the copy is stale, undated, or not usable for the right being decided,
          the server is asked again. If that read fails, the old copy is not used as a
          fallback: the call fails closed, because a failed refresh cannot establish
          that access still exists.
        """
        row = self.store.get_node(node_id, include_deleted=True)
        if row is not None and row.deleted:
            raise PermissionDenied(
                f"node {node_id} is tombstoned in the mirror; the ACL it carried before "
                "deletion does not authorize a read",
                node_id=node_id,
            )
        entries, synced_at = self.store.get_acl(node_id)
        age = acl_age_seconds(synced_at)
        if (
            require != SEE_CONTENTS
            and entries
            and age is not None
            and age <= self.mirror.acl_max_age_seconds
        ):
            return entries, age
        return self._refresh_acl(node_id, entries, require=require)

    def _refresh_acl(
        self, node_id: int, entries: Sequence[Any], *, require: str = SEE
    ) -> tuple[Sequence[Any], float]:
        """Read one ACL upstream, coalescing concurrent callers.

        Three limits, all of them about a caller's ability to spend the server's
        capacity:

        * **One in-flight refresh per node.** Ten concurrent reads of the same stale
          node made ten upstream calls; now one does the work and the rest wait for
          its answer.
        * **A failure cooldown that keeps denying.** A failed refresh used to be
          retried on every call, so an unreachable server got a request per read.
          For ``CSM_ACL_REFRESH_COOLDOWN_SECONDS`` after a failure the gate denies
          without asking again - it was failing closed either way, and this fails
          closed cheaply.
        * **A refresh budget.** A caller that names many distinct nodes can still
          force one refresh per node; ``CSM_ACL_REFRESH_BUDGET_PER_MINUTE`` caps the
          upstream reads per minute, after which the gate denies rather than queueing
          more work.

        The bookkeeping both limits need is bounded too. A lock per node and a
        failure record per node are both keyed by an id the caller chose, so neither
        may accumulate without limit: locks are evicted once idle and the registry is
        over its cap, and a cooldown record is dropped when it expires.
        """
        with self._node_refresh(node_id):
            # Another caller may have refreshed it while this one waited - which is
            # only an answer for a metadata read: a content read is decided on a read
            # taken for it, not on one that happened while it queued.
            entries_now, synced_now = self.store.get_acl(node_id)
            age_now = acl_age_seconds(synced_now)
            if (
                require != SEE_CONTENTS
                and entries_now
                and age_now is not None
                and age_now <= self.mirror.acl_max_age_seconds
            ):
                return entries_now, age_now
            cooling = self._cooldown_remaining(node_id)
            if cooling is not None:
                raise PermissionUnknown(
                    f"the mirrored ACL for node {node_id} is past its freshness bound and its "
                    f"last refresh failed; failing closed for another {cooling:.1f}s instead of "
                    "asking again",
                    node_id=node_id,
                )
            if not self._spend_refresh_budget():
                raise PermissionUnknown(
                    f"the ACL refresh budget of {self.settings.acl_refresh_budget_per_minute} "
                    f"upstream reads per minute is spent, so node {node_id} cannot be "
                    "re-authorized right now; failing closed",
                    node_id=node_id,
                )
            try:
                fresh = self.client.get_permissions(node_id)
            except ConnectorError as exc:
                self._record_refresh_failure(node_id, exc.code)
                if entries:
                    raise PermissionUnknown(
                        f"the mirrored ACL for node {node_id} is past its freshness bound and the "
                        f"refresh failed ({exc.code}); failing closed rather than reusing an old "
                        "grant",
                        node_id=node_id,
                    ) from exc
                raise PermissionUnknown(
                    f"no mirrored ACL for node {node_id} and the upstream read failed "
                    f"({exc.code}); failing closed",
                    node_id=node_id,
                ) from exc
            self._clear_refresh_failure(node_id)
            self.store.set_acl(node_id, fresh)
            return fresh, 0.0

    @contextmanager
    def _node_refresh(self, node_id: int) -> Iterator[None]:
        """Hold one node's refresh lock, keeping the registry of locks bounded."""
        with self._refresh_guard:
            entry = self._refresh_locks.get(node_id)
            if entry is None:
                entry = _NodeLock()
                self._refresh_locks[node_id] = entry
            entry.users += 1
        try:
            with entry.lock:
                yield
        finally:
            with self._refresh_guard:
                entry.users -= 1
                if entry.users == 0:
                    self._prune_refresh_locks_locked()

    def _prune_refresh_locks_locked(self) -> None:
        """Drop idle per-node locks once the registry is over its cap."""
        while len(self._refresh_locks) > REFRESH_LOCK_CAP:
            idle = [node_id for node_id, entry in self._refresh_locks.items() if entry.users == 0]
            if not idle:
                return
            self._refresh_locks.pop(idle[0], None)

    def _cooldown_remaining(self, node_id: int) -> float | None:
        now = time.monotonic()
        with self._refresh_guard:
            failure = self._refresh_failures.get(node_id)
            if failure is not None and failure[0] <= now:
                # Expired: drop it rather than leave one record per node a caller named.
                self._refresh_failures.pop(node_id, None)
                failure = None
        if failure is None:
            return None
        until, _code = failure
        remaining = until - now
        return remaining if remaining > 0 else None

    def _record_refresh_failure(self, node_id: int, code: str) -> None:
        now = time.monotonic()
        with self._refresh_guard:
            self._prune_refresh_failures_locked(now)
            self._refresh_failures[node_id] = (
                now + self.settings.acl_refresh_cooldown_seconds,
                code,
            )

    def _prune_refresh_failures_locked(self, now: float) -> None:
        """Forget cooldown records that have expired; they deny nothing any more."""
        expired = [
            node_id for node_id, (until, _code) in self._refresh_failures.items() if until <= now
        ]
        for node_id in expired:
            self._refresh_failures.pop(node_id, None)

    def _clear_refresh_failure(self, node_id: int) -> None:
        with self._refresh_guard:
            self._refresh_failures.pop(node_id, None)

    def _spend_refresh_budget(self) -> bool:
        """Consume one unit of the per-minute refresh budget, or refuse."""
        window = 60.0
        now = time.monotonic()
        with self._refresh_guard:
            while self._refresh_attempts and now - self._refresh_attempts[0] > window:
                self._refresh_attempts.popleft()
            if len(self._refresh_attempts) >= self.settings.acl_refresh_budget_per_minute:
                return False
            self._refresh_attempts.append(now)
            return True

    def _refresh_identity_if_stale(self) -> None:
        """Re-read group membership when the snapshot is old, or fail closed.

        Group membership read at startup is a snapshot, so a membership removed
        afterwards keeps its grant for as long as the snapshot is trusted. Once
        that is past ``group_max_age_seconds`` the identity is re-read; if the
        re-read cannot establish it, the gate denies instead of continuing on the
        old groups.
        """
        if not self.mirror.identity_stale():
            return
        with self._identity_lock:
            if not self.mirror.identity_stale():
                # Another caller refreshed the snapshot while this one waited.
                return
            self._refresh_identity_locked()

    def _refresh_identity_locked(self) -> None:
        current = self.mirror.identity
        resolved, problem = _resolve_groups(self.client, current, refresh=True)
        if resolved is None:
            raise PermissionUnknown(
                "the mirrored identity's group membership could not be refreshed after "
                f"{int(self.mirror.identity_age_seconds())}s; failing closed ({problem})",
            )
        # A complete snapshot is new data, so the age restarts with it. An
        # incomplete or unreadable one never reaches here, which is what keeps a
        # timestamp from being reset by a read that established nothing.
        self.mirror.update_identity(resolved)

    def _gate(self, node_id: int, *, require: str = SEE) -> None:
        """Refuse a call the mirrored identity may not make.

        ``see`` answers "may this identity know the node exists"; anything that
        hands back bytes - a rendition list, a rendition download - passes
        ``see_contents`` instead, because Content Server defines See as seeing the
        item's name and See Contents as opening or downloading it.

        Every tool that reaches a specific node goes through here, including
        ``cs_permissions`` and the change feed: an ACL is itself information about
        a node, and handing it out ungated is the same disclosure as handing out
        the node.
        """
        if not self.mirror.enabled:
            return
        self._refresh_identity_if_stale()
        entries, age = self._acl_for(node_id, require=require)
        self.mirror.require(
            entries,
            require=require,
            acl_age_seconds=age,
            node_id=node_id,
            freshness_required=True,
        )

    def _filter(self, nodes: Sequence[Node], *, require: str = SEE) -> tuple[Node, ...]:
        """Apply the mirror to a result set (mirror mode only).

        A row the identity may not see is dropped, which is right: Content Server
        filtered the page for the service account and this is the local pass that
        removes what the mirrored identity may not see. A row whose ACL could not be
        established is **not** dropped - it ends the result instead. Dropping it
        returned a short list that looked complete, so a document the caller may read
        went missing behind rows it may not, and the caller had no way to tell. An
        explicit ``permission_unknown`` is the honest answer to "I did not look".
        """
        if not self.mirror.enabled:
            return tuple(nodes)
        kept: list[Node] = []
        undetermined: list[int] = []
        for node in nodes:
            try:
                self._refresh_identity_if_stale()
                entries, age = self._acl_for(node.id, require=require)
            except PermissionUnknown:
                undetermined.append(node.id)
                continue
            except PermissionDenied:
                # A tombstoned row, or a group snapshot that cannot be refreshed:
                # closed, and closed rows are simply not shown.
                continue
            decision = self.mirror.decide(
                entries, require=require, acl_age_seconds=age, freshness_required=True
            )
            if not decision.known:
                undetermined.append(node.id)
                continue
            if decision.allowed:
                kept.append(node)
            else:
                logger.debug("filtered node %s: %s", node.id, decision.reason)
        if undetermined:
            # What the caller gets is the condition, not the objects: the ids of rows
            # whose visibility was never established are exactly the nodes this
            # identity has no proven right to know exist, so naming them (or counting
            # them) is the disclosure the fail-closed answer was protecting. The
            # detail goes to the operator's log.
            logger.warning(
                "%d of %d result rows could not be authorized (node ids: %s); failing the "
                "page closed",
                len(undetermined),
                len(nodes),
                ", ".join(str(node_id) for node_id in undetermined[:20]),
            )
            raise PermissionUnknown(
                "some result rows could not be authorized, so this page cannot be "
                "presented as a complete list"
            )
        return tuple(kept)

    # ---- tools --------------------------------------------------------

    def search(
        self,
        *,
        query: str | None = None,
        where: str | None = None,
        parent_id: int | None = None,
        limit: int = 25,
        page: int = 1,
    ) -> dict[str, Any]:
        self._require_caller()
        result = self.client.search(
            query=query, where=where, parent_id=parent_id, limit=limit, page=page
        )
        nodes = self._filter(result.nodes)
        filtered_out = len(result.nodes) - len(nodes)
        payload: dict[str, Any] = {
            "ok": True,
            "nodes": [node.to_dict() for node in nodes],
            "page": result.page,
            "limit": result.limit,
            "total": result.total,
            "has_more": result.has_more,
            "next_page": result.next_page,
            "source": "upstream",
        }
        if self.mirror.enabled:
            payload["permission_mode"] = "mirror"
            payload["filtered_out"] = filtered_out
        return payload

    def get_node(self, node_id: int) -> dict[str, Any]:
        self._require_caller()
        self._gate(node_id)
        node = self.client.get_node(node_id)
        return {"ok": True, "node": node.to_dict()}

    def list_children(self, node_id: int, *, page: int = 1, limit: int = 100) -> dict[str, Any]:
        self._require_caller()
        self._gate(node_id)
        result = self.client.list_children(node_id, page=page, limit=limit)
        nodes = self._filter(result.nodes)
        return {
            "ok": True,
            "parent_id": node_id,
            "children": [node.to_dict() for node in nodes],
            "page": result.page,
            "limit": result.limit,
            "total": result.total,
            "has_more": result.has_more,
            "next_page": result.next_page,
        }

    def list_versions(self, node_id: int) -> dict[str, Any]:
        """Version history, oldest first, saying whether it is the whole history.

        A partial listing used to come back looking complete, with ``latest`` taken
        from its last entry - which, for a listing that stopped early, is an old
        version presented as the current one. The answer now carries
        ``versions_complete``, and ``latest`` is only reported when the walk saw
        everything.
        """
        self._require_caller()
        self._gate(node_id)
        history = self.client.list_versions(node_id)
        payload: dict[str, Any] = {
            "ok": True,
            "node_id": node_id,
            "versions": [version.to_dict() for version in history.versions],
            "latest": history.latest.version_number if history.latest else None,
            "versions_complete": history.complete,
        }
        if not history.complete:
            payload["versions_note"] = (
                "this history is partial "
                f"({history.reason or 'the listing stopped before the last page'}), so `latest` "
                "is not reported: the newest version is not known"
            )
        return payload

    def list_renditions(self, node_id: int, *, version: int | None = None) -> dict[str, Any]:
        self._require_caller()
        self._gate(node_id, require=SEE_CONTENTS)
        resolved = self._resolve_version(node_id, version)
        renditions = self.client.list_renditions(node_id, resolved)
        return {
            "ok": True,
            "node_id": node_id,
            "version": resolved,
            "renditions": [rendition.to_dict() for rendition in renditions],
        }

    def fetch_rendition(
        self, node_id: int, *, rendition_type: str | None = None, version: int | None = None
    ) -> dict[str, Any]:
        """Download one rendition, gated on ``see_contents``.

        Two rules, both from what the documents actually say:

        * **``see_contents``, not ``see``.** See reveals that an item exists; See
          Contents is what opens or downloads it. A download path that accepted
          ``see`` would hand out bytes to an identity that may only know the item
          is there.
        * **No assumed rendition type.** No document publishes a factory-default
          list of ``rendition_type`` values, and a document need not have a PDF,
          so when the caller names no type the first type the rendition list
          returns is used and reported back with ``rendition_type_source``.
          Nothing here defaults to ``"pdf"``.
        """
        self._require_caller()
        self._gate(node_id, require=SEE_CONTENTS)
        resolved = self._resolve_version(node_id, version)
        from_list = not rendition_type
        if not rendition_type:
            rendition_type = self._first_rendition_type(node_id, resolved)
        file = self.client.download_rendition(
            node_id,
            rendition_type=rendition_type,
            version_number=resolved,
            cache_dir=self._rendition_cache_dir(),
        )
        payload: dict[str, Any] = {"ok": True, "rendition": file.to_dict()}
        # The file lands on the host running this connector, which is not necessarily
        # the host the client runs on. Handing back a bare path let a remote client
        # treat a server-local path as its own and fail somewhere else entirely.
        payload["path_scope"] = (
            "the path is on the host running this connector, not on the client's "
            "machine: a client on another host cannot open it directly and needs the "
            "connector to hand it the bytes"
        )
        if from_list:
            payload["rendition_type_source"] = "rendition list (no type was requested)"
        return payload

    def _acting_identity(self) -> tuple[Identity | None, str, str | None]:
        """Whose permissions a report describes: the caller's, or the configured one.

        In per-caller mode the process holds no identity of its own. The request's
        ticket is the caller, and the configured identity describes nobody: reporting
        it answered "what may this caller do" by evaluating the configured
        principal's ACL entries, which is the same class of mistake as serving one
        caller another caller's rows. So the caller is resolved from the upstream
        session, and when that cannot be established the local evaluation is left out
        rather than guessed.

        Returns ``(identity, source, problem)``; ``identity`` is ``None`` only when it
        could not be established, and ``problem`` then says why.
        """
        if not self.settings.per_caller_identity:
            return self.settings.identity, "configured", None
        try:
            me = self.client.whoami()
        except ConnectorError as exc:
            return None, "unresolved", f"the caller's identity could not be read ({exc.code})"
        user = (me.get("user") or "").strip()
        if not user:
            return None, "unresolved", "the upstream session did not name the caller"
        return (
            Identity(
                user=user,
                groups=tuple(me.get("groups") or ()),
                display_name=me.get("display_name"),
                user_id=me.get("id"),
                group_ids=tuple(me.get("group_ids") or ()),
                groups_complete=bool(me.get("groups_complete", False)),
            ),
            "caller",
            None,
        )

    def permissions(self, node_id: int) -> dict[str, Any]:
        """What the acting identity may do on a node, without handing out the ACL.

        Three rules, each of which used to be broken:

        * **A permission read is a node read.** An ACL names every member and every
          right on the node, so the gate runs first, exactly as it does for the
          node itself.
        * **The whole ACL is operator material.** By default the answer carries the
          entries that apply to the acting identity - its own grants and public
          ones - and says so with ``acl_scope: "identity"``. The full list is only
          returned when the operator turned on ``CSM_EXPOSE_RAW_ACL``, which
          ``Settings.validate`` refuses in mirror mode and which a See-only caller
          does not get either: knowing that a node exists is not permission to read
          its access list.
        * **Passthrough never answers from the cache.** Content Server decides in
          passthrough mode, so the ACL is read upstream on every call and the
          mirror's copy is refreshed from it. Serving the mirrored copy would report
          a permission state that may be hours old as if it were current, and
          falling back to it when the read fails would be worse: a failed read is
          not evidence that the old grants still stand.
        * **The identity is the caller's.** With per-caller identity the report
          describes whoever this request's ticket belongs to, resolved from the
          upstream session, and the entries it shows are that identity's own. When
          the caller cannot be resolved the access list is omitted instead of being
          filtered for the configured principal, which would name the wrong person's
          grants.
        """
        self._require_caller()
        self._gate(node_id)
        raw_allowed = self.settings.expose_raw_acl and (
            not self.mirror.enabled or self._holds(node_id, SEE_CONTENTS)
        )
        if self.mirror.enabled:
            entries, synced_at = self.store.get_acl(node_id)
            source = "mirror"
            if not entries:
                entries = self.client.get_permissions(node_id)
                self.store.set_acl(node_id, entries)
                source = "upstream"
            payload: dict[str, Any] = {
                "ok": True,
                "node_id": node_id,
                "identity": self.mirror.identity.to_dict(),
                "permission_mode": self.settings.permission_mode,
                "entries": [entry.to_dict() for entry in entries],
                "acl_synced_at": synced_at,
                "source": source,
                "acl_scope": "full",
                "effective_rights": sorted(self.mirror.rights_for(entries)),
            }
            if not raw_allowed:
                scoped = self.mirror.entries_for(entries)
                payload["entries"] = [entry.to_dict() for entry in scoped]
                payload["acl_scope"] = "identity"
                payload["acl_note"] = (
                    "entries are the grants that apply to the acting identity; the node's "
                    "whole access list is operator-only"
                )
            return payload

        # Passthrough: Content Server decides, for the identity whose credential is
        # in use, so the only honest answer is a live read.
        entries = self.client.get_permissions(node_id)
        self.store.set_acl(node_id, entries)
        identity, identity_source, problem = self._acting_identity()
        payload = {
            "ok": True,
            "node_id": node_id,
            "identity": identity.to_dict() if identity is not None else None,
            "identity_source": identity_source,
            "permission_mode": self.settings.permission_mode,
            "entries": [],
            "acl_synced_at": self.store.get_acl(node_id)[1],
            "source": "upstream",
            "acl_scope": "full" if raw_allowed else "identity",
            # Passthrough means Content Server decides, for the identity whose
            # credentials we hold. Reporting a locally computed answer here would be
            # a guess dressed as a fact.
            "effective_rights": None,
            "note": (
                "passthrough mode: access is enforced by Content Server for the "
                "authenticated identity, so no local evaluation is reported"
            ),
        }
        if raw_allowed:
            payload["entries"] = [entry.to_dict() for entry in entries]
            return payload
        if identity is None:
            # No established identity means no entry can be shown as "yours": any
            # list here would be some other principal's grants.
            payload["acl_scope"] = "omitted"
            payload["acl_note"] = (
                f"{problem}; the node's access list is omitted because the acting "
                "identity could not be established, so no entry can be attributed to it"
            )
            return payload
        scoped = entries_for_identity(entries, identity)
        payload["entries"] = [entry.to_dict() for entry in scoped]
        payload["acl_note"] = (
            "entries are the grants that apply to the acting identity; the node's "
            "whole access list is operator-only (CSM_EXPOSE_RAW_ACL)"
        )
        return payload

    def _holds(self, node_id: int, right: str) -> bool:
        """Whether the acting identity holds ``right``, without raising."""
        try:
            entries, age = self._acl_for(node_id, require=right)
            self.mirror.require(entries, require=right, acl_age_seconds=age, node_id=node_id)
        except PermissionDenied:
            return False
        return True

    def whoami(self) -> dict[str, Any]:
        self._require_caller()
        resolved: dict[str, Any] | None = None
        upstream_error: dict[str, Any] | None = None
        try:
            resolved = self.client.whoami()
        except ConnectorError as exc:
            upstream_error = exc.to_dict()
        return {
            "ok": True,
            "configured_identity": self.settings.identity.to_dict(),
            "upstream_identity": resolved,
            "upstream_error": upstream_error,
            "auth_mode": self.settings.auth_mode,
            "permission_mode": self.settings.permission_mode,
            "base_url": self.settings.base_url,
        }

    def health_check(self, *, deep: bool = False, operator: bool = False) -> dict[str, Any]:
        """The health report, with ``ok`` meaning what it says.

        ``ok`` used to be "not down", so a degraded connector - stale mirror, failed
        sync pass, throttled upstream - answered ``ok: true`` and an agent that
        branched on it would treat a stale answer as a current one. It is now true
        only when every check passed.

        Two audiences, two reports. A caller gets the verdict and why - what it needs
        to decide whether to trust a negative answer - and not the operator's
        diagnostics: the probe node's identity, mirror counts and cursors, and
        transport metrics describe the deployment, not the caller's access.
        ``operator=True`` is for the CLI, which runs on the operator's own host; it is
        not reachable from an MCP tool.
        """
        self._require_caller()
        report = self.health.check(deep=deep) if operator else self.health.caller_report(deep=deep)
        return {"ok": report["status"] == "ok", "health": report}

    def readiness(self) -> dict[str, Any]:
        """Readiness, which is not liveness: can this connector be trusted now?"""
        self._require_caller()
        return self.health.readiness()

    def sync_status(self) -> dict[str, Any]:
        self._require_caller()
        self._cached_surface("cs_sync_status")
        return {"ok": True, "sync": self.sync.status()}

    def sync_now(self, *, mode: str = "incremental", max_seconds: float = 60.0) -> dict[str, Any]:
        self._require_caller()
        # Sync is operator-only: it writes the shared mirror, the cursor and the
        # deletion candidates, and a caller's restricted view must not be allowed to
        # decide any of that. The CLI's `sync` subcommand is the operator's route.
        self._cached_surface("cs_sync_now")
        # An MCP tool argument is JSON somebody else wrote: a mode of "Full" or a
        # duration of "60" used to reach the engine as-is, and a duration of -1 or NaN
        # silently meant "no budget" because a false-y or non-finite deadline is the
        # same as none. Refusing the shape is the honest answer.
        mode = _validated_sync_mode(mode)
        budget = _validated_sync_seconds(max_seconds)
        # The pass has a budget of its own, and it is the caller's: a 120s pass must
        # not be cut at the tool call's default deadline, and a 0 (no budget) must not
        # inherit one. So the operation deadline for this call is the pass's budget.
        with operation_deadline(budget if budget else None):
            stats = self.sync.run(mode=mode, deadline_seconds=budget)
        # A pass changes what readiness would say, so the cached verdict goes.
        self.health.invalidate_readiness()
        # An incomplete pass is not a success. ``ok: true`` next to
        # ``complete: false`` told an agent the sync worked when the mirror had just
        # failed to advance its cursor, so the flag now follows the pass.
        return {"ok": stats.complete, "pass": stats.to_dict(), "sync": self.sync.status()}

    def local_search(self, query: str, *, limit: int = 25, offset: int = 0) -> dict[str, Any]:
        """Search the mirror, applying the gate *before* the page is cut.

        The limit used to be applied by the store, and the permission filter ran
        afterwards on that page - so rows the identity may not see could occupy the
        whole page and hide rows it may, and the caller was told there was nothing
        else. The gate now runs first, page by page, and the search stops when it has
        ``limit`` rows it may show.

        A row whose ACL cannot be established ends the search with
        ``permission_unknown`` instead of being skipped: skipping it is what made a
        partial answer look like the whole one.

        ``offset`` is where to start, and ``next_offset`` comes back whenever there is
        more to read: the search can stop at the scan budget before it reaches
        ``limit``, and an answer that says ``has_more`` without saying where to resume
        left the caller with no way to reach the rows it had just been told about.
        Every row before ``next_offset`` was scanned, shown or withheld, so continuing
        there neither repeats nor skips a row the mirror did not change underneath it.

        Paging is **best effort, not a snapshot**. An offset is a position in a live
        mirror that sync passes keep rewriting: a pass that inserts, deletes or renames
        rows between two pages moves the rows under the offset, so a later page can
        repeat a row an earlier one showed or step over one that shifted. A caller that
        needs an exact count or a consistent cut takes it from the live search, and one
        that needs to know what moved while it read polls the change feed.
        """
        self._require_caller()
        self._cached_surface("cs_local_search")
        offset = max(0, offset)
        limit = max(1, min(limit, LOCAL_SEARCH_MAX_PAGE))
        if not self.mirror.enabled:
            # One row past the page is enough to know whether there is more, so the
            # continuation is established rather than guessed. The store's own cap
            # allows that extra row; a page size above it would lose the lookahead.
            rows = self.store.local_search(query, limit=limit + 1, offset=offset)
            page = rows[:limit]
            more = len(rows) > limit
            payload: dict[str, Any] = {
                "ok": True,
                "nodes": [row.node.to_dict() for row in page],
                "count": len(page),
                "limit": limit,
                "source": "mirror",
                "mirror_lag_seconds": self.sync.status().get("lag_seconds"),
                # Always answered, not only when it is true: a caller that has to
                # tell a missing key from a false one cannot read this as a contract.
                "has_more": more,
            }
            if more:
                payload["next_offset"] = offset + len(page)
            return payload

        visible: list[dict[str, Any]] = []
        scanned = 0
        undetermined: list[int] = []
        exhausted = False
        budget_hit = False
        chunk = max(1, min(limit, LOCAL_SEARCH_CHUNK))
        while len(visible) < limit:
            rows = self.store.local_search(query, limit=chunk, offset=offset)
            if not rows:
                exhausted = True
                break
            scanned += len(rows)
            for row in rows:
                # Consumed whether it is shown or withheld: a row the gate hides was
                # still scanned, and the offset the caller resumes from has to step
                # over it instead of offering it again.
                offset += 1
                decision = self.mirror.decide(
                    row.acl,
                    require=SEE,
                    acl_age_seconds=acl_age_seconds(row.acl_synced_at),
                    freshness_required=True,
                )
                if not decision.known:
                    undetermined.append(row.node.id)
                    continue
                if decision.allowed:
                    visible.append(row.node.to_dict())
                    if len(visible) >= limit:
                        break
            if scanned >= LOCAL_SEARCH_SCAN_LIMIT:
                # The scan budget stopped the walk, not the end of the match set. Ask
                # whether a row remains, so the answer does not claim there is nothing
                # more when the connector simply stopped looking.
                budget_hit = True
                break
        if undetermined:
            # The condition, not the objects: how many rows could not be authorized and
            # which ones they are is what the fail-closed answer exists to withhold. The
            # ids go to the operator's log, where the mirror's own rows can be named.
            logger.warning(
                "%d of %d mirrored rows could not be authorized from their ACL (node ids: "
                "%s); failing the search closed",
                len(undetermined),
                scanned,
                ", ".join(str(node_id) for node_id in undetermined[:20]),
            )
            raise PermissionUnknown(
                "some mirrored rows could not be authorized from their ACL, so this search "
                "cannot be presented as a complete answer"
            )
        if budget_hit and len(visible) < limit:
            budget_hit = bool(self.store.local_search(query, limit=1, offset=offset))
        has_more = budget_hit or (not exhausted and len(visible) >= limit)
        payload = {
            "ok": True,
            "nodes": visible,
            "count": len(visible),
            "limit": limit,
            "source": "mirror",
            "mirror_lag_seconds": self.sync.status().get("lag_seconds"),
            "scanned": scanned,
            "has_more": has_more,
        }
        if has_more:
            payload["next_offset"] = offset
        return payload

    def changes(self, *, since_seq: int = 0, limit: int = 100) -> dict[str, Any]:
        """The mirror's change log, scoped to what the acting identity may see.

        Three things this feed must not do:

        * **Disclose the whole repository.** The log covers every node the mirror
          holds. A caller that may not see a node must not learn that it was added,
          updated or removed, so each record is checked against the same gate the
          rest of the tools use.
        * **Count what it hid.** ``filtered_out`` told a caller exactly how much
          activity it was not allowed to see; a count of hidden rows is a fact about
          other people's documents. Hidden rows are simply absent.
        * **Leak the global sequence.** ``global_last_seq`` and any gap arithmetic
          over raw sequence numbers reveal activity that was filtered out. The
          cursor is the last sequence this page actually scanned, ``has_more`` says
          whether more remain, and nothing else about the log's position is
          reported.

        Removal notices are neutral on purpose. "The node was deleted" and "the node
        left the configured roots" are different facts, and the second one says the
        document still exists somewhere the caller cannot see; the feed reports both
        as ``removed``, without the mirror's ``source``, so it cannot be used to
        probe for documents outside the caller's view.
        """
        self._require_caller()
        self._cached_surface("cs_changes")
        records = self.store.changes_since(since_seq, limit=limit)
        visible = [record for record in records if self._change_visible(record)]
        last_scanned = records[-1].seq if records else since_seq
        return {
            "ok": True,
            "changes": [_neutral_change(record) for record in visible],
            "count": len(visible),
            "last_seq": last_scanned,
            "has_more": last_scanned < self.store.last_seq(),
        }

    def _change_visible(self, record: ChangeRecord) -> bool:
        """Whether one change-log row may be shown to the acting identity."""
        if not self.mirror.enabled:
            return True
        row = self.store.get_node(record.node_id, include_deleted=True)
        if row is None:
            return False
        decision = self.mirror.decide(
            row.acl,
            require=SEE,
            acl_age_seconds=acl_age_seconds(row.acl_synced_at),
        )
        return decision.allowed

    def audit(
        self,
        node_id: int,
        *,
        since: str | None = None,
        until: str | None = None,
        page: int = 1,
        limit: int = 100,
        include_labels: bool = False,
    ) -> dict[str, Any]:
        """One page of audit rows, and whether it is the whole trail.

        ``event_type`` stays the integer Content Server sent. ``include_labels``
        adds an advisory ``event_type_label`` for the codes the OpenText
        administration guide names; unlisted codes keep the integer and get no
        label (see :mod:`content_server_mcp.audit_labels`).

        Two things the answer must not overstate:

        * **Pagination.** The upstream call is paged, so a page presented as the trail
          let a caller read a window as complete while rows sat on a later page.
          ``audit_complete`` says whether ``events[]`` is everything the server holds
          for this window, with ``has_more`` / ``next_page`` and an ``audit_note`` when
          it is not.
        * **Precision.** ``since`` / ``until`` are applied upstream as dates
          (``format: date``), so the filter has day precision. A caller that passes a
          timestamp gets the whole day it falls in, and the answer says so instead of
          implying a timestamp filter the server does not have.
        """
        self._require_caller()
        self._gate(node_id)
        listing = self.client.audit_listing(
            node_id, since=since, until=until, page=page, limit=limit
        )
        payload: dict[str, Any] = {
            "ok": True,
            "node_id": node_id,
            "events": [event.to_dict(include_label=include_labels) for event in listing.events],
            "count": len(listing.events),
            "page": listing.page,
            "limit": listing.limit,
            "total": listing.total,
            "has_more": listing.has_more,
            "next_page": listing.next_page,
            "audit_complete": listing.complete,
        }
        if since or until:
            payload["date_filter_precision"] = (
                "upstream filters audit by date (YYYY-MM-DD), so since/until were "
                "applied as whole days: a time of day in either is truncated, not "
                "honoured"
            )
        if not listing.complete:
            payload["audit_note"] = listing.reason or (
                "this is one page of the audit trail, not the whole of it"
            )
        if include_labels:
            payload["event_type_labels"] = (
                "advisory: from the OpenText administration guide, not a 26.4 enum; "
                "unlisted codes keep the integer and get no label"
            )
        return payload

    # ---- helpers ------------------------------------------------------

    def _rendition_cache_dir(self) -> str | None:
        """Where a rendition may land: a per-caller directory in per-caller mode.

        The cache is a directory on the server, and in per-caller mode two callers
        must not share it: a file one caller was allowed to fetch would otherwise sit
        at a path the next caller's fetch overwrites or reads. The directory is named
        from a hash of the caller's ticket, so it is stable for a session and holds
        no secret.
        """
        namespace = caller_cache_namespace()
        if namespace is None:
            return None
        base = self.settings.rendition_cache_dir.rstrip("/") or "."
        return f"{base}/{namespace}"

    def _first_rendition_type(self, node_id: int, version: int) -> str:
        """The first ``rendition_type`` the rendition list reports for a version."""
        renditions = self.client.list_renditions(node_id, version)
        if not renditions:
            raise RenditionMissing(node_id, version_number=version)
        return renditions[0].rendition_type

    def _resolve_version(self, node_id: int, version: int | None) -> int:
        """The version to act on: the one asked for, or the latest one known to be latest.

        "Latest" is only usable when the history is complete. Taking the last entry of
        a partial listing would fetch an older version and report it as current, so a
        partial history raises instead and the caller passes an explicit version.
        """
        if version is not None and version > 0:
            return version
        history = self.client.list_versions(node_id)
        if not history.versions:
            return 0
        latest: NodeVersion | None = history.latest
        if latest is None:
            raise VersionHistoryIncomplete(
                f"node {node_id} has more versions than one listing returns "
                f"({history.reason or 'the listing was truncated'}), so the latest version "
                "cannot be established; pass `version` explicitly",
                node_id=node_id,
            )
        return latest.version_number


def _validated_sync_mode(mode: Any) -> str:
    """The sync mode, or a refusal naming what was accepted.

    The engine treats anything that is not ``full`` as a delta, so a mode of
    ``"Full"``, ``"full "`` or ``7`` ran a delta and reported it under the name it was
    given. That is a caller reading a delta as a reconciliation.
    """
    if not isinstance(mode, str):
        raise InvalidRequest(
            f"sync mode must be a string, not {type(mode).__name__}",
            hint="Use 'incremental' or 'full'.",
            details={"mode": repr(mode)},
        )
    normalized = mode.strip().lower()
    if normalized not in SYNC_MODES:
        raise InvalidRequest(
            f"unknown sync mode {mode!r}",
            hint="Use 'incremental' for a bounded modified-date window or 'full' for a walk of the roots.",
            details={"mode": mode, "accepted": list(SYNC_MODES)},
        )
    return normalized


def _validated_sync_seconds(value: Any) -> float:
    """A sync budget in seconds, or a refusal.

    ``0`` disables the budget, which is why a negative number or ``NaN`` reaching the
    engine was not harmless: both are false-y or unorderable in the same way, so the
    pass ran unbounded while the caller believed it had asked for a short one.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvalidRequest(
            f"max_seconds must be a number, not {type(value).__name__}",
            hint="Pass seconds as a number, or 0 for no budget.",
            details={"max_seconds": repr(value)},
        )
    seconds = float(value)
    if not math.isfinite(seconds):
        raise InvalidRequest(
            f"max_seconds must be a finite number, not {seconds!r}",
            hint="Pass seconds as a number, or 0 for no budget.",
            details={"max_seconds": repr(value)},
        )
    if seconds < 0:
        raise InvalidRequest(
            f"max_seconds must be zero or more, not {seconds}",
            hint="0 disables the budget; a negative duration is not a shorter one.",
            details={"max_seconds": seconds},
        )
    if seconds > SYNC_MAX_SECONDS:
        raise InvalidRequest(
            f"max_seconds must be at most {SYNC_MAX_SECONDS:g}, not {seconds}",
            hint="A pass is meant to be one bounded step; run it again for more work.",
            details={"max_seconds": seconds, "maximum": SYNC_MAX_SECONDS},
        )
    return seconds


def _neutral_change(record: ChangeRecord) -> dict[str, Any]:
    """One change-log row as a caller may see it: no source, no removed-reason."""
    kind = "removed" if record.kind == "deleted" else record.kind
    return {"seq": record.seq, "node_id": record.node_id, "kind": kind, "at": record.at}


def _mirror_binding(settings: Settings) -> dict[str, Any]:
    """What this mirror belongs to: server, root scope, mode and principal.

    The mirror is metadata and ACLs for one repository, read as one account and
    evaluated for one identity. Any of those changing means the file describes a
    different deployment, and the store refuses it rather than answering from
    another deployment's cache.
    """
    return {
        "server": _server_identity(settings.base_url),
        "roots": list(settings.sync_roots),
        "permission_mode": settings.permission_mode,
        "identity": settings.identity.user,
        "account": settings.username,
    }


def _server_identity(base_url: str) -> str:
    """A comparable form of the base URL: origin plus context path."""
    parts = urlsplit(base_url)
    path = (parts.path or "").rstrip("/")
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"{parts.scheme.lower()}://{(parts.hostname or '').lower()}:{port}{path}"


def _resolve_groups(
    client: ContentServerClient, identity: Identity, *, refresh: bool = False
) -> tuple[Identity | None, str | None]:
    """Fill in the identity's member ids and groups, but only from a source about it.

    ``GET /api/v1/auth`` and ``GET /api/v2/members/memberof`` describe the
    *authenticated* user. In mirror mode the authenticated user is usually a
    service account, so its ids and groups say nothing about the identity being
    mirrored. Trusting them would grant the wrong ACLs, which is exactly the kind
    of quiet wrongness a permission layer must not have: when the names differ,
    nothing is filled in and the caller is told to set CSM_IDENTITY_ID and
    CSM_IDENTITY_GROUPS explicitly.

    The id matters as much as the name here. 26.4 ACL entries carry ``right_id``
    and no name, so without the id a mirrored identity matches no entry at all
    and every gate fails closed.

    Two modes, and the difference is the whole point of a refresh:

    * startup (``refresh=False``) *fills gaps*: an operator-configured group list
      is authoritative and only the missing ids are read, because the operator owns
      that list and the connector is not entitled to overrule it.
    * refresh (``refresh=True``) *replaces* the snapshot with what upstream says,
      including "no groups at all". Merging, or preferring the old list when the
      new one is empty, is how a removed membership keeps its grant for ever - the
      one thing a group snapshot refresh must not do. A snapshot that cannot be
      shown to be complete is refused rather than used: a short list looks exactly
      like a revocation and would revoke access the identity still has.

    Returns ``(identity, None)`` on success and ``(None, reason)`` when nothing
    could be established; the caller decides whether that means "keep the
    configured identity" (startup) or "deny" (refresh).
    """
    try:
        me = client.whoami()
    except ConnectorError as exc:
        logger.warning(
            "cannot resolve the upstream identity for %s (%s); ACL entries will only match "
            "by name. Set CSM_IDENTITY_ID / CSM_IDENTITY_GROUPS explicitly.",
            identity.user,
            exc.code,
        )
        return None, f"the upstream identity read failed ({exc.code})"

    authenticated = (me.get("user") or "").lower()
    if not authenticated or authenticated != (identity.user or "").lower():
        logger.warning(
            "the connector authenticates as %r but mirrors %r, and Content Server has no "
            "cheap 'groups of another user' call; ACL entries will only match by name until "
            "CSM_IDENTITY_ID and CSM_IDENTITY_GROUPS / CSM_IDENTITY_GROUP_IDS are set",
            authenticated or "an unknown user",
            identity.user,
        )
        return None, "the authenticated user is not the mirrored identity"

    complete = bool(me.get("groups_complete", False))
    upstream_groups = tuple(me.get("groups") or ())
    upstream_ids = tuple(me.get("group_ids") or ())
    if refresh:
        if not complete:
            reason = "GET /api/v2/members/memberof did not return a complete page set" + (
                f" ({me.get('groups_error')})" if me.get("groups_error") else ""
            )
            logger.warning(
                "refusing an incomplete group snapshot for %s: %s", identity.user, reason
            )
            return None, reason
        logger.info(
            "refreshed identity %s: %d groups (%d ids) replace the previous snapshot",
            identity.user,
            len(upstream_groups),
            len(upstream_ids),
        )
        return (
            Identity(
                user=identity.user,
                groups=upstream_groups,
                display_name=me.get("display_name") or identity.display_name,
                user_id=me.get("id") if me.get("id") is not None else identity.user_id,
                group_ids=upstream_ids,
                groups_complete=True,
            ),
            None,
        )

    groups = tuple(identity.groups) or upstream_groups
    group_ids = tuple(identity.group_ids) or upstream_ids
    logger.info(
        "resolved identity %s: id=%s, %d groups (%d ids) from the upstream session",
        identity.user,
        me.get("id"),
        len(groups),
        len(group_ids),
    )
    return (
        Identity(
            user=identity.user,
            groups=groups,
            display_name=identity.display_name or me.get("display_name"),
            user_id=identity.user_id if identity.user_id is not None else me.get("id"),
            group_ids=group_ids,
            groups_complete=complete,
        ),
        None,
    )
