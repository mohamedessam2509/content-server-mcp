"""Sync correctness: where a node is, what an index hit may write, when a walk runs.

Each test names the failure it closes, all of them ways the mirror could report a
document that is not there - or miss one that is.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from content_server_mcp.models import Node
from content_server_mcp.simulator.seed import CONTRACTS, POLICIES
from content_server_mcp.store import Store

pytestmark = pytest.mark.sim


def _node(node_id: int, **overrides: Any) -> Node:
    payload: dict[str, Any] = {
        "id": node_id,
        "name": "Contract.pdf",
        "type": 144,
        "subtype": 0,
        "parent_id": 2000,
        "modified_at": "2026-01-01T00:00:00+00:00",
    }
    payload.update(overrides)
    return Node(**payload)


# --- where a node is -------------------------------------------------------


def test_scope_is_decided_from_the_fresh_parent_not_the_stored_chain(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A node moved out of the roots stayed live, because the stored chain was asked.

    The mirror's own parent chain describes where the node used to be; a node that
    moved to a parent outside the configured roots read back fine and was re-applied
    as "moved", so it stayed searchable for ever.
    """
    service.sync.run(mode="full")
    assert service.store.get_node(3004) is not None
    repository.delete_node(3004)
    repository.touch(CONTRACTS)

    moved = _node(3004, name="Moved out", parent_id=None)
    monkeypatch.setattr(service.client, "get_node", lambda node_id, **kwargs: moved)
    stats = service.sync.run(mode="incremental")
    assert stats.out_of_scope >= 1
    assert service.store.get_node(3004) is None


def test_a_row_under_an_unmirrored_parent_is_left_alone_not_deleted(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unknown scope is not a deletion, and it is not a scope claim either."""
    service.sync.run(mode="full")
    repository.delete_node(3004)
    repository.touch(CONTRACTS)

    moved = _node(3004, name="Moved somewhere", parent_id=999999)
    monkeypatch.setattr(service.client, "get_node", lambda node_id, **kwargs: moved)
    stats = service.sync.run(mode="incremental")
    assert stats.unverified >= 1
    assert service.store.get_node(3004) is not None


# --- what an index hit may write -------------------------------------------


def test_an_older_index_hit_does_not_move_the_mirror_backwards(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "mirror.db"))
    try:
        store.upsert_node(_node(9100, name="New name"), source="sync")
        outcome = store.upsert_node(
            _node(9100, name="Old name", modified_at="2025-01-01T00:00:00+00:00"),
            source="sync",
            revive=False,
            index_hit=True,
        )
        assert outcome == "unchanged"
        row = store.get_node(9100)
        assert row is not None and row.node.name == "New name"
    finally:
        store.close()


def test_an_index_hit_older_than_its_window_is_not_inserted(tmp_path: Path) -> None:
    """A hit that predates the window describes a node the mirror never had."""
    store = Store(str(tmp_path / "mirror.db"))
    try:
        outcome = store.upsert_node(
            _node(9101, modified_at="2020-01-01T00:00:00+00:00"),
            source="sync",
            revive=False,
            index_hit=True,
            not_before="2026-01-01T00:00:00+00:00",
        )
        assert outcome == "unchanged"
        assert store.get_node(9101) is None
    finally:
        store.close()


def test_a_fresh_index_hit_is_still_inserted(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "mirror.db"))
    try:
        outcome = store.upsert_node(
            _node(9102, modified_at="2026-06-01T00:00:00+00:00"),
            source="sync",
            revive=False,
            index_hit=True,
            not_before="2026-01-01T00:00:00+00:00",
        )
        assert outcome == "added"
    finally:
        store.close()


# --- the periodic backstop -------------------------------------------------


def test_the_configured_full_resync_interval_reaches_the_dispatcher(service: Any) -> None:
    """FULL_RESYNC_INTERVAL_SECONDS was configured and never read."""
    service.sync.run(mode="full")
    service.store.set_state("last_full_at", "2020-01-01T00:00:00+00:00")
    stats = service.sync.run(mode="incremental")
    assert stats.mode == "full"


def test_a_fresh_full_pass_keeps_the_delta_cheap(service: Any) -> None:
    service.sync.run(mode="full")
    stats = service.sync.run(mode="incremental")
    assert stats.mode == "incremental"


# --- a container that is gone takes its children ---------------------------


def test_tombstoning_a_container_tombstones_its_mirrored_children(
    service: Any, repository: Any
) -> None:
    """A deleted folder left its documents live under a parent the mirror no longer had."""
    service.sync.run(mode="full")
    assert service.store.get_node(3001) is not None  # inside Policies
    repository.delete_node(POLICIES)
    # Deleting a child bumps the parent's modify date upstream; the simulator needs
    # to be told, or the delta has no reason to re-list anything.
    repository.touch(2000)
    stats = service.sync.run(mode="incremental")
    assert stats.deleted >= 2
    assert service.store.get_node(POLICIES) is None
    assert service.store.get_node(3001) is None


# --- the page size the server actually used --------------------------------


def test_completion_uses_the_server_reported_page_size() -> None:
    from content_server_mcp.client import ContentServerClient
    from content_server_mcp.config import Settings
    from content_server_mcp.simulator import PASSWORD
    from content_server_mcp.transport import Response

    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    payload = {
        "results": [
            {"data": {"properties": {"id": index, "name": f"a{index}"}}} for index in range(5)
        ],
        "collection": {"paging": {"total_count": 10, "page_total": 2, "page": 1, "limit": 5}},
    }

    class Transport:
        metrics = type("M", (), {"requests": 0, "snapshot": staticmethod(lambda: {})})()

        def get(self, path: str, **kwargs: Any) -> Response:
            return Response(
                status=200,
                headers={"content-type": "application/json"},
                body=__import__("json").dumps(payload).encode(),
                url=path,
                elapsed_ms=1.0,
            )

        def post_form(self, path: str, form: Any, **kwargs: Any) -> Response:
            return self.get(path)

    client = ContentServerClient(settings, Transport())  # type: ignore[arg-type]
    # The caller asked for 100 per page; the server used 5. Completion has to follow
    # the server's own number, or a capped page looks like the last one.
    page = client.list_children(2000, page=1, limit=100)
    assert page.has_more is True
    assert page.next_page == 2
