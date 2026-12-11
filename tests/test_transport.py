"""Transport behaviour: retries, backoff, byte caps, auth refresh, metrics."""

from __future__ import annotations

import random
from collections.abc import Callable
from typing import Any

import pytest

from content_server_mcp.auth import build_auth
from content_server_mcp.config import Settings
from content_server_mcp.errors import (
    CapabilityUnsupported,
    NotFound,
    RateLimited,
    UpstreamAuthFailed,
    UpstreamUnavailable,
)
from content_server_mcp.simulator import PASSWORD, Faults, SimulatorServer
from content_server_mcp.transport import Transport

pytestmark = pytest.mark.sim


def make_transport(
    settings: Settings,
    *,
    sleeps: list[float] | None = None,
    rng: random.Random | None = None,
) -> Transport:
    recorder: list[float] = sleeps if sleeps is not None else []
    transport = Transport(settings, sleeper=recorder.append, rng=rng or random.Random(0))
    transport.auth = build_auth(transport, settings)
    return transport


def test_get_node_through_transport(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    transport = make_transport(make_settings(sim.base_url))
    response = transport.get("/api/v2/nodes/3001")
    assert response.status == 200
    assert response.json()["results"]["data"]["properties"]["id"] == 3001
    assert transport.metrics.requests >= 2  # auth + read


def test_retry_on_transient_503_then_succeeds(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    server = sim_factory(faults=Faults(fail_requests={2: 503}))
    sleeps: list[float] = []
    transport = make_transport(make_settings(server.base_url), sleeps=sleeps)
    response = transport.get("/api/v2/nodes/3001")
    assert response.status == 200
    assert transport.metrics.retries == 1
    assert sleeps, "the transport should have backed off once"


def test_backoff_is_exponential_with_jitter(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    server = sim_factory(faults=Faults(fail_requests={2: 503}))
    sleeps: list[float] = []
    settings = make_settings(server.base_url, CSM_BACKOFF_BASE_SECONDS="1.0")
    transport = Transport(settings, sleeper=sleeps.append, rng=random.Random(0))
    transport.auth = build_auth(transport, settings)
    transport.get("/api/v2/nodes/3001")
    assert 1.0 <= sleeps[0] <= 2.0


def test_retries_are_bounded(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    server = sim_factory(faults=Faults(unavailable_every=1))
    transport = make_transport(make_settings(server.base_url, CSM_MAX_RETRIES="2"))
    with pytest.raises(UpstreamUnavailable):
        transport.get("/api/v2/nodes/3001")
    assert transport.metrics.retries == 2


def test_rate_limit_is_reported_not_retried_forever(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    server = sim_factory(faults=Faults(rate_limit_every=1))
    transport = make_transport(make_settings(server.base_url, CSM_MAX_RETRIES="1"))
    with pytest.raises(RateLimited):
        transport.get("/api/v2/nodes/3001")


def test_404_is_not_retried(sim: SimulatorServer, make_settings: Callable[..., Any]) -> None:
    transport = make_transport(make_settings(sim.base_url))
    with pytest.raises(NotFound):
        transport.get("/api/v2/nodes/999999")
    assert transport.metrics.retries == 0


def test_bad_credentials_do_not_loop(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    transport = make_transport(make_settings(sim.base_url, CSM_PASSWORD="wrong"))
    with pytest.raises(UpstreamAuthFailed):
        transport.get("/api/v2/nodes/3001")


def test_expired_ticket_is_refreshed_once(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    transport = make_transport(make_settings(sim.base_url))
    transport.get("/api/v2/nodes/3001")
    sim.repository.tickets.clear()  # simulate a server-side session expiry
    response = transport.get("/api/v2/nodes/3001")
    assert response.status == 200
    assert transport.metrics.auth_refreshes == 1


def test_byte_cap_is_enforced(sim: SimulatorServer, make_settings: Callable[..., Any]) -> None:
    transport = make_transport(make_settings(sim.base_url, CSM_RENDITION_MAX_BYTES="1024"))
    with pytest.raises(CapabilityUnsupported):
        transport.get_stream(
            "/api/v2/nodes/3006/versions/1/renditions/content",
            params=[("rendition_type", "pdf")],
            max_bytes=8,
        )


def test_metrics_snapshot_shape(sim: SimulatorServer, make_settings: Callable[..., Any]) -> None:
    transport = make_transport(make_settings(sim.base_url))
    transport.get("/api/v2/nodes/3001")
    snapshot = transport.metrics.snapshot()
    assert snapshot["requests"] >= 1
    assert "latency_ms" in snapshot
    assert snapshot["status_counts"]["200"] >= 1


def test_unreachable_host_is_upstream_unavailable(make_settings: Callable[..., Any]) -> None:
    settings = make_settings("http://127.0.0.1:9/otcs/cs.exe", CSM_MAX_RETRIES="0")
    transport = make_transport(settings)
    with pytest.raises(UpstreamUnavailable):
        transport.get("/api/v2/nodes/3001")


def test_password_never_appears_in_describe(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    settings = make_settings(sim.base_url, CSM_PASSWORD=PASSWORD)
    transport = make_transport(settings)
    assert transport.auth is not None
    described = repr(transport.auth.describe())
    assert PASSWORD not in described
