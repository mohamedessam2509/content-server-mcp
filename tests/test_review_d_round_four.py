"""Round four: the four findings from the third verification pass.

Each test pins one defect: a resumed delta moving the cursor past the interval it
never read, a continuation claiming roots and deletion checks it did not finish, a
``permission_unknown`` that named the objects it could not authorize, and a deep
health check that called an incomplete version history healthy.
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


# --- N06: the cursor is the window that finished, not the run that finished it --


def test_a_resumed_delta_moves_the_cursor_to_the_window_it_finished(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advancing to the new pass's start skipped everything between the two windows."""
    offset = _shifting_clock(monkeypatch)
    service.sync.run(mode="full")
    for node_id in (3001, 3002, 3003, 3004):
        repository.touch(node_id)

    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=1, sync_page_size=1
    )
    first = service.sync.run(mode="incremental")
    assert first.complete is False
    continuation = service.sync.continuation()
    assert continuation is not None and continuation["kind"] == "delta"
    window_until = continuation["window"]["until"]

    # The next pass starts an hour later, and resumes the older window. The cursor
    # belongs to the window that finished, so the hour in between stays unread rather
    # than being declared done.
    offset["seconds"] = 3600
    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=500, sync_page_size=100
    )
    resumed = service.sync.run(mode="incremental")
    assert resumed.complete is True
    assert resumed.started_at != window_until
    assert service.store.get_state("search_cursor") == window_until


# --- N07: a continuation claims only work that finished -------------------------


