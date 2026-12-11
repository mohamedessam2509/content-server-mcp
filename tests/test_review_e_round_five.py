"""Round five: the two new high findings and the two residuals from the fourth pass.

Each test pins one defect: a delta root registered complete before the total it
reported was checked, a resumed full walk losing the start watermark the cursor
belongs to, a version parser that dropped malformed records before the
completeness check could see them, and a local search with no way to continue past
a scan-budget stop.
"""

from __future__ import annotations

import dataclasses
import importlib
from datetime import datetime, timedelta
from typing import Any

import pytest

sync_module = importlib.import_module("content_server_mcp.sync")

pytestmark = pytest.mark.sim


def _shifting_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """A ``utc_now`` that can be pushed forward, so two passes cannot share a stamp."""
    offset: dict[str, float] = {"seconds": 0.0}
    real = sync_module.utc_now

    def shifted() -> str:
        moment = datetime.fromisoformat(real()) + timedelta(seconds=offset["seconds"])
        return moment.isoformat(timespec="seconds")

    monkeypatch.setattr(sync_module, "utc_now", shifted)
    return offset


# --- N10: a root is done only once the total it reported has been checked ------


def test_a_root_that_returned_fewer_rows_than_it_reported_is_not_done(
    sim: Any, repository: Any, make_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Registering completion first made a short answer look like a finished root."""
    from content_server_mcp.errors import UpstreamUnavailable
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(make_settings(sim.base_url, CSM_SYNC_ROOTS="2000"))
    try:
        service.sync.run(mode="full")
        repository.touch(2005)  # a container, so the deletion check has work to carry
        # A root that has failed before: clearing that record is the other half of
        # "this root is done", so it must wait for the same validation.
        service.sync._record_root_failure(2000, "an earlier pass failed on this root")

        real_search = service.client.search
        real_children = service.client.list_children

        def short_search(**kwargs: Any) -> Any:
            page = real_search(**kwargs)
            # The server says the window holds more rows than the page it just sent.
            return dataclasses.replace(page, total=len(page.nodes) + 3, has_more=False)

        def broken_children(node_id: int, **kwargs: Any) -> Any:
            raise UpstreamUnavailable("child listing failed")

        monkeypatch.setattr(service.client, "search", short_search)
        monkeypatch.setattr(service.client, "list_children", broken_children)

        stats = service.sync.run(mode="incremental")
        assert stats.complete is False
        assert any(
            "returned" in error and "of the" in error and "rows the server reported" in error
            for error in stats.errors
        ), stats.errors

        continuation = service.sync.continuation()
        assert continuation is not None and continuation["kind"] == "delta"
        assert continuation["roots_done"] == [], (
            "a root that returned fewer rows than it reported was registered complete"
        )
        assert "2000" in service.sync.root_failures(), (
            "the root's failure was cleared for a root whose count never validated"
        )

        # With the answer whole again the next pass re-searches that root rather than
        # skipping it, and only then does the window finish.
        monkeypatch.setattr(service.client, "search", real_search)
        monkeypatch.setattr(service.client, "list_children", real_children)
        resumed = service.sync.run(mode="incremental")
        assert resumed.complete is True
        assert service.sync.continuation() is None
        assert "2000" not in service.sync.root_failures()
    finally:
        service.close()


# --- N11: a resumed full walk keeps the start it first had ---------------------


def test_a_resumed_full_walk_keeps_the_original_start_as_the_cursor(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advancing to the last pass's start stepped over changes to earlier roots."""
    offset = _shifting_clock(monkeypatch)
    service.sync.run(mode="full")

    for node_id in (3001, 3002, 3003):
        repository.touch(node_id)

    # A budget that cannot finish the walk, so it stops part way and is owed.
    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_page_size=1, sync_max_pages_per_pass=2
    )
    interrupted = service.sync.run(mode="full")
    assert interrupted.complete is False
    continuation = service.sync.continuation()
    assert continuation is not None and continuation["kind"] == "full"
    walk_start = continuation["started_at"]
    assert walk_start == interrupted.started_at, "the walk's own start is what travels"

    # The next pass begins an hour later and finishes the walk. The cursor belongs to
    # the walk's first pass: the hour in between was never searched by anything, and
    # a change made to an already-walked root in it would otherwise be skipped.
    offset["seconds"] = 3600
    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_page_size=100, sync_max_pages_per_pass=500
    )
    resumed = service.sync.run(mode="incremental")
    assert resumed.mode == "full", "the owed walk runs instead of a delta"
    assert resumed.complete is True
    assert resumed.started_at != walk_start
    assert service.store.get_state("search_cursor") == walk_start, (
        "the cursor moved to the final pass's start instead of the walk's"
    )


