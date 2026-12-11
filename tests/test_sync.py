"""Sync: deltas, deletion propagation and the rule that guards tombstones."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from content_server_mcp.client import ContentServerClient
from content_server_mcp.config import Settings
from content_server_mcp.errors import SyncBusy, UpstreamUnavailable
from content_server_mcp.permissions import PermissionMirror
from content_server_mcp.simulator import SimNode, SimulatorServer
from content_server_mcp.store import Store
from content_server_mcp.sync import SyncEngine

pytestmark = pytest.mark.sim

ROOT = 2000
CONTRACTS = 2002


def make_engine(settings: Settings, client: ContentServerClient, store: Store) -> SyncEngine:
    mirror = PermissionMirror(settings, settings.identity)
    return SyncEngine(settings, client, store, mirror=mirror)


@pytest.fixture
def engine(settings: Settings, service: Any) -> SyncEngine:
    return service.sync


def test_full_walk_mirrors_every_visible_node(engine: SyncEngine, repository: Any) -> None:
    stats = engine.run(mode="full")
    assert stats.complete is True
    assert stats.scanned >= 13
    assert stats.errors == []
    counts = engine.store.counts()
    assert counts["live"] == len(repository.nodes)


def test_second_full_walk_changes_nothing(engine: SyncEngine) -> None:
    engine.run(mode="full")
    stats = engine.run(mode="full")
    assert stats.added == 0
    assert stats.updated == 0
    assert stats.deleted == 0


def test_incremental_picks_up_a_new_document(
    engine: SyncEngine, repository: Any, settings: Settings
) -> None:
    engine.run(mode="full")
    repository.add_node(
        SimNode(
            id=3100,
            name="New Contract Rider.pdf",
            type=144,
            subtype=0,
            parent_id=CONTRACTS,
            container=False,
            owner="alice",
            modified_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    )
    repository.add_version(
        3100,
        name="New Contract Rider.pdf",
        size=10,
        mime_type="application/pdf",
        created_by="alice",
    )
    stats = engine.run(mode="incremental")
    assert stats.complete is True
    assert stats.added == 1
    assert engine.store.get_node(3100) is not None


def test_incremental_updates_a_modified_node(engine: SyncEngine, repository: Any) -> None:
    engine.run(mode="full")
    repository.touch(3001, when=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    repository.nodes[3001].name = "Records Retention Policy 2026 (rev).pdf"
    stats = engine.run(mode="incremental")
    assert stats.updated >= 1
    row = engine.store.get_node(3001)
    assert row is not None
    assert row.node.name.endswith("(rev).pdf")


def test_deletion_propagates_from_a_completed_walk(engine: SyncEngine, repository: Any) -> None:
    engine.run(mode="full")
    assert engine.store.get_node(3004) is not None
    repository.delete_node(3004)
    stats = engine.run(mode="full")
    assert stats.deleted >= 1
    assert engine.store.get_node(3004) is None
    assert engine.store.get_node(3004, include_deleted=True) is not None


def test_targeted_deletion_check_runs_on_a_delta(engine: SyncEngine, repository: Any) -> None:
    """A container that changed is re-listed, so a vanished child is tombstoned."""
    engine.run(mode="full")
    repository.delete_node(3004)  # removing the child bumps nothing by itself...
    repository.touch(CONTRACTS)  # ...so touch the parent, as Content Server does
    stats = engine.run(mode="incremental")
    assert stats.complete is True
    assert engine.store.get_node(3004) is None


def test_deletions_are_skipped_when_the_walk_does_not_complete(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The safety rule: a partial walk must never delete anything.

    The scenario that matters: the tree really did lose a node, the walk that
    would have noticed fails halfway, and the mirror still holds the node. A
    tombstone written here would be a lie; the pass must report itself
    incomplete and delete nothing.
    """
    service.sync.run(mode="full")
    before = service.store.counts()["live"]
    repository.delete_node(3004)

    calls = {"n": 0}
    original = service.client.list_children

    def flaky(node_id: int, *, page: int = 1, limit: int = 100) -> Any:
        calls["n"] += 1
        if calls["n"] >= 3:
            raise UpstreamUnavailable("injected failure mid-walk")
        return original(node_id, page=page, limit=limit)

    monkeypatch.setattr(service.client, "list_children", flaky)
    stats = service.sync.run(mode="full")
    assert stats.complete is False
    assert stats.deleted == 0
    assert service.store.counts()["live"] == before
    assert any("deletions skipped" in error for error in stats.errors)


def test_cursor_is_the_pass_start_time(engine: SyncEngine) -> None:
    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    engine.run(mode="full")
    cursor = engine.store.get_state("search_cursor")
    assert cursor is not None
    parsed = datetime.fromisoformat(cursor)
    assert parsed >= before


