"""The security surface a caller sees: the verdict, its own rows, and no guesses.

Each test here pins one of the still-open findings from the re-review: health handing
out operator diagnostics, a mirrored ACL trusted for a content read inside the
freshness window, an ACL entry's name overriding a conflicting member id, an ACL
lookup failure becoming an empty search result, and the local search limit applied
before authorization.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from content_server_mcp.config import Identity
from content_server_mcp.errors import PermissionUnknown, UpstreamUnavailable
from content_server_mcp.models import PermissionEntry
from content_server_mcp.permissions import PermissionMirror
from content_server_mcp.store import Store

pytestmark = pytest.mark.sim

STALE = "2020-01-01T00:00:00+00:00"


# --- health: the caller gets a verdict, the operator gets the installation --


def test_the_health_tool_reports_no_operator_diagnostics(service: Any, repository: Any) -> None:
    """The probe node, mirror counts, cursors and transport metrics are not the caller's."""
    service.sync.run(mode="full")
    report = service.health_check()["health"]
    text = json.dumps(report)

    assert report["status"] in {"ok", "degraded", "down"}
    assert "probe_node" not in text
    assert "Enterprise" not in text, "the probe node's name is not the caller's business"
    assert "transport" not in report
    assert "sync" not in report
    assert "identity" not in report["connector"]
    assert "base_url" not in text
    for check in report["checks"]:
        assert "data" not in check, f"{check['name']} leaked its data block"
        assert "latency_ms" not in check

    # The freshness facts a caller needs to judge an empty answer survive.
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["mirror"]["status"] == "ok"
    assert "last pass completed" in checks["mirror"]["detail"]


def test_the_operator_report_still_carries_the_diagnostics(service: Any) -> None:
    """The CLI is the operator's own surface, and it keeps the detail."""
    service.sync.run(mode="full")
    report = service.health_check(operator=True)["health"]
    text = json.dumps(report)
    assert "Enterprise" in text, "the operator report names the probe node"
    assert "transport" in report
    assert "sync" in report
    assert report["connector"]["identity"] is not None
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["mirror"]["data"]["nodes"] > 0


def test_the_health_resource_matches_the_tool(service: Any) -> None:
    from content_server_mcp.server import build_server

    server = build_server(service)
    resource = next(
        item
        for item in server._resource_manager._resources.values()
        if str(item.uri) == "cs://health"
    )
    payload = json.loads(resource.fn())
    assert payload["health"]["status"] == service.health_check()["health"]["status"]
    assert "probe_node" not in json.dumps(payload)


# --- a content read is decided live, whatever the freshness window says -----


def test_see_contents_is_read_live_in_mirror_mode(
    mirrored_service: Callable[..., Any], repository: Any
) -> None:
    """A revoked grant must not be able to hand out bytes for the rest of the window."""
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    assert bob.list_renditions(3005)["renditions"]

    calls: list[int] = []
    original = bob.client.get_permissions

    def counted(node_id: int, **kwargs: Any) -> Any:
        calls.append(node_id)
        return original(node_id, **kwargs)

    bob.client.get_permissions = counted  # type: ignore[method-assign]
    bob.list_renditions(3005)
    bob.fetch_rendition(3005, rendition_type="pdf")
    assert calls == [3005, 3005], "each content read asks the server, not the cache"

    # Now the grant is revoked upstream while the mirrored copy still says otherwise.
    from content_server_mcp.simulator.server import AclEntry

    repository.nodes[3005].acl = (
        AclEntry("Administrators", "group", ("see", "see_contents", "edit_attributes")),
        AclEntry("Engineering", "group", ("see",)),
    )
    with pytest.raises(Exception) as denied:
        bob.fetch_rendition(3005, rendition_type="pdf")
    assert "see_contents" in str(denied.value)


def test_see_may_still_be_decided_from_a_fresh_mirrored_acl(
    mirrored_service: Callable[..., Any],
) -> None:
    """The bound is a metadata tolerance: knowing an item exists is the weaker right."""
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    calls: list[int] = []
    original = alice.client.get_permissions

    def counted(node_id: int, **kwargs: Any) -> Any:
        calls.append(node_id)
        return original(node_id, **kwargs)

    alice.client.get_permissions = counted  # type: ignore[method-assign]
    assert alice.get_node(3003)["node"]["id"] == 3003
    assert calls == [], "a fresh mirrored ACL answers a metadata read"


# --- an entry's id decides, not its name ----------------------------------


def _mirror(
    user: str, user_id: int, groups: tuple[str, ...] = (), group_ids: tuple[int, ...] = ()
) -> PermissionMirror:
    from content_server_mcp.config import Settings

    settings = Settings(
        base_url="http://example.invalid/otcs/cs.exe",
        permission_mode="mirror",
        identity=Identity(user=user, user_id=user_id, groups=groups, group_ids=group_ids),
    )
    return PermissionMirror(settings, settings.identity)


