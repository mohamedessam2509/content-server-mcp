"""What a permission read is allowed to disclose.

An ACL names every member and every right on a node. The tool that answers "why
can I see this" therefore has to answer with the caller's own grants, not with the
node's whole access list, and passthrough mode has to ask Content Server every
time instead of reporting a cached copy as current.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from content_server_mcp.config import Settings
from content_server_mcp.errors import ConfigError, UpstreamUnavailable
from content_server_mcp.service import ConnectorService
from content_server_mcp.simulator.seed import CONTRACTS
from content_server_mcp.simulator.server import AclEntry

pytestmark = pytest.mark.sim


def _see_only(repository: Any, node_id: int = CONTRACTS) -> None:
    """Give alice See and nothing else on a node with a wider access list."""
    repository.nodes[node_id].acl = (
        AclEntry("Administrators", "group", ("see", "see_contents", "edit_permissions")),
        AclEntry("Engineering", "group", ("see", "see_contents", "edit_attributes")),
        AclEntry("alice", "user", ("see",)),
    )


def test_a_see_only_caller_gets_its_own_entries_not_the_whole_acl(
    repository: Any, mirrored_service: Callable[..., Any]
) -> None:
    _see_only(repository)
    alice = mirrored_service("alice")
    alice.sync.run(mode="full")
    answer = alice.permissions(CONTRACTS)
    assert answer["acl_scope"] == "identity"
    ids = {entry["right_id"] for entry in answer["entries"]}
    # Alice's own grant is hers to see; the Administrators entry is not. 26.4
    # identifies an ACL member by id, so the id is what the answer carries.
    assert repository.member_id("alice") in ids
    assert repository.member_id("Administrators") not in ids
    assert answer["effective_rights"] == ["see"]


def test_see_contents_alone_does_not_widen_the_read(
    repository: Any, mirrored_service: Callable[..., Any]
) -> None:
    repository.nodes[CONTRACTS].acl = (
        AclEntry("Administrators", "group", ("see", "see_contents", "edit_permissions")),
        AclEntry("alice", "user", ("see", "see_contents")),
    )
    alice = mirrored_service("alice")
    alice.sync.run(mode="full")
    answer = alice.permissions(CONTRACTS)
    assert answer["acl_scope"] == "identity"
    assert {entry["right_id"] for entry in answer["entries"]} == {repository.member_id("alice")}


def test_the_operator_can_read_the_whole_acl_in_passthrough(
    sim: Any, repository: Any, make_settings: Callable[..., Settings]
) -> None:
    settings = make_settings(sim.base_url, CSM_EXPOSE_RAW_ACL="true")
    service = ConnectorService.from_settings(settings)
    try:
        answer = service.permissions(CONTRACTS)
        assert answer["acl_scope"] == "full"
        ids = {entry["right_id"] for entry in answer["entries"]}
        assert {repository.member_id("Administrators"), repository.member_id("alice")} <= ids
    finally:
        service.close()


def test_without_the_flag_passthrough_returns_identity_scope(
    service: ConnectorService,
) -> None:
    answer = service.permissions(CONTRACTS)
    assert answer["acl_scope"] == "identity"
    assert answer["source"] == "upstream"
    # No identity is configured in this deployment, so the connector cannot say
    # which entries apply to the caller, and says nothing rather than guessing.
    assert answer["entries"] == []


def test_raw_acl_is_refused_in_mirror_mode(sim: Any) -> None:
    with pytest.raises(ConfigError) as excinfo:
        Settings.from_env(
            {
                "CSM_BASE_URL": sim.base_url,
                "CSM_AUTH_MODE": "ticket",
                "CSM_USERNAME": "admin",
                "CSM_PASSWORD": "sim-password",
                "CSM_PERMISSION_MODE": "mirror",
                "CSM_IDENTITY_USER": "alice",
                "CSM_EXPOSE_RAW_ACL": "true",
            }
        )
    assert "mirror" in str(excinfo.value)


def test_passthrough_asks_upstream_on_every_permission_read(
    sim: Any, repository: Any, make_settings: Callable[..., Settings]
) -> None:
    """A cached ACL must never be reported as the current one."""
    service = ConnectorService.from_settings(make_settings(sim.base_url, CSM_EXPOSE_RAW_ACL="true"))
    first = service.permissions(CONTRACTS)
    first_ids = {entry["right_id"] for entry in first["entries"]}
    repository.nodes[CONTRACTS].acl = (
        AclEntry("Administrators", "group", ("see",)),
        AclEntry("carol", "user", ("see", "see_contents")),
    )
    second = service.permissions(CONTRACTS)
    second_ids = {entry["right_id"] for entry in second["entries"]}
    service.close()
    assert second["source"] == "upstream"
    assert repository.member_id("carol") in second_ids
    assert first_ids != second_ids


def test_a_failed_upstream_read_does_not_fall_back_to_the_cached_acl(
    service: ConnectorService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service.permissions(CONTRACTS)  # populate the mirror's copy

    def broken(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("permission read failed")

    monkeypatch.setattr(service.client, "get_permissions", broken)
    with pytest.raises(UpstreamUnavailable):
        service.permissions(CONTRACTS)