def test_deadline_stops_the_pass_and_marks_it_incomplete(
    engine: SyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    engine._monotonic = lambda: next(ticks, 100.0)
    stats = engine.run(mode="full", deadline_seconds=1)
    assert stats.complete is False
    assert any("deadline" in error for error in stats.errors)


def test_concurrent_passes_are_refused(engine: SyncEngine) -> None:
    engine._lock.acquire()
    try:
        with pytest.raises(SyncBusy):
            engine.run(mode="full")
    finally:
        engine._lock.release()


def test_status_reports_freshness(engine: SyncEngine) -> None:
    engine.run(mode="full")
    status = engine.status()
    assert status["mirror"]["live"] > 0
    assert status["lag_seconds"] is not None
    assert status["last_pass"]["complete"] is True
    assert status["running"] is False


def test_upstream_failure_is_recorded(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    server = sim_factory()
    settings = make_settings(server.base_url)
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(settings)
    try:
        server.stop()
        stats = service.sync.run(mode="full")
        assert stats.complete is False
        assert any("upstream_unavailable" in error for error in stats.errors)
        status = service.sync.status()
        assert status["failed_passes"] == 1
        assert status["last_error"]
    finally:
        service.close()


def test_mirror_mode_records_acls(sim: SimulatorServer, make_settings: Callable[..., Any]) -> None:
    from content_server_mcp.service import ConnectorService

    settings = make_settings(sim.base_url, CSM_PERMISSION_MODE="mirror", CSM_IDENTITY_USER="admin")
    service = ConnectorService.from_settings(settings)
    try:
        service.sync.run(mode="full")
        entries, synced_at = service.store.get_acl(3001)
        assert entries, "ACLs should be mirrored when mirror mode is on"
        assert synced_at is not None
    finally:
        service.close()


def test_node_acl_failure_does_not_abort_the_pass(
    engine: SyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable ACL keeps the node out of the mirror's trust, not the pass down."""

    class Exploding(PermissionMirror):
        @property
        def enabled(self) -> bool:
            return True

    engine.mirror = Exploding(engine.settings, engine.settings.identity)
    original = engine.client.get_permissions

    def get_permissions(node_id: int) -> tuple[()]:
        if node_id == 3001:
            from content_server_mcp.errors import UpstreamForbidden

            raise UpstreamForbidden("denied", node_id=node_id)
        return original(node_id)

    monkeypatch.setattr(engine.client, "get_permissions", get_permissions)
    stats = engine.run(mode="full")
    assert stats.complete is True
    assert any("acl for 3001" in error for error in stats.errors)


# --- the delta pass and the difference between "not visible" and "deleted" ----


def test_delta_pass_sends_a_closed_window(
    engine: SyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.run(mode="full")
    sent: list[str] = []
    original = engine.client.search

    def spy(**kwargs: Any) -> Any:
        sent.append(kwargs.get("where") or "")
        return original(**kwargs)

    monkeypatch.setattr(engine.client, "search", spy)
    stats = engine.run(mode="incremental")
    assert stats.complete is True
    assert sent, "the delta pass must send a where clause"
    assert "QLRANGE" in sent[0]
    # an open-ended clause ("2026-01-01..") is what the review flagged
    assert ".." not in sent[0]
    assert stats.window and ".." in stats.window


def test_an_unreadable_search_answer_does_not_move_the_cursor(
    service: Any, sim: SimulatorServer
) -> None:
    """An answer the client cannot read is "I do not know", not "nothing changed"."""
    service.sync.run(mode="full")
    cursor = service.store.get_state("search_cursor")
    live_before = service.store.counts()["live"]

    sim.faults.garbled_search = True
    try:
        stats = service.sync.run(mode="incremental")
    finally:
        sim.faults.garbled_search = False

    assert stats.complete is False
    assert any("protocol" in error.lower() for error in stats.errors)
    assert service.store.get_state("search_cursor") == cursor
    assert stats.deleted == 0
    assert service.store.counts()["live"] == live_before


def test_a_hidden_child_is_not_treated_as_deleted(engine: SyncEngine, repository: Any) -> None:
    engine.run(mode="full")
    repository.nodes[3001].hidden = True
    repository.touch(2001)
    stats = engine.run(mode="incremental")
    assert stats.complete is True
    assert stats.deleted == 0
    assert engine.store.get_node(3001) is not None


def test_a_moved_node_is_re_applied_not_tombstoned(engine: SyncEngine, repository: Any) -> None:
    engine.run(mode="full")
    repository.nodes[3004].parent_id = 2001  # moved out of Contracts
    repository.touch(2002)
    stats = engine.run(mode="incremental")
    assert stats.deleted == 0
    assert stats.moved >= 1
    row = engine.store.get_node(3004)
    assert row is not None
    assert row.node.parent_id == 2001


def test_a_node_that_cannot_be_read_is_left_alone(
    engine: SyncEngine, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine.run(mode="full")
    repository.delete_node(3004)
    repository.touch(2002)

    from content_server_mcp.errors import UpstreamForbidden

    def deny(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamForbidden("denied", node_id=node_id)

    monkeypatch.setattr(engine.client, "get_node", deny)
    stats = engine.run(mode="incremental")
    assert stats.deleted == 0
    assert stats.unverified >= 1
    assert engine.store.get_node(3004) is not None


def test_a_confirmed_404_is_a_deletion(engine: SyncEngine, repository: Any) -> None:
    engine.run(mode="full")
    repository.delete_node(3004)
    repository.touch(2002)
    stats = engine.run(mode="incremental")
    assert stats.deleted >= 1
    assert engine.store.get_node(3004) is None
    assert engine.store.get_node(3004, include_deleted=True) is not None


def test_mirror_mode_keeps_the_last_known_acl_when_the_read_fails(
    sim: SimulatorServer, make_settings: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from content_server_mcp.errors import UpstreamForbidden
    from content_server_mcp.service import ConnectorService

    settings = make_settings(sim.base_url, CSM_PERMISSION_MODE="mirror", CSM_IDENTITY_USER="admin")
    service = ConnectorService.from_settings(settings)
    try:
        service.sync.run(mode="full")
        before, _ = service.store.get_acl(3001)
        assert before

        def deny(node_id: int, **kwargs: Any) -> Any:
            raise UpstreamForbidden("denied", node_id=node_id)

        monkeypatch.setattr(service.client, "get_permissions", deny)
        stats = service.sync.run(mode="full")
        after, _ = service.store.get_acl(3001)
        # an unreadable ACL is not an empty ACL
        assert after == before
        assert any("acl for 3001" in error for error in stats.errors)
    finally:
        service.close()
