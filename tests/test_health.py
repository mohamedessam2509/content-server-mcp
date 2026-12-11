"""Health reporting: the difference between "empty" and "broken"."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from content_server_mcp.health import HealthService
from content_server_mcp.simulator import SimulatorServer
from content_server_mcp.store import utc_now

pytestmark = pytest.mark.sim


def test_unsynced_connector_is_degraded(service: Any) -> None:
    report = service.health_check()["health"]
    assert report["status"] == "degraded"
    assert report["exit_code"] == 1
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["upstream"]["status"] == "ok"
    assert checks["sync_lag"]["status"] == "degraded"
    assert "no completed sync" in checks["sync_lag"]["detail"]


def test_healthy_connector_after_a_sync(service: Any) -> None:
    service.sync.run(mode="full")
    report = service.health_check()["health"]
    assert report["status"] == "ok"
    assert report["exit_code"] == 0
    assert report["connector"]["read_only"] is True


def test_upstream_down_makes_the_connector_down(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    server = sim_factory()
    settings = make_settings(server.base_url)
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(settings)
    try:
        service.sync.run(mode="full")
        server.stop()
        report = service.health_check()["health"]
        assert report["status"] == "down"
        assert report["exit_code"] == 2
        checks = {check["name"]: check for check in report["checks"]}
        assert checks["upstream"]["status"] == "down"
    finally:
        service.close()


def test_bad_credentials_are_reported_as_an_auth_failure(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    settings = make_settings(sim.base_url, CSM_PASSWORD="wrong")
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(settings)
    try:
        report = service.health_check()["health"]
        checks = {check["name"]: check for check in report["checks"]}
        assert checks["auth"]["status"] == "down"
        assert report["status"] == "down"
    finally:
        service.close()


def test_stale_mirror_degrades_then_fails(service: Any) -> None:
    service.sync.run(mode="full")
    old = (datetime.now(timezone.utc) - timedelta(seconds=7200)).isoformat(timespec="seconds")
    service.store.set_state("last_ok_at", old)
    checks = {check["name"]: check for check in service.health_check()["health"]["checks"]}
    assert checks["sync_lag"]["status"] == "degraded"

    very_old = (datetime.now(timezone.utc) - timedelta(seconds=99999)).isoformat(timespec="seconds")
    service.store.set_state("last_ok_at", very_old)
    report = service.health_check()["health"]
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["sync_lag"]["status"] == "down"
    assert report["status"] == "down"


def test_empty_mirror_is_called_out(service: Any) -> None:
    checks = {check["name"]: check for check in service.health_check()["health"]["checks"]}
    assert checks["mirror"]["status"] == "degraded"
    assert "no live nodes" in checks["mirror"]["detail"]


def test_incomplete_last_pass_degrades_the_mirror(service: Any) -> None:
    service.sync.run(mode="full")
    service.store.record_pass(
        {
            "mode": "incremental",
            "strategy": "search",
            "started_at": utc_now(),
            "finished_at": utc_now(),
            "scanned": 1,
            "added": 0,
            "updated": 0,
            "deleted": 0,
            "pages": 1,
            "complete": False,
            "errors": ["deadline reached"],
            "cursor": None,
        }
    )
    checks = {check["name"]: check for check in service.health_check()["health"]["checks"]}
    assert checks["mirror"]["status"] == "degraded"
    assert "did not complete" in checks["mirror"]["detail"]


def test_deep_check_adds_a_round_trip(service: Any) -> None:
    service.sync.run(mode="full")
    checks = {check["name"]: check for check in service.health_check(deep=True)["health"]["checks"]}
    assert checks["deep_read"]["status"] == "ok"


def test_report_carries_no_secrets(service: Any, settings: Any) -> None:
    report = service.health_check()["health"]
    text = repr(report)
    assert settings.password not in text
    assert "password" not in text.lower() or "<set>" in text


def test_health_service_is_constructible_standalone(service: Any) -> None:
    health = HealthService(service.settings, service.client, service.store, service.sync)
    assert health.check()["status"] in {"ok", "degraded", "down"}


def test_ok_is_false_when_the_connector_is_degraded(service: Any) -> None:
    """``ok`` used to mean "not down", so a degraded connector answered ok: true."""
    before = service.health_check()
    assert before["health"]["status"] == "degraded"  # nothing synced yet
    assert before["ok"] is False
    service.sync.run(mode="full")
    after = service.health_check()
    assert after["health"]["status"] == "ok"
    assert after["ok"] is True


def test_readiness_is_its_own_verdict(service: Any) -> None:
    """Readiness answers "can this be trusted now", not "is the process up"."""
    service.health.readiness.__self__._readiness = None
    verdict = service.readiness()
    assert verdict["ready"] is False
    assert verdict["status"] == "degraded"
    assert "sync_lag" in verdict["reason"] or "mirror" in verdict["reason"]

    service.sync.run(mode="full")
    service.health._readiness = None
    ready = service.readiness()
    assert ready["ready"] is True
    assert ready["status"] == "ok"
    assert ready["reason"] == "every check passed"


def test_readiness_is_cached_briefly(service: Any, monkeypatch: Any) -> None:
    """An orchestrator polls every few seconds; each check is an upstream call."""
    service.health._readiness = None
    service.readiness()
    calls: list[int] = []
    original = service.health.check

    def counted(*, deep: bool = False) -> Any:
        calls.append(1)
        return original(deep=deep)

    monkeypatch.setattr(service.health, "check", counted)
    service.readiness()
    assert calls == []


def test_liveness_and_readiness_are_different_routes(service: Any) -> None:
    from content_server_mcp.server import build_server

    server = build_server(service)
    paths = {route.path for route in server.streamable_http_app().routes}
    assert "/health" in paths
    assert "/ready" in paths
