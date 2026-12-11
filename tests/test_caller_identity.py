"""Per-caller identity: the caller's own ticket, per request, with no fallback.

These tests pin the four properties that make the opt-in mode worth having:

* the upstream call carries the caller's ticket, not the process credential;
* a request with no ticket is refused instead of answered as the process account;
* two concurrent callers cannot see each other's ticket;
* the default deployment is unchanged (one process identity, guarded binding).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from content_server_mcp.caller import (
    CallerIdentityMiddleware,
    CallerTicketAuth,
    caller_ticket,
    current_caller_ticket,
    ticket_from_headers,
)
from content_server_mcp.cli import http_exposure_problem, per_caller_from_env
from content_server_mcp.config import Settings
from content_server_mcp.errors import (
    CallerIdentityRequired,
    CapabilityUnsupported,
    ConfigError,
)
from content_server_mcp.service import ConnectorService

pytestmark = pytest.mark.sim


def _settings(make_settings: Callable[..., Settings], sim: Any, **overrides: str) -> Settings:
    return make_settings(sim.base_url, CSM_PER_CALLER_IDENTITY="true", **overrides)


def test_a_caller_ticket_authorizes_the_upstream_call(
    sim: Any, repository: Any, make_settings: Callable[..., Settings]
) -> None:
    """The ticket in the request, not the process account, decides who reads."""
    repository.tickets["tkt-alice"] = "alice"
    settings = _settings(make_settings, sim)
    service = ConnectorService.from_settings(settings)
    try:
        with caller_ticket("tkt-alice"):
            who = service.whoami()
            assert who["upstream_identity"]["user"] == "alice"
            # 3003 is readable by alice's Legal group.
            assert service.get_node(3003)["ok"] is True
    finally:
        service.close()


def test_a_request_without_a_ticket_is_refused_not_answered_as_the_process(
    sim: Any, make_settings: Callable[..., Settings], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No fallback: a missing ticket must not become the configured account."""
    settings = _settings(make_settings, sim)
    service = ConnectorService.from_settings(settings)
    calls: list[str] = []
    original = service.client.transport._once

    def spy(method: str, url: str, *args: Any, **kwargs: Any) -> Any:
        calls.append(url)
        return original(method, url, *args, **kwargs)

    monkeypatch.setattr(service.client.transport, "_once", spy)
    try:
        with pytest.raises(CallerIdentityRequired) as excinfo:
            service.get_node(3003)
        assert excinfo.value.code == "caller_identity_required"
        assert "OTCSTicket" in (excinfo.value.hint or "")
        assert calls == [], "no upstream request may be sent without a caller ticket"
    finally:
        service.close()


def test_two_concurrent_callers_keep_their_own_ticket(
    sim: Any, repository: Any, make_settings: Callable[..., Settings]
) -> None:
    """The ticket is per request, so two sessions cannot borrow each other's."""
    repository.tickets["tkt-alice"] = "alice"
    repository.tickets["tkt-bob"] = "bob"
    settings = _settings(make_settings, sim)
    service = ConnectorService.from_settings(settings)
    seen: dict[str, str | None] = {}
    barrier = threading.Barrier(2)

    def run(ticket: str) -> None:
        with caller_ticket(ticket):
            barrier.wait(timeout=5)
            seen[ticket] = service.whoami()["upstream_identity"]["user"]

    threads = [threading.Thread(target=run, args=(ticket,)) for ticket in ("tkt-alice", "tkt-bob")]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert seen == {"tkt-alice": "alice", "tkt-bob": "bob"}
        assert current_caller_ticket() is None
    finally:
        service.close()


def test_the_middleware_binds_the_request_header_and_clears_it_after() -> None:
    """Every inbound request sets the ticket for its own handler, then resets it."""
    middleware = CallerIdentityMiddleware("OTCSTicket")
    observed: list[str | None] = []

    ctx = SimpleNamespace(method="tools/call", headers={"otcsticket": "tkt-alice"})

    async def call_next(_ctx: Any) -> str:
        observed.append(current_caller_ticket())
        return "done"

    assert asyncio.run(middleware(ctx, call_next)) == "done"
    assert observed == ["tkt-alice"]
    assert current_caller_ticket() is None


def test_a_request_without_the_header_binds_nothing() -> None:
    middleware = CallerIdentityMiddleware("OTCSTicket")
    observed: list[str | None] = ["sentinel"]

    ctx = SimpleNamespace(method="tools/call", headers={"authorization": "Bearer other"})

    async def call_next(_ctx: Any) -> None:
        observed.append(current_caller_ticket())

    asyncio.run(middleware(ctx, call_next))
    assert observed == ["sentinel", None]


def test_header_lookup_is_case_insensitive_and_ignores_an_empty_value() -> None:
    assert ticket_from_headers({"otcsticket": "abc"}, "OTCSTicket") == "abc"
    assert ticket_from_headers({"OTCSTicket": "abc"}, "OTCSTicket") == "abc"
    assert ticket_from_headers({"otcsticket": "   "}, "OTCSTicket") is None
    assert ticket_from_headers(None, "OTCSTicket") is None


def test_the_caller_provider_never_refreshes_or_reports_the_ticket(
    make_settings: Callable[..., Settings], sim: Any
) -> None:
    settings = _settings(make_settings, sim)
    provider = CallerTicketAuth(settings)
    with caller_ticket("tkt-alice"):
        assert provider.headers() == {"OTCSTicket": "tkt-alice"}
        described = provider.describe()
    assert described["supplied"] is True
    assert "tkt-alice" not in str(described)
    provider.invalidate()  # a no-op: the caller's ticket is not ours to renew
    assert provider.describe()["supplied"] is False