def test_a_continuation_only_claims_roots_and_checks_that_finished(
    sim: Any,
    repository: Any,
    make_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marking every configured root done let the next pass skip one that failed."""
    from content_server_mcp.errors import UpstreamUnavailable
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(
        make_settings(sim.base_url, CSM_SYNC_ROOTS="2003,2001")
    )
    try:
        service.sync.run(mode="full")
        repository.touch(2005)  # Drawings: a container under the 2003 root

        real_search = service.client.search
        real_children = service.client.list_children

        def failing_search(**kwargs: Any) -> Any:
            if kwargs.get("parent_id") == 2001:
                raise UpstreamUnavailable("search failed")
            return real_search(**kwargs)

        def failing_children(node_id: int, **kwargs: Any) -> Any:
            if node_id == 2005:
                raise UpstreamUnavailable("child listing failed")
            return real_children(node_id, **kwargs)

        monkeypatch.setattr(service.client, "search", failing_search)
        monkeypatch.setattr(service.client, "list_children", failing_children)
        stats = service.sync.run(mode="incremental")
        assert stats.complete is False

        continuation = service.sync.continuation()
        assert continuation is not None and continuation["kind"] == "delta"
        # The root whose search failed is not done, and the deletion check that failed
        # is still owed - both are what the next pass has to pick up.
        assert continuation["roots_done"] == [2003]
        assert 2001 not in continuation["roots_done"]
        assert continuation["containers_pending"] == [2005]

        # With the faults gone the next pass retries exactly those two and finishes
        # the window, so the work was carried over rather than lost or repeated.
        monkeypatch.setattr(service.client, "search", real_search)
        monkeypatch.setattr(service.client, "list_children", real_children)
        resumed = service.sync.run(mode="incremental")
        assert resumed.complete is True
        assert service.store.get_state("search_cursor") == continuation["window"]["until"]
        assert service.sync.continuation() is None
    finally:
        service.close()


# --- N08: permission_unknown reports the condition, not the objects ------------


def test_permission_unknown_names_nothing_it_could_not_authorize(
    mirrored_service: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The ids of unestablished rows are exactly what the fail-closed answer protects."""
    import logging

    from content_server_mcp.errors import PermissionUnknown, UpstreamUnavailable

    alice = mirrored_service("alice", groups="Legal", CSM_ACL_REFRESH_COOLDOWN_SECONDS="60")
    alice.sync.run(mode="full")
    entries, _ = alice.store.get_acl(3003)
    alice.store.set_acl(3003, entries, synced_at="2020-01-01T00:00:00+00:00")

    def broken(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("permission read failed")

    alice.client.get_permissions = broken  # type: ignore[method-assign]

    with caplog.at_level(logging.WARNING), pytest.raises(PermissionUnknown) as excinfo:
        alice.search(query="northwind")
    error = excinfo.value
    assert "cannot be presented as a complete list" in error.message
    assert not any(character.isdigit() for character in error.message), error.message
    assert "node_id" not in error.details
    # The operator still gets the ids and the count, in the log rather than the answer.
    assert "3003" in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING), pytest.raises(PermissionUnknown) as local:
        alice.local_search("northwind")
    assert "cannot be presented as a complete answer" in local.value.message
    assert not any(character.isdigit() for character in local.value.message)
    assert "3003" in caplog.text


# --- N09: an incomplete version history is not a healthy deep read -------------


def test_deep_health_is_degraded_when_the_version_history_is_incomplete(
    service: Any,
) -> None:
    """The probe reported ok, and the caller report dropped the qualification."""
    from content_server_mcp.models import NodeVersion, VersionHistory

    service.sync.run(mode="full")
    reason = "page 2 of 3 came back empty, so the listing contradicts its own paging"
    service.client.list_versions = lambda node_id: VersionHistory(  # type: ignore[method-assign]
        versions=(NodeVersion(node_id=node_id, version_number=1),),
        complete=False,
        reason=reason,
    )

    caller = service.health_check(deep=True)
    assert caller["ok"] is False
    failing = [check["name"] for check in caller["health"]["checks"] if check["status"] != "ok"]
    assert failing == ["deep_read"]
    detail = next(
        check["detail"] for check in caller["health"]["checks"] if check["name"] == "deep_read"
    )
    assert "incomplete" in detail
    assert "newest version is not established" in detail
    assert reason not in detail, "the caller gets the qualification, not the internal reason"

    operator = service.health_check(deep=True, operator=True)["health"]
    deep = next(check for check in operator["checks"] if check["name"] == "deep_read")
    assert deep["status"] == "degraded"
    assert deep["data"]["complete"] is False
    assert reason in deep["detail"], "the operator keeps the reason"


# --- the test gaps the third pass named ----------------------------------------
# 1. The page-budget test now asserts the final cursor against the window's end (in
#    tests/test_review_c_sync_correctness.py). The two below are the other two.


def test_a_full_walk_makes_progress_under_the_same_budget(
    sim: Any, repository: Any, make_settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retrying without the deadline proved nothing; the same budget must progress."""
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(
        make_settings(sim.base_url, CSM_SYNC_ROOTS="2001,2002", CSM_SYNC_PAGE_SIZE="1")
    )
    try:
        clock = {"t": 0.0}
        monkeypatch.setattr(service.sync, "_monotonic", lambda: clock["t"])
        real_children = service.client.list_children

        def metered(node_id: int, **kwargs: Any) -> Any:
            # Each upstream page costs a second, so the deadline binds on work done
            # rather than on where in the loop the pass happens to be.
            clock["t"] += 1.0
            return real_children(node_id, **kwargs)

        monkeypatch.setattr(service.client, "list_children", metered)

        first = service.sync.run(mode="full", deadline_seconds=3.5)
        assert first.complete is False
        continuation = service.sync.continuation()
        assert continuation is not None and continuation["kind"] == "full"
        assert continuation["roots_done"] == [2001]
        assert 2002 not in continuation["roots_done"]

        # Same budget. Without resumption this pass spends it on 2001 again and never
        # reaches 2002; with it, the walk continues at the root it never reached.
        clock["t"] = 0.0
        resumed = service.sync.run(mode="incremental", deadline_seconds=3.5)
        assert resumed.mode == "full", "the owed walk runs instead of a delta"
        assert resumed.complete is True
        assert service.sync.continuation() is None
        assert service.store.get_state("last_full_at")
    finally:
        service.close()


def test_an_unverified_candidate_survives_a_continuation_across_passes(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed verification after a resumed window must not drop the work it could not do."""
    from content_server_mcp.errors import UpstreamUnavailable

    service.sync.run(mode="full")
    cursor = service.store.get_state("search_cursor")
    repository.delete_node(3004)
    # Contracts and one of its documents move, so the window has more than one row and
    # a page budget of one page really does cut it short.
    repository.touch(2002)
    repository.touch(3003)
    repository.touch(3001)

    # Pass one: the window does not fit its page budget, so a continuation is stored.
    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=1, sync_page_size=1
    )
    first = service.sync.run(mode="incremental")
    assert first.complete is False
    window_until = (service.sync.continuation() or {})["window"]["until"]

    # Pass two: the window finishes, but the deletion candidate cannot be verified.
    real_get_node = service.client.get_node

    def broken(node_id: int, **kwargs: Any) -> Any:
        if node_id == 3004:
            raise UpstreamUnavailable("node read failed")
        return real_get_node(node_id, **kwargs)

    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=500, sync_page_size=100
    )
    monkeypatch.setattr(service.client, "get_node", broken)
    second = service.sync.run(mode="incremental")
    assert second.complete is False
    assert service.store.get_state("search_cursor") == cursor, "the window stays unread"

    continuation = service.sync.continuation()
    assert continuation is not None and continuation["kind"] == "delta"
    assert continuation["roots_done"] == [2000], "the search part is done and stays done"
    assert continuation["containers_pending"] == [2002], "the check that failed is still owed"

    # Pass three: the candidate reads back as gone, the owed check finishes, and the
    # cursor moves to the window's end - no re-search of pages already read.
    monkeypatch.setattr(service.client, "get_node", real_get_node)
    third = service.sync.run(mode="incremental")
    assert third.complete is True
    assert service.store.get_node(3004) is None, "the confirmed deletion is tombstoned"
    assert service.store.get_state("search_cursor") == window_until
    assert service.sync.continuation() is None


