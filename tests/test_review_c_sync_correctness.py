"""Sync and history correctness: a partial answer is never presented as the whole one.

Each test pins one of the re-review's correctness findings: a partial version history
returned as complete, a cursor advancing past deletion candidates nobody verified, a
pass that exceeded its page budget leaving nothing behind to resume, change detection
that ignored half the row, and pass records written only after the changes were
applied.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from content_server_mcp.errors import UpstreamUnavailable, VersionHistoryIncomplete
from content_server_mcp.models import Node, NodeVersion, VersionHistory
from content_server_mcp.store import Store

pytestmark = pytest.mark.sim

CONTRACTS = 2002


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


# --- a partial version history is reported as partial ---------------------


def test_a_version_listing_that_cannot_see_the_end_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stopping at the page limit leaves a listing whose last entry is not the newest."""
    from content_server_mcp import client as client_module
    from content_server_mcp.client import ContentServerClient
    from content_server_mcp.config import Settings
    from content_server_mcp.transport import Transport

    full_page = {
        "results": [
            {"data": {"versions": {"version_number": number, "file_name": "d.pdf"}}}
            for number in range(1, 101)
        ]
    }
    settings = Settings(base_url="http://example.invalid/otcs/cs.exe")
    transport = Transport(settings)
    replies = [full_page, {"results": []}]
    transport.get = lambda *args, **kwargs: _FakeResponse(replies.pop(0))  # type: ignore[method-assign]
    client = ContentServerClient(settings, transport)

    # No paging block, a full page, then an empty page: the walk did reach the end.
    whole = client.list_versions(3001)
    assert len(whole.versions) == 100
    assert whole.complete is True

    monkeypatch.setattr(client_module, "MAX_VERSION_PAGES", 1)
    replies = [full_page, full_page]
    transport.get = lambda *args, **kwargs: _FakeResponse(replies.pop(0))  # type: ignore[method-assign]
    truncated = client.list_versions(3001)
    assert truncated.complete is False
    assert truncated.reason and "limit" in truncated.reason
    assert truncated.latest is None


class _FakeResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


def test_a_partial_history_does_not_report_a_latest_version(service: Any) -> None:
    """Its last entry is not the newest version, so ``latest`` must not be claimed."""
    partial = VersionHistory(
        versions=(
            NodeVersion(node_id=3001, version_number=1),
            NodeVersion(node_id=3001, version_number=2),
        ),
        complete=False,
        reason="the listing stopped at its 100-page limit",
    )
    service.client.list_versions = lambda node_id: partial  # type: ignore[method-assign]
    payload = service.list_versions(3001)
    assert payload["versions_complete"] is False
    assert payload["latest"] is None
    assert "partial" in payload["versions_note"]
    assert [version["version_number"] for version in payload["versions"]] == [1, 2]


def test_a_partial_history_refuses_to_guess_the_latest_version(service: Any) -> None:
    """Downloading the last entry of a partial listing reports an old version as current."""
    partial = VersionHistory(
        versions=(NodeVersion(node_id=3001, version_number=1),),
        complete=False,
        reason="the listing stopped at its 100-page limit",
    )
    service.client.list_versions = lambda node_id: partial  # type: ignore[method-assign]
    with pytest.raises(VersionHistoryIncomplete) as excinfo:
        service.list_renditions(3001)
    assert excinfo.value.code == "version_history_incomplete"
    assert "pass `version` explicitly" in excinfo.value.message


def test_an_explicit_version_needs_no_history(service: Any) -> None:
    """A caller that names the version is not affected by an unreadable history."""

    def broken(node_id: int) -> VersionHistory:
        raise UpstreamUnavailable("version listing failed")

    service.client.list_versions = broken  # type: ignore[method-assign]
    assert service.list_renditions(3001, version=1)["version"] == 1


# --- an unverified deletion candidate holds the cursor --------------------


