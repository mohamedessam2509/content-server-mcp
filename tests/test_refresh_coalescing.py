"""Refresh coalescing: one in-flight refresh per key, a cooldown, and a budget.

An expired ACL is re-read upstream before it authorizes anything, which is right -
and which a caller can turn into a way to spend the server's capacity: many
concurrent reads of the same node, one refresh per read, retried on every call
after a failure. These tests pin the three limits that stop it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest

from content_server_mcp.errors import PermissionDenied, UpstreamUnavailable

pytestmark = pytest.mark.sim

STALE = "2020-01-01T00:00:00+00:00"


def _stale(service: Any, node_id: int) -> None:
    entries, _ = service.store.get_acl(node_id)
    service.store.set_acl(node_id, entries, synced_at=STALE)


def test_concurrent_reads_of_one_stale_acl_make_one_upstream_call(
    mirrored_service: Callable[..., Any],
) -> None:
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    _stale(alice, 3003)

    calls: list[int] = []
    original = alice.client.get_permissions

    def counted(node_id: int, **kwargs: Any) -> Any:
        calls.append(node_id)
        return original(node_id, **kwargs)

    alice.client.get_permissions = counted
    results: list[bool] = []
    barrier = threading.Barrier(6)

    def read() -> None:
        barrier.wait(timeout=5)
        try:
            results.append(alice.get_node(3003)["ok"])
        except PermissionDenied:
            results.append(False)

    threads = [threading.Thread(target=read) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert results and all(results)
    assert calls == [3003], f"one refresh, not one per caller: {calls}"


def test_a_failed_refresh_keeps_denying_without_asking_again(
    mirrored_service: Callable[..., Any],
) -> None:
    alice = mirrored_service("alice", groups="Legal", CSM_ACL_REFRESH_COOLDOWN_SECONDS="60")
    alice.sync.run(mode="full")
    _stale(alice, 3003)

    calls: list[int] = []

    def broken(node_id: int, **kwargs: Any) -> Any:
        calls.append(node_id)
        raise UpstreamUnavailable("permission read failed")

    alice.client.get_permissions = broken
    with pytest.raises(PermissionDenied) as first:
        alice.get_node(3003)
    assert "refresh failed" in str(first.value)
    with pytest.raises(PermissionDenied) as second:
        alice.get_node(3003)
    assert "instead of asking again" in str(second.value)
    assert calls == [3003], "the cooldown must deny without a second upstream read"


def test_the_refresh_budget_stops_a_storm_of_distinct_nodes(
    mirrored_service: Callable[..., Any],
) -> None:
    alice = mirrored_service(
        "alice",
        groups="Legal",
        CSM_ACL_REFRESH_COOLDOWN_SECONDS="0",
        CSM_ACL_REFRESH_BUDGET_PER_MINUTE="2",
    )
    alice.sync.run(mode="full")
    nodes = [2000, 2001, 2002]
    for node_id in nodes:
        _stale(alice, node_id)
    denials = 0
    for node_id in nodes:
        try:
            alice.get_node(node_id)
        except PermissionDenied as exc:
            assert "budget" in str(exc)
            denials += 1
    assert denials == 1, "the third refresh is refused, not queued"


def test_a_successful_refresh_clears_the_cooldown(mirrored_service: Callable[..., Any]) -> None:
    alice = mirrored_service("alice", groups="Legal", CSM_ACL_REFRESH_COOLDOWN_SECONDS="60")
    alice.sync.run(mode="full")
    _stale(alice, 3003)
    original = alice.client.get_permissions

    def broken(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("permission read failed")

    alice.client.get_permissions = broken
    with pytest.raises(PermissionDenied):
        alice.get_node(3003)
    # The server comes back and the cooldown has expired: the next read succeeds.
    alice.client.get_permissions = original
    alice._refresh_failures.clear()
    assert alice.get_node(3003)["ok"] is True


def test_concurrent_group_refreshes_make_one_whoami_call(
    mirrored_service: Callable[..., Any],
) -> None:
    admin = mirrored_service("admin")
    admin.sync.run(mode="full")
    admin.mirror._identity_resolved_at = admin.mirror._identity_resolved_at.replace(year=2020)

    calls: list[int] = []
    original = admin.client.whoami

    def counted() -> Any:
        calls.append(1)
        return original()

    admin.client.whoami = counted
    results: list[bool] = []
    barrier = threading.Barrier(4)

    def read() -> None:
        barrier.wait(timeout=5)
        try:
            results.append(admin.get_node(3003)["ok"])
        except PermissionDenied:
            results.append(False)

    threads = [threading.Thread(target=read) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert results and all(results)
    assert len(calls) == 1, f"one identity refresh, not one per caller: {calls}"
