"""The SQLite mirror: upserts, tombstones, the change log and local search."""

from __future__ import annotations

import pytest

from content_server_mcp.models import Node, PermissionEntry
from content_server_mcp.store import Store


@pytest.fixture
def store(tmp_path: object) -> Store:
    instance = Store(":memory:")
    try:
        yield instance
    finally:
        instance.close()


def make_node(node_id: int = 1, name: str = "Policy.pdf", **kwargs: object) -> Node:
    return Node(id=node_id, name=name, parent_id=2001, **kwargs)  # type: ignore[arg-type]


def test_upsert_reports_added_then_unchanged(store: Store) -> None:
    assert store.upsert_node(make_node(), source="test") == "added"
    assert store.upsert_node(make_node(), source="test") == "unchanged"


def test_upsert_reports_updated_when_metadata_changes(store: Store) -> None:
    store.upsert_node(make_node(), source="test")
    assert store.upsert_node(make_node(name="Policy v2.pdf"), source="test") == "updated"


def test_change_log_records_each_transition(store: Store) -> None:
    store.upsert_node(make_node(), source="test")
    store.upsert_node(make_node(name="renamed.pdf"), source="test")
    store.mark_deleted(1, source="test")
    changes = store.changes_since(0)
    assert [change.kind for change in changes] == ["added", "updated", "deleted"]
    assert store.changes_since(changes[0].seq)[0].kind == "updated"


def test_tombstone_is_idempotent(store: Store) -> None:
    store.upsert_node(make_node(), source="test")
    assert store.mark_deleted(1, source="test") is True
    assert store.mark_deleted(1, source="test") is False
    assert store.get_node(1) is None
    assert store.get_node(1, include_deleted=True) is not None


def test_upsert_resurrects_a_tombstoned_node(store: Store) -> None:
    store.upsert_node(make_node(), source="test")
    store.mark_deleted(1, source="test")
    assert store.upsert_node(make_node(), source="test") == "updated"
    assert store.get_node(1) is not None
    assert [change.kind for change in store.changes_since(0)][-1] == "updated"


def test_acl_round_trip(store: Store) -> None:
    acl = (PermissionEntry(name="Legal", kind="group", rights=("see", "see_contents")),)
    store.upsert_node(make_node(), source="test", acl=acl)
    entries, synced_at = store.get_acl(1)
    assert entries[0].name == "Legal"
    assert entries[0].rights == ("see", "see_contents")
    assert synced_at is not None


def test_set_acl_updates_only_the_acl(store: Store) -> None:
    store.upsert_node(make_node(), source="test")
    store.set_acl(1, [PermissionEntry(name="public", kind="public", rights=("see",))])
    entries, _ = store.get_acl(1)
    assert entries[0].kind == "public"
    assert store.get_node(1) is not None


def test_local_search_finds_by_name_and_description(store: Store) -> None:
    store.upsert_node(make_node(1, "Records Retention Policy.pdf"), source="test")
    store.upsert_node(make_node(2, "Site Plan.pdf", description="retention notes"), source="test")
    store.upsert_node(make_node(3, "Unrelated.docx"), source="test")
    assert {row.node.id for row in store.local_search("retention")} == {1, 2}
    assert store.local_search("nothing-matches") == ()


def test_local_search_survives_fts_syntax_characters(store: Store) -> None:
    store.upsert_node(make_node(1, "ACME-2024: contract (final).pdf"), source="test")
    assert store.local_search("ACME-2024:") != ()


def test_local_search_hides_tombstones_by_default(store: Store) -> None:
    store.upsert_node(make_node(1, "Gone.pdf"), source="test")
    store.mark_deleted(1, source="test")
    assert store.local_search("gone") == ()
    assert len(store.local_search("gone", include_deleted=True)) == 1


def test_counts_and_children(store: Store) -> None:
    store.upsert_node(Node(id=1, name="folder", parent_id=None, container=True), source="test")
    store.upsert_node(Node(id=2, name="child", parent_id=1), source="test")
    store.upsert_node(Node(id=3, name="gone", parent_id=1), source="test")
    store.mark_deleted(3, source="test")
    assert store.children_ids(1) == (2,)
    counts = store.counts()
    assert counts == {"nodes": 3, "live": 2, "deleted": 1, "containers": 1}


def test_state_and_passes(store: Store) -> None:
    store.set_state("search_cursor", "2026-01-01T00:00:00+00:00")
    assert store.get_state("search_cursor") == "2026-01-01T00:00:00+00:00"
    assert store.get_state("missing", "fallback") == "fallback"
    store.record_pass(
        {
            "mode": "incremental",
            "strategy": "search",
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:00:10+00:00",
            "scanned": 5,
            "added": 1,
            "updated": 2,
            "deleted": 1,
            "pages": 2,
            "complete": True,
            "errors": [],
            "cursor": "2026-01-01T00:00:00+00:00",
        }
    )
    passes = store.last_passes()
    assert passes[0]["scanned"] == 5
    assert passes[0]["complete"] is True