def test_an_unverified_deletion_candidate_keeps_the_pass_unfinished(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advancing the cursor leaves a row nothing will look at again."""
    service.sync.run(mode="full")
    cursor = service.store.get_state("search_cursor")
    repository.delete_node(3004)
    repository.touch(CONTRACTS)

    def broken(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("node read failed")

    monkeypatch.setattr(service.client, "get_node", broken)
    stats = service.sync.run(mode="incremental")

    assert stats.unverified >= 1
    assert stats.complete is False
    assert any("could not be verified" in error for error in stats.errors)
    assert service.store.get_state("search_cursor") == cursor
    assert service.store.get_node(3004) is not None, "an unverified row is not tombstoned"


# --- a pass that runs out of budget leaves something to resume ------------


def test_a_pass_over_its_page_budget_persists_a_continuation(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a record the next pass redoes the same pages and never finishes."""
    # A clock that can be pushed forward, so the resumed pass cannot share a timestamp
    # with the window it resumes: with both in the same second, an assertion about the
    # cursor could not tell the two apart.
    import content_server_mcp.sync as sync_module

    offset = {"seconds": 0.0}
    real_now = sync_module.utc_now

    def shifted() -> str:
        from datetime import datetime, timedelta

        moment = datetime.fromisoformat(real_now()) + timedelta(seconds=offset["seconds"])
        return moment.isoformat(timespec="seconds")

    monkeypatch.setattr(sync_module, "utc_now", shifted)

    service.sync.run(mode="full")
    for node_id in (3001, 3002, 3003, 3004):
        repository.touch(node_id)

    cramped = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=1, sync_page_size=1
    )
    service.sync.settings = cramped
    stats = service.sync.run(mode="incremental")
    assert stats.complete is False
    assert "page budget" in " ".join(stats.errors)

    continuation = service.sync.continuation()
    assert continuation is not None
    assert continuation["kind"] == "delta"
    assert continuation["window"]["since"] and continuation["window"]["until"]
    assert continuation["root_cursor"]["page"] > 1

    # The next pass resumes the same window instead of starting it again, and the
    # record goes when the window is finished.
    offset["seconds"] = 3600
    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=500, sync_page_size=100
    )
    resumed = service.sync.run(mode="incremental")
    assert resumed.window == stats.window, "the stored window is the one that resumes"
    assert resumed.complete is True
    assert service.sync.continuation() is None
    # The cursor is the end of the window that finished, not the start of the pass that
    # finished it: the hour between the two was never searched, so it is not done.
    assert resumed.started_at != continuation["window"]["until"]
    assert service.store.get_state("search_cursor") == continuation["window"]["until"]


def test_a_full_walk_that_runs_out_of_budget_is_still_owed(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unfinished walk must not wait for the interval to come round."""
    ticks = iter([0.0, 0.0, 100.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr(service.sync, "_monotonic", lambda: next(ticks, 100.0))
    stats = service.sync.run(mode="full", deadline_seconds=1)
    assert stats.complete is False
    continuation = service.sync.continuation()
    assert continuation is not None and continuation["kind"] == "full"

    monkeypatch.setattr(service.sync, "_monotonic", lambda: 0.0)
    resumed = service.sync.run(mode="incremental")
    assert resumed.mode == "full", "the owed walk runs instead of a delta"
    assert resumed.complete is True
    assert service.sync.continuation() is None


# --- change detection sees the whole row ---------------------------------


def test_change_detection_covers_version_count_type_subtype_and_creation(
    tmp_path: Any,
) -> None:
    """Four fields were missing from the comparison, so real changes went unrecorded."""
    store = Store(str(tmp_path / "mirror.db"))
    try:
        store.upsert_node(_node(9300), source="sync")
        seq = store.last_seq()

        for change in (
            {"version_count": 2},
            {"type": 0},
            {"subtype": 7},
            {"created_at": "2025-12-01T00:00:00+00:00"},
        ):
            outcome = store.upsert_node(_node(9300, **change), source="sync")
            assert outcome == "updated", f"{change} was not detected as a change"

        records = store.changes_since(seq, limit=10)
        assert len(records) == 4
        assert {record.kind for record in records} == {"updated"}
    finally:
        store.close()


# --- pass records open before the pass changes anything -------------------


def test_a_pass_record_exists_before_the_pass_does_any_work(tmp_path: Any) -> None:
    store = Store(str(tmp_path / "mirror.db"))
    try:
        pass_id = store.start_pass(
            {"mode": "full", "strategy": "walk", "started_at": "2026-01-01T00:00:00+00:00"}
        )
        open_row = store.last_passes(limit=1)[0]
        assert open_row["finished_at"] is None
        assert open_row["complete"] is False
        assert open_row["mode"] == "full"

        store.finish_pass(
            pass_id,
            {
                "mode": "full",
                "finished_at": "2026-01-01T00:01:00+00:00",
                "complete": True,
                "scanned": 3,
            },
        )
        closed = store.last_passes(limit=1)[0]
        assert closed["complete"] is True
        assert closed["scanned"] == 3
    finally:
        store.close()


def test_an_abandoned_pass_is_closed_and_visible(tmp_path: Any) -> None:
    """A pass that died halfway left no record at all, so the mirror looked current."""
    store = Store(str(tmp_path / "mirror.db"))
    try:
        store.start_pass(
            {"mode": "incremental", "strategy": "search", "started_at": "2026-01-01T00:00:00+00:00"}
        )
        # The process "dies" here: nothing closes the row.
        store.start_pass(
            {"mode": "incremental", "strategy": "search", "started_at": "2026-01-02T00:00:00+00:00"}
        )
        abandoned = store.last_passes(limit=2)[1]
        assert abandoned["complete"] is False
        assert any("abandoned" in error for error in abandoned["errors"])
    finally:
        store.close()


def test_a_crashed_pass_shows_up_in_health_as_an_incomplete_pass(
    service: Any,
) -> None:
    """The next pass marks the abandoned one, and health stops calling the mirror ok."""
    service.sync.run(mode="full")
    service.store.start_pass(
        {"mode": "incremental", "strategy": "search", "started_at": "2026-01-01T00:00:00+00:00"}
    )
    service.sync.run(mode="incremental")
    passes = service.store.last_passes(limit=3)
    assert any(
        not row["complete"] and any("abandoned" in error for error in row["errors"])
        for row in passes
    )