def test_a_foreign_member_id_is_not_overridden_by_a_matching_name() -> None:
    """One entry could grant a member it does not name."""
    mirror = _mirror("alice", user_id=11, groups=("Legal",), group_ids=(21,))
    entry = PermissionEntry(
        name="alice", kind="group", rights=("see", "see_contents"), right_id=999
    )
    assert mirror.rights_for([entry]) == frozenset()
    assert mirror.entries_for([entry]) == ()
    decision = mirror.decide([entry], require="see", acl_age_seconds=0.0)
    assert decision.allowed is False
    assert decision.known is True, "a fresh ACL answered this: it is a denial, not an unknown"


def test_the_matching_member_id_still_grants() -> None:
    mirror = _mirror("alice", user_id=11, groups=("Legal",), group_ids=(21,))
    entry = PermissionEntry(name="21", kind="group", rights=("see",), right_id=21)
    assert mirror.rights_for([entry]) == frozenset({"see"})
    assert mirror.entries_for([entry]) == (entry,)


def test_a_name_only_entry_still_matches() -> None:
    """An expanded or operator-supplied ACL carries names and no ids."""
    mirror = _mirror("alice", user_id=11, groups=("Legal",), group_ids=(21,))
    entry = PermissionEntry(name="Legal", kind="group", rights=("see",))
    assert mirror.rights_for([entry]) == frozenset({"see"})


def test_public_entries_are_grants_whatever_their_id() -> None:
    mirror = _mirror("alice", user_id=11)
    entry = PermissionEntry(name="everyone", kind="public", rights=("see",), right_id=1)
    assert mirror.rights_for([entry]) == frozenset({"see"})


# --- an ACL failure is an unknown answer, not an empty one ----------------


def test_a_failed_acl_refresh_does_not_become_a_short_search(
    mirrored_service: Callable[..., Any],
) -> None:
    """Dropping the row told the caller the repository held nothing on the topic."""
    alice = mirrored_service("alice", groups="Legal", CSM_ACL_REFRESH_COOLDOWN_SECONDS="60")
    alice.sync.run(mode="full")
    entries, _ = alice.store.get_acl(3003)
    alice.store.set_acl(3003, entries, synced_at=STALE)

    def broken(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("permission read failed")

    alice.client.get_permissions = broken  # type: ignore[method-assign]
    with pytest.raises(PermissionUnknown) as excinfo:
        alice.search(query="northwind")
    error = excinfo.value
    assert error.code == "permission_unknown"
    assert "cannot be presented as a complete list" in error.message


def test_a_real_denial_is_still_just_filtered_out(
    mirrored_service: Callable[..., Any], repository: Any
) -> None:
    """The distinction matters: a denial is dropped, an unknown ends the page."""
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    result = bob.search(query="", limit=50)
    names = {node["name"] for node in result["nodes"]}
    assert "Salary Bands 2026.xlsx" not in names
    assert result["filtered_out"] >= 1


def test_a_local_search_that_cannot_authorize_a_row_says_so(
    mirrored_service: Callable[..., Any],
) -> None:
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    entries, _ = alice.store.get_acl(3003)
    alice.store.set_acl(3003, entries, synced_at=STALE)
    with pytest.raises(PermissionUnknown):
        alice.local_search("northwind")


# --- local search filters before it cuts the page -------------------------


def test_local_search_does_not_let_denied_rows_hide_authorized_ones(
    mirrored_service: Callable[..., Any],
) -> None:
    """The limit was applied by the store, so denied rows could fill the whole page."""
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    result = bob.local_search("", limit=2)
    assert result["count"] == 2
    assert all(node["name"] for node in result["nodes"])
    assert result["scanned"] >= 2
    assert result["has_more"] is True

    # Everything mirrored, so the authorized row beyond the first page is reachable.
    wide = bob.local_search("", limit=100)
    assert wide["count"] > 2


def test_the_store_can_page_past_rows(tmp_path: Any) -> None:
    from content_server_mcp.models import Node

    store = Store(str(tmp_path / "mirror.db"))
    try:
        for index, name in enumerate(("a.pdf", "b.pdf", "c.pdf")):
            store.upsert_node(Node(id=9200 + index, name=name, type=144, subtype=0), source="sync")
        first = store.local_search("", limit=2)
        second = store.local_search("", limit=2, offset=2)
        assert [row.node.name for row in first] == ["a.pdf", "b.pdf"]
        assert [row.node.name for row in second] == ["c.pdf"]
    finally:
        store.close()