# --- residual F08: a discarded version record makes the listing partial --------


def test_a_version_listing_that_dropped_a_record_is_not_complete() -> None:
    """The block reader dropped the malformed entry, so the check never saw it."""
    from content_server_mcp.client import (
        ContentServerClient,
        block_items,
        block_items_report,
    )
    from content_server_mcp.config import Settings
    from content_server_mcp.transport import Transport

    class FakeResponse:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def json(self) -> dict[str, Any]:
            return self._payload

    settings = Settings(base_url="http://example.invalid/otcs/cs.exe")
    transport = Transport(settings)
    client = ContentServerClient(settings, transport)

    versions = [{"version_number": 2}, "a record this parser cannot read", None]
    payload: dict[str, Any] = {
        "results": [{"data": {"versions": versions}}],
        "collection": [{"paging": [{"page_total": 1}]}],
    }

    # What the parser used to see: the readable record, and no sign that two entries
    # were dropped on the way in.
    assert block_items(payload, "versions") == [{"version_number": 2}]

    # The parser now reports both halves: the records it read and the ones it dropped.
    records, discarded = block_items_report(payload, "versions")
    assert [record["version_number"] for record in records] == [2]
    assert discarded == 2

    transport.get = lambda *args, **kwargs: FakeResponse(payload)  # type: ignore[method-assign]
    history = client.list_versions(3001)
    assert [version.version_number for version in history.versions] == [2]
    assert history.complete is False, "a listing that lost records claimed to be the history"
    assert history.latest is None
    assert "could not be read" in (history.reason or ""), history.reason


# --- F05 residual: a search cut short says where to continue -------------------


def test_a_search_cut_short_by_the_scan_budget_offers_the_offset_that_continues_it(
    mirrored_service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``has_more`` without a continuation left the remaining rows unreachable."""
    import content_server_mcp.service as service_module

    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")

    monkeypatch.setattr(service_module, "LOCAL_SEARCH_SCAN_LIMIT", 2)
    first = bob.local_search("", limit=3)
    assert first["count"] < 3, "the budget cut the scan short of the limit"
    assert first["has_more"] is True
    assert first["next_offset"] == first["scanned"], (
        "the offset has to be the first row the scan did not reach"
    )

    # Reading on from that offset reaches the rows the budget stop left behind, and
    # none of them is a row the first page already showed.
    monkeypatch.setattr(service_module, "LOCAL_SEARCH_SCAN_LIMIT", 2000)
    rest = bob.local_search("", limit=100, offset=first["next_offset"])
    assert rest["count"] > 0
    shown = {node["id"] for node in first["nodes"]}
    assert not shown & {node["id"] for node in rest["nodes"]}


def test_paging_a_local_search_by_its_offset_covers_every_row_once(
    mirrored_service: Any,
) -> None:
    """An offset that steps over a whole chunk would skip rows the gate let through."""
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")

    wide = bob.local_search("", limit=100)
    everything = [node["id"] for node in wide["nodes"]]
    assert len(everything) > 4, "the fixture needs more rows than one page"
    assert "next_offset" not in wide, "a complete answer carries no continuation"

    paged: list[int] = []
    offset = 0
    for _ in range(50):
        page = bob.local_search("", limit=2, offset=offset)
        paged.extend(node["id"] for node in page["nodes"])
        if not page["has_more"]:
            break
        offset = page["next_offset"]
    assert paged == everything, "paging by next_offset did not reproduce the full answer"
