"""Deletion detection, and the two races around a tombstone.

A tombstone tells an agent a document was deleted, and an agent cannot check that
claim. So three things have to hold:

* only a node-specific, authoritative deletion response tombstones; a generic JSON
  404 (a proxy, a gateway, a WAF) stays unverified;
* no write path can clear a tombstone outside the transaction that decided to, so a
  concurrent tombstone cannot be overwritten by a stale read;
* sync writers for one database serialize, in one process or several.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from content_server_mcp.config import Settings
from content_server_mcp.errors import NotFound, SyncBusy, error_for_status
from content_server_mcp.models import Node
from content_server_mcp.service import ConnectorService
from content_server_mcp.store import Store

pytestmark = pytest.mark.sim


# --- the classifier --------------------------------------------------------


def test_a_node_specific_error_body_is_authoritative() -> None:
    body = '{"error": {"code": 404, "message": "Node 3004 not found"}}'
    error = error_for_status(404, body, node_id=3004)
    assert isinstance(error, NotFound)
    assert error.details["authoritative"] is True


def test_a_generic_json_404_is_not_authoritative() -> None:
    """A proxy answers JSON too; "not found" about the path is not about the node."""
    for body in (
        '{"error": "not found"}',
        '{"message": "Not Found"}',
        '{"error": {"code": 404, "message": "no route for /api/v2/nodes/3004"}}',
        '{"error": {"code": 404, "message": "Node 9999 not found"}}',
        '{"error": {"code": 404}}',
        "not json at all",
        "",
    ):
        error = error_for_status(404, body, node_id=3004)
        assert isinstance(error, NotFound)
        assert error.details["authoritative"] is False, body


def test_a_node_id_field_is_enough() -> None:
    body = '{"error": {"code": 404, "node_id": 3004}}'
    assert error_for_status(404, body, node_id=3004).details["authoritative"] is True


def test_a_404_without_a_node_id_is_never_authoritative() -> None:
    body = '{"error": {"code": 404, "message": "not found"}}'
    assert error_for_status(404, body).details["authoritative"] is False


# --- no revival outside the write transaction ------------------------------


def _node(node_id: int = 9100) -> Node:
    return Node(id=node_id, name="Contract", type=144, subtype=0, parent_id=2000)


def test_a_tombstone_is_not_cleared_by_a_write_that_refuses_to_revive(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "mirror.db"))
    try:
        assert store.upsert_node(_node(), source="test") == "added"
        assert store.mark_deleted(9100, source="test") is True
        assert store.upsert_node(_node(), source="sync", revive=False) == "unchanged"
        row = store.get_node(9100, include_deleted=True)
        assert row is not None and row.deleted is True
    finally:
        store.close()


def test_another_connection_sees_the_tombstone_before_it_writes(tmp_path: Path) -> None:
    """Two writers on one file: the tombstone lands first, the later write yields."""
    path = str(tmp_path / "mirror.db")
    first = Store(path)
    second = Store(path)
    try:
        first.upsert_node(_node(), source="test")
        assert first.mark_deleted(9100, source="test") is True
        assert second.upsert_node(_node(), source="sync", revive=False) == "unchanged"
        row = second.get_node(9100, include_deleted=True)
        assert row is not None and row.deleted is True
    finally:
        first.close()
        second.close()


def test_a_reviving_write_still_works(tmp_path: Path) -> None:
    store = Store(str(tmp_path / "mirror.db"))
    try:
        store.upsert_node(_node(), source="test")
        store.mark_deleted(9100, source="test")
        assert store.upsert_node(_node(), source="live read", revive=True) == "updated"
        row = store.get_node(9100)
        assert row is not None and row.deleted is False
    finally:
        store.close()


# --- serialized writers ----------------------------------------------------


def test_a_second_writer_cannot_sync_the_same_database(
    sim: Any, make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    settings = make_settings(
        sim.base_url, CSM_DB_PATH=str(tmp_path / "locked.db"), CSM_SYNC_WRITER_LOCK_SECONDS="0"
    )
    service = ConnectorService.from_settings(settings)
    try:
        with service.store.sync_writer_lock(timeout_seconds=5):
            with pytest.raises(SyncBusy) as excinfo:
                service.sync.run(mode="full")
            assert "another process is syncing" in str(excinfo.value)
    finally:
        service.close()


def test_the_lock_is_released_after_a_pass(
    sim: Any, make_settings: Callable[..., Settings], tmp_path: Path
) -> None:
    settings = make_settings(sim.base_url, CSM_DB_PATH=str(tmp_path / "released.db"))
    service = ConnectorService.from_settings(settings)
    try:
        assert service.sync.run(mode="full").complete is True
        assert service.sync.run(mode="incremental").complete is True
    finally:
        service.close()


def test_the_lock_is_per_database_not_per_process(tmp_path: Path) -> None:
    one = Store(str(tmp_path / "one.db"))
    two = Store(str(tmp_path / "two.db"))
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with one.sync_writer_lock(timeout_seconds=5):
            held.set()
            release.wait(timeout=5)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(timeout=5)
        with two.sync_writer_lock(timeout_seconds=1):
            pass  # a different file is a different lock
        with pytest.raises(SyncBusy), one.sync_writer_lock(timeout_seconds=0.1):
            pass
    finally:
        release.set()
        thread.join(timeout=5)
        one.close()
        two.close()