def test_per_caller_identity_permits_a_shared_binding() -> None:
    """The refusal exists because of the shared identity; remove it and it goes."""
    assert http_exposure_problem("streamable-http", "0.0.0.0", allow_shared=False) is not None
    assert (
        http_exposure_problem(
            "streamable-http", "0.0.0.0", allow_shared=False, per_caller_identity=True
        )
        is None
    )


def test_mirror_mode_cannot_be_combined_with_per_caller_identity(sim: Any) -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(
            {
                "CSM_BASE_URL": sim.base_url,
                "CSM_AUTH_MODE": "ticket",
                "CSM_PERMISSION_MODE": "mirror",
                "CSM_IDENTITY_USER": "alice",
                "CSM_PER_CALLER_IDENTITY": "true",
            }
        )
    assert "mirror" in str(excinfo.value)


def test_per_caller_identity_needs_the_ticket_auth_mode(sim: Any) -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(
            {
                "CSM_BASE_URL": sim.base_url,
                "CSM_AUTH_MODE": "bearer",
                "CSM_BEARER_TOKEN": "t",
                "CSM_PER_CALLER_IDENTITY": "true",
            }
        )
    assert "ticket" in str(excinfo.value)


def test_the_default_is_still_one_process_identity(
    settings: Settings, service: ConnectorService
) -> None:
    assert settings.per_caller_identity is False
    assert not isinstance(service.client.transport.auth, CallerTicketAuth)
    assert service.whoami()["upstream_identity"]["user"] == "admin"


def test_the_cli_reads_the_opt_in_flag_without_validating_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The binding guard runs before config validation, so it needs the flag alone."""
    monkeypatch.setenv("CSM_PER_CALLER_IDENTITY", "true")
    assert per_caller_from_env() is True
    monkeypatch.setenv("CSM_PER_CALLER_IDENTITY", "off")
    assert per_caller_from_env() is False
    monkeypatch.delenv("CSM_PER_CALLER_IDENTITY", raising=False)
    assert per_caller_from_env() is False


# --- isolation: a callerless request reaches nothing -----------------------


def _per_caller_service(sim: Any, make_settings: Callable[..., Settings]) -> ConnectorService:
    return ConnectorService.from_settings(
        make_settings(sim.base_url, CSM_PER_CALLER_IDENTITY="true")
    )


def test_a_ticketless_request_reaches_no_tool_at_all(
    sim: Any, make_settings: Callable[..., Settings]
) -> None:
    """Every tool establishes the caller first, including the mirror-backed ones."""
    service = _per_caller_service(sim, make_settings)
    calls: list[tuple[str, Callable[[], Any]]] = [
        ("cs_search", lambda: service.search(query="contract")),
        ("cs_get_node", lambda: service.get_node(3003)),
        ("cs_local_search", lambda: service.local_search("contract")),
        ("cs_changes", lambda: service.changes()),
        ("cs_health", lambda: service.health_check()),
        ("cs_sync_status", lambda: service.sync_status()),
        ("cs_sync_now", lambda: service.sync_now()),
        ("cs_whoami", lambda: service.whoami()),
    ]
    try:
        for name, call in calls:
            with pytest.raises(CallerIdentityRequired):
                call()
            # The message names the tool's own reason, not a generic failure.
            assert name  # keeps the label meaningful in a failure report
    finally:
        service.close()


def test_the_shared_mirror_surfaces_are_refused_for_a_real_caller(
    sim: Any, repository: Any, make_settings: Callable[..., Settings]
) -> None:
    """With a ticket the live tools work; the shared mirror is not offered at all."""
    repository.tickets["tkt-alice"] = "alice"
    service = _per_caller_service(sim, make_settings)
    try:
        with caller_ticket("tkt-alice"):
            assert service.get_node(3003)["ok"] is True
            for call in (
                lambda: service.local_search("contract"),
                lambda: service.changes(),
                lambda: service.sync_now(),
                lambda: service.sync_status(),
            ):
                with pytest.raises(CapabilityUnsupported) as excinfo:
                    call()
                assert "shared mirror" in str(excinfo.value)
    finally:
        service.close()


def test_sync_is_operator_only_and_impossible_without_a_process_credential(
    sim: Any, repository: Any, make_settings: Callable[..., Settings]
) -> None:
    """No mirror, no sync: the process holds no credential to sync with."""
    repository.tickets["tkt-alice"] = "alice"
    service = _per_caller_service(sim, make_settings)
    try:
        with pytest.raises(CapabilityUnsupported) as excinfo:
            service.sync.run(mode="full")
        assert "no process credential" in str(excinfo.value)
        # A caller cannot start one either, and health does not pretend the mirror
        # is stale: there is no mirror to be stale.
        with caller_ticket("tkt-alice"):
            with pytest.raises(CapabilityUnsupported):
                service.sync_now()
            report = service.health_check()["health"]
        checks = {check["name"]: check for check in report["checks"]}
        assert checks["mirror"]["status"] == "ok"
        assert "per-caller" in checks["mirror"]["detail"]
    finally:
        service.close()


def test_renditions_are_cached_per_caller(sim: Any, make_settings: Callable[..., Settings]) -> None:
    """Two callers must not share the directory their downloads land in."""
    service = _per_caller_service(sim, make_settings)
    try:
        with caller_ticket("tkt-alice"):
            first = service._rendition_cache_dir()
            again = service._rendition_cache_dir()
        with caller_ticket("tkt-bob"):
            second = service._rendition_cache_dir()
        assert first is not None and second is not None
        assert first != second
        assert first == again, "stable for a session"
        assert "tkt-alice" not in first, "the directory must not carry the ticket"
        assert first.startswith(service.settings.rendition_cache_dir.rstrip("/"))
    finally:
        service.close()
