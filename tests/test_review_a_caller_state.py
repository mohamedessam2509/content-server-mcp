"""Per-caller state: nothing a caller sees may be computed for another caller.

Every test here pins one of the re-review's new findings: a readiness verdict cached
for the whole process, a permission report that evaluated the configured identity
instead of the authenticated caller, refresh bookkeeping keyed by caller-chosen node
ids without a bound, a readiness route that could throw instead of answering, and a
timestamp comparison that could raise on a mixed pair.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from typing import Any

import pytest
from starlette.requests import Request

from content_server_mcp.caller import caller_ticket, current_caller_ticket
from content_server_mcp.errors import PermissionDenied, UpstreamUnavailable
from content_server_mcp.models import Node
from content_server_mcp.server import build_server
from content_server_mcp.service import REFRESH_LOCK_CAP, ConnectorService
from content_server_mcp.store import Store

pytestmark = pytest.mark.sim


def _per_caller(sim: Any, make_settings: Callable[..., Any], **overrides: str) -> ConnectorService:
    return ConnectorService.from_settings(
        make_settings(sim.base_url, CSM_PER_CALLER_IDENTITY="true", **overrides)
    )


# --- readiness is a verdict about one caller's access ----------------------


def test_readiness_is_not_shared_between_callers(
    sim: Any, repository: Any, make_settings: Callable[..., Any]
) -> None:
    """A verdict computed with alice's ticket was handed to bob.

    Readiness is computed with the credential of the request that asked, so one
    process-wide cache entry let the first caller's answer stand for everybody's.
    """
    repository.tickets["tkt-alice"] = "alice"
    repository.tickets["tkt-bob"] = "bob"
    service = _per_caller(sim, make_settings)
    try:
        asked: list[str | None] = []

        def by_caller(*, deep: bool = False) -> dict[str, Any]:
            ticket = current_caller_ticket()
            asked.append(ticket)
            # Alice's probe passes, bob's does not: exactly the case where a shared
            # cache reports one caller's access as another's.
            status = "ok" if ticket == "tkt-alice" else "down"
            return {"status": status, "checked_at": "2026-12-11T00:00:00+00:00", "checks": []}

        service.health.check = by_caller  # type: ignore[method-assign]
        with caller_ticket("tkt-alice"):
            alice = service.readiness()
        with caller_ticket("tkt-bob"):
            bob = service.readiness()

        assert alice["ready"] is True
        assert bob["ready"] is False, "bob was handed alice's cached verdict"
        assert asked == ["tkt-alice", "tkt-bob"], "each caller's own credential is used"
    finally:
        service.close()


def test_readiness_is_still_cached_for_one_caller(
    sim: Any, repository: Any, make_settings: Callable[..., Any]
) -> None:
    """Per-caller caching keeps the saving: a poll loop is not one upstream call each."""
    repository.tickets["tkt-alice"] = "alice"
    service = _per_caller(sim, make_settings)
    try:
        calls: list[int] = []
        original = service.health.check

        def counted(*, deep: bool = False) -> dict[str, Any]:
            calls.append(1)
            return original(deep=deep)

        service.health.check = counted  # type: ignore[method-assign]
        with caller_ticket("tkt-alice"):
            service.readiness()
            service.readiness()
        assert len(calls) == 1
    finally:
        service.close()


# --- the permission report describes the caller ----------------------------


def test_permission_report_names_the_authenticated_caller(
    sim: Any, repository: Any, make_settings: Callable[..., Any]
) -> None:
    """The report evaluated the configured identity, so a caller saw no entries.

    In per-caller mode the configured identity is nobody: the caller is whoever the
    ticket belongs to, and the entries shown must be that identity's.
    """
    repository.tickets["tkt-alice"] = "alice"
    service = _per_caller(sim, make_settings)
    try:
        with caller_ticket("tkt-alice"):
            payload = service.permissions(3003)
        assert payload["identity"]["user"] == "alice"
        assert payload["identity_source"] == "caller"
        assert payload["acl_scope"] == "identity"
        right_ids = {entry.get("right_id") for entry in payload["entries"]}
        assert repository.member_id("alice") in right_ids
        assert repository.member_id("Engineering") not in right_ids
        # Passthrough: Content Server decides, so no local verdict is claimed.
        assert payload["effective_rights"] is None
    finally:
        service.close()


def test_permission_report_omits_the_acl_when_the_caller_is_unresolved(
    sim: Any, repository: Any, make_settings: Callable[..., Any]
) -> None:
    """No established identity means no entry can be attributed to it."""
    repository.tickets["tkt-alice"] = "alice"
    service = _per_caller(sim, make_settings)
    try:

        def broken() -> dict[str, Any]:
            raise UpstreamUnavailable("identity read failed")

        service.client.whoami = broken  # type: ignore[method-assign]
        with caller_ticket("tkt-alice"):
            payload = service.permissions(3003)
        assert payload["identity"] is None
        assert payload["identity_source"] == "unresolved"
        assert payload["acl_scope"] == "omitted"
        assert payload["entries"] == []
        assert "could not be established" in payload["acl_note"]
    finally:
        service.close()


# --- refresh bookkeeping is bounded ---------------------------------------


def test_the_per_node_refresh_locks_are_bounded(
    sim: Any, make_settings: Callable[..., Any], repository: Any
) -> None:
    """One lock per node a caller names is memory the caller controls."""
    service = ConnectorService.from_settings(
        make_settings(sim.base_url, CSM_ACL_REFRESH_BUDGET_PER_MINUTE="5000")
    )
    try:
        acl = service.client.get_permissions(3003)
        service.client.get_permissions = lambda node_id, **kw: acl  # type: ignore[method-assign]
        for node_id in range(900_000, 900_000 + REFRESH_LOCK_CAP * 3):
            with contextlib.suppress(PermissionDenied):  # pragma: no cover - budget raised
                service._acl_for(node_id)
        assert len(service._refresh_locks) <= REFRESH_LOCK_CAP
    finally:
        service.close()


def test_expired_refresh_failures_are_dropped(mirrored_service: Callable[..., Any]) -> None:
    """A failure record outlived its cooldown, one per node a caller named."""
    alice = mirrored_service("alice", groups="Legal", CSM_ACL_REFRESH_COOLDOWN_SECONDS="0")

    def broken(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("permission read failed")

    alice.client.get_permissions = broken  # type: ignore[method-assign]
    for node_id in range(800_000, 800_050):
        with pytest.raises(PermissionDenied):
            alice._acl_for(node_id)
    assert len(alice._refresh_failures) <= 2, "expired cooldown records are forgotten"


# --- the readiness route always answers -----------------------------------


def _ready_response(service: ConnectorService) -> Any:
    app = build_server(service).streamable_http_app()
    route = next(route for route in app.routes if getattr(route, "path", None) == "/ready")
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/ready",
        "raw_path": b"/ready",
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("testclient", 1234),
        "root_path": "",
    }
    return asyncio.run(route.endpoint(Request(scope)))


def test_the_readiness_route_answers_a_probe_that_carried_no_ticket(
    sim: Any, make_settings: Callable[..., Any]
) -> None:
    """An exception in a custom route is a 500 with a traceback, not a verdict."""
    service = _per_caller(sim, make_settings)
    try:
        response = _ready_response(service)
        assert response.status_code == 503
        body = json.loads(response.body)
        assert body["ready"] is False
        assert body["status"] == "down"
        assert body["error"]["code"] == "caller_identity_required"
        assert body["reason"]
    finally:
        service.close()


# --- timestamps are ordered, never compared across awareness ---------------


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


def test_a_naive_timestamp_is_ordered_against_an_aware_one(tmp_path: Any) -> None:
    """A mixed pair raised TypeError, which ended the sync pass mid-write."""
    store = Store(str(tmp_path / "mirror.db"))
    try:
        store.upsert_node(_node(9100, modified_at="2026-01-02T00:00:00+00:00"), source="sync")
        outcome = store.upsert_node(
            _node(9100, name="Older name", modified_at="2026-01-01T00:00:00"),
            source="sync",
            revive=False,
            index_hit=True,
        )
        assert outcome == "unchanged"
        row = store.get_node(9100)
        assert row is not None and row.node.name == "Contract.pdf"
    finally:
        store.close()


def test_a_naive_timestamp_still_wins_when_it_is_newer(tmp_path: Any) -> None:
    store = Store(str(tmp_path / "mirror.db"))
    try:
        store.upsert_node(_node(9101, modified_at="2026-01-01T00:00:00+00:00"), source="sync")
        outcome = store.upsert_node(
            _node(9101, name="Newer name", modified_at="2026-02-01T00:00:00"),
            source="sync",
            revive=False,
            index_hit=True,
        )
        assert outcome == "updated"
    finally:
        store.close()