# --- P06: readiness does not repeat the operator's failure detail --------------


def test_readiness_does_not_repeat_the_operators_failure_detail(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe anyone can call was handing out the base URL and upstream error text."""
    service.health.invalidate_readiness()
    report = {
        "status": "degraded",
        "exit_code": 1,
        "connector_version": "0.1.0",
        "checked_at": "2026-12-11T00:00:00+00:00",
        "checks": [
            {
                "name": "upstream",
                "status": "down",
                "detail": "GET http://cs.internal.example:8080/otcs/cs.exe failed: connection refused",
                "data": {},
            },
            {
                "name": "sync_lag",
                "status": "degraded",
                "detail": "mirror is 9000s stale",
                "data": {"lag_seconds": 9000},
            },
        ],
    }
    monkeypatch.setattr(service.health, "check", lambda **kwargs: report)

    verdict = service.readiness()
    assert verdict["ready"] is False
    assert "cs.internal.example" not in verdict["reason"]
    assert "connection refused" not in verdict["reason"]
    # The caller still learns which checks failed and how far behind the mirror is.
    assert "upstream" in verdict["reason"]
    assert "9000" in verdict["reason"]


# --- P10: a member called "public" is a member ---------------------------------


def test_a_member_named_public_is_not_the_public_grant() -> None:
    """An ID-less entry called "everyone" granted universal access to the node."""
    from content_server_mcp.config import Identity, Settings
    from content_server_mcp.models import PermissionEntry
    from content_server_mcp.permissions import PermissionMirror

    settings = Settings(
        base_url="http://example.invalid/otcs/cs.exe",
        permission_mode="mirror",
        identity=Identity(user="carol", user_id=31, groups=(), group_ids=()),
    )
    mirror = PermissionMirror(settings, settings.identity)

    for name in ("public", "everyone", "Public Access"):
        entry = PermissionEntry(name=name, kind="custom", rights=("see",))
        assert mirror.rights_for([entry]) == frozenset(), name
        assert mirror.entries_for([entry]) == (), name
        decision = mirror.decide([entry], require="see", acl_age_seconds=0.0)
        assert decision.allowed is False, name
        assert decision.known is True, "a fresh ACL answered this: it is a denial"

    # The kind is what says "public", so a real public entry still grants.
    public = PermissionEntry(name="public", kind="public", rights=("see",))
    assert mirror.rights_for([public]) == frozenset({"see"})

    # A group that really is called "everyone" still matches a member of that group.
    in_group = PermissionEntry(name="everyone", kind="group", rights=("see",))
    member_settings = Settings(
        base_url="http://example.invalid/otcs/cs.exe",
        permission_mode="mirror",
        identity=Identity(user="dave", user_id=41, groups=("everyone",), group_ids=()),
    )
    member_mirror = PermissionMirror(member_settings, member_settings.identity)
    assert member_mirror.rights_for([in_group]) == frozenset({"see"})


# --- F05: an exhausted scan budget is not the end of the result set ------------


def test_a_search_that_stops_at_its_scan_budget_does_not_say_it_is_done(
    mirrored_service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate ran before the page cut, but the scan budget still claimed the end."""
    import content_server_mcp.service as service_module

    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    monkeypatch.setattr(service_module, "LOCAL_SEARCH_SCAN_LIMIT", 2)

    page = bob.local_search("", limit=3)
    assert page["count"] < 3, "the budget cut the scan short of the limit"
    assert page["scanned"] >= 2
    assert page["has_more"] is True, "rows remain beyond the scan, so there is more"

    # And there really are more rows than the page showed.
    wide = bob.local_search("", limit=100)
    assert wide["count"] > page["count"]


# --- F08: a version listing that contradicts itself is not complete ------------


def test_a_version_listing_that_contradicts_itself_is_incomplete() -> None:
    """An empty page under a longer page count, and an unreadable record, both said complete."""
    from content_server_mcp.client import ContentServerClient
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

    paging = [{"paging": [{"page_total": 3}]}]
    replies: list[dict[str, Any]] = [
        {"results": [{"data": {"versions": {"version_number": 1}}}], "collection": paging},
        {"results": [], "collection": paging},
    ]
    transport.get = lambda *args, **kwargs: FakeResponse(replies.pop(0))  # type: ignore[method-assign]
    history = client.list_versions(3001)
    assert history.complete is False
    assert history.latest is None
    assert history.reason and "empty" in history.reason

    replies = [
        {
            "results": [
                {"data": {"versions": {"version_number": 1}}},
                {"data": {"versions": {"file_name": "no version number"}}},
            ]
        }
    ]
    transport.get = lambda *args, **kwargs: FakeResponse(replies.pop(0))  # type: ignore[method-assign]
    history = client.list_versions(3001)
    assert [version.version_number for version in history.versions] == [1]
    assert history.complete is False
    assert history.reason and "version number" in history.reason
