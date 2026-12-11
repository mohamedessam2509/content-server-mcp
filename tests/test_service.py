"""Service layer against the simulator: the behaviours the README promises."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from content_server_mcp.errors import (
    CapabilityUnsupported,
    PermissionDenied,
    RenditionMissing,
)
from content_server_mcp.simulator import SimulatorServer
from content_server_mcp.simulator.server import AclEntry, Repository

pytestmark = pytest.mark.sim


# ---- passthrough ----------------------------------------------------------


def test_search_returns_visible_nodes(service: Any) -> None:
    result = service.search(query="policy")
    assert result["ok"] is True
    names = {node["name"] for node in result["nodes"]}
    assert "Records Retention Policy 2026.pdf" in names


def test_get_node_metadata(service: Any) -> None:
    node = service.get_node(3001)["node"]
    assert node["name"].startswith("Records Retention")
    assert node["container"] is False
    # size and mime type come from the latest version, because 26.4 does not put
    # them on the node properties.
    assert node["size"] == 190_120
    assert node["mime_type"] == "application/pdf"
    assert node["parent_id"] == 2001


def test_list_children(service: Any) -> None:
    children = service.list_children(2001)["children"]
    # The hidden draft is listed too: the client asks for show_hidden, because a
    # child that is missing from a listing is what the mirror reads as deleted.
    assert [child["name"] for child in children] == [
        "Draft Policy (hidden).pdf",
        "Information Security Policy.pdf",
        "Records Retention Policy 2026.pdf",
    ]


def test_versions_and_latest_rendition(service: Any) -> None:
    versions = service.list_versions(3001)
    assert [version["version_number"] for version in versions["versions"]] == [1, 2]
    assert versions["latest"] == 2
    renditions = service.list_renditions(3001)
    assert renditions["version"] == 2
    assert {rendition["rendition_type"] for rendition in renditions["renditions"]} == {
        "pdf",
        "thumb",
    }


def test_fetch_rendition_writes_a_file(service: Any, tmp_path: Any) -> None:
    result = service.fetch_rendition(3001, rendition_type="pdf")
    rendition = result["rendition"]
    assert rendition["mime_type"] == "application/pdf"
    assert rendition["bytes"] > 0
    assert len(rendition["sha256"]) == 64
    assert Path(rendition["path"]).read_bytes().startswith(b"%PDF")


def test_permissions_in_passthrough_do_not_fake_an_evaluation(service: Any) -> None:
    result = service.permissions(3003)
    assert result["permission_mode"] == "passthrough"
    assert result["effective_rights"] is None
    assert "Content Server" in result["note"]
    # A raw ACL is operator material now: without CSM_EXPOSE_RAW_ACL the answer
    # carries only the entries that apply to the acting identity, and this
    # deployment configures none, so the connector says nothing rather than
    # handing out the node's whole access list.
    assert result["acl_scope"] == "identity"
    assert result["entries"] == []


def test_permissions_in_mirror_mode_are_evaluated(mirrored_service: Callable[..., Any]) -> None:
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    result = alice.permissions(3003)
    assert result["effective_rights"] == [
        "edit_attributes",
        "edit_permissions",
        "see",
        "see_contents",
    ]


def test_local_search_uses_the_mirror(service: Any) -> None:
    service.sync.run(mode="full")
    result = service.local_search("retention")
    assert result["source"] == "mirror"
    assert result["count"] >= 1
    assert result["mirror_lag_seconds"] is not None


def test_changes_feed(service: Any) -> None:
    service.sync.run(mode="full")
    changes = service.changes(since_seq=0, limit=5)
    assert changes["count"] == 5
    assert changes["last_seq"] >= 5
    assert all(change["kind"] in {"added", "updated", "deleted"} for change in changes["changes"])


def test_audit_trail(service: Any) -> None:
    events = service.audit(3001)
    assert events["count"] >= 1
    # 26.4 reports an integer event type and a user id; the type stays an integer
    # rather than being mapped to a name the connector cannot verify.
    assert {1, 2} & {event["event_type"] for event in events["events"]}
    assert all(event["node_id"] == 3001 for event in events["events"])
    assert all(event["occurred_at"] for event in events["events"])
    assert all(event["user"] for event in events["events"])


def test_audit_disabled_is_a_named_capability_gap(
    sim_factory: Callable[..., SimulatorServer], make_settings: Callable[..., Any]
) -> None:
    from content_server_mcp.simulator import Faults

    server = sim_factory(faults=Faults(audit_disabled=True))
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(make_settings(server.base_url))
    try:
        with pytest.raises(CapabilityUnsupported) as excinfo:
            service.audit(3001)
        assert excinfo.value.code == "capability_unsupported"
        assert "audit" in excinfo.value.message
    finally:
        service.close()


def test_whoami_reports_config_and_upstream(service: Any) -> None:
    result = service.whoami()
    assert result["auth_mode"] == "ticket"
    assert result["upstream_identity"]["user"] == "admin"
    assert result["permission_mode"] == "passthrough"


def test_read_only_surface() -> None:
    """No write verbs exist on the service or the client, by design."""
    from content_server_mcp.client import ContentServerClient
    from content_server_mcp.service import ConnectorService

    forbidden = ("create", "update", "delete", "upload", "move", "rename", "add_version")
    for klass in (ConnectorService, ContentServerClient):
        names = {name for name in dir(klass) if not name.startswith("_")}
        assert not {name for name in names if any(verb in name for verb in forbidden)}


# ---- mirror mode ----------------------------------------------------------


def test_mirror_filters_search_results(mirrored_service: Callable[..., Any]) -> None:
    carol = mirrored_service("carol", groups="")
    carol.sync.run(mode="full")
    result = carol.search(query="", limit=50)
    names = {node["name"] for node in result["nodes"]}
    assert names == {"Company Directory.pdf"}
    assert result["filtered_out"] >= 5


def test_mirror_hides_a_restricted_node(mirrored_service: Callable[..., Any]) -> None:
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    with pytest.raises(PermissionDenied) as excinfo:
        bob.get_node(3007)
    assert excinfo.value.code == "permission_denied"
    assert "Salary" not in str(excinfo.value)


def test_mirror_allows_what_the_identity_may_see(mirrored_service: Callable[..., Any]) -> None:
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    assert alice.get_node(3003)["node"]["id"] == 3003
    # Legal cannot see Engineering
    with pytest.raises(PermissionDenied):
        alice.get_node(3005)


def test_mirror_local_search_respects_acl(mirrored_service: Callable[..., Any]) -> None:
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    names = {node["name"] for node in bob.local_search("", limit=50)["nodes"]}
    assert "Salary Bands 2026.xlsx" not in names
    assert "Site Plan Rev C.pdf" in names


def test_mirror_rendition_requires_see_contents(mirrored_service: Callable[..., Any]) -> None:
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    assert bob.list_renditions(3005)["renditions"]
    with pytest.raises(PermissionDenied):
        bob.list_renditions(3007)


def test_mirror_groups_are_not_borrowed_from_the_service_account(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    """Authenticating as admin must not silently grant admin's groups to the mirror."""
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(
        make_settings(sim.base_url, CSM_PERMISSION_MODE="mirror", CSM_IDENTITY_USER="carol")
    )
    try:
        assert service.mirror.identity.groups == ()
    finally:
        service.close()


def test_sync_now_is_bounded(service: Any) -> None:
    result = service.sync_now(mode="incremental", max_seconds=30)
    assert result["ok"] is True
    assert result["pass"]["mode"] in {"incremental", "full"}


# ---- renditions: no assumed type, no invented 404 -------------------------


def test_fetch_rendition_uses_the_type_the_rendition_list_reports(service: Any) -> None:
    """Without a type, the download takes one the server listed - never a guess."""
    listed = [item["rendition_type"] for item in service.list_renditions(3001)["renditions"]]
    result = service.fetch_rendition(3001)
    assert result["rendition"]["rendition_type"] == listed[0]
    assert "rendition list" in result["rendition_type_source"]


def test_a_document_without_a_pdf_is_downloadable_by_its_own_type(
    service: Any, repository: Repository
) -> None:
    """A pdf rendition is an example in the docs, not a default on the server."""
    version = repository.nodes[3005].versions[-1]
    version.renditions = {"thumb": ("image/png", b"\x89PNG\r\n\x1a\n thumbnail")}

    assert [item["rendition_type"] for item in service.list_renditions(3005)["renditions"]] == [
        "thumb"
    ]
    result = service.fetch_rendition(3005, rendition_type="thumb")
    assert result["rendition"]["mime_type"] == "image/png"
    assert result["rendition"]["path"].endswith(".png")

    with pytest.raises(RenditionMissing):
        service.fetch_rendition(3005, rendition_type="pdf")


def test_a_missing_rendition_is_not_reported_as_not_found(service: Any) -> None:
    """26.4 answers a missing rendition with a generic 500 and no 404."""
    with pytest.raises(RenditionMissing) as excinfo:
        service.fetch_rendition(3001, rendition_type="docx")
    error = excinfo.value
    assert error.code == "rendition_missing"
    assert error.retryable is False
    assert error.details["status"] == 500
    assert error.details["rendition_type"] == "docx"
    assert "cs_list_renditions" in (error.hint or "")


def test_a_version_with_no_renditions_says_so(service: Any, repository: Repository) -> None:
    repository.nodes[3005].versions[-1].renditions = {}
    with pytest.raises(RenditionMissing) as excinfo:
        service.fetch_rendition(3005)
    assert "no renditions" in excinfo.value.message


def test_mirror_rendition_download_requires_see_contents_not_see(
    mirrored_service: Callable[..., Any], repository: Repository
) -> None:
    """See reveals that an item exists; only see_contents may return its bytes."""
    repository.nodes[3005].acl = (
        AclEntry("Administrators", "group", ("see", "see_contents", "edit_attributes")),
        AclEntry("Engineering", "group", ("see",)),
    )
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")

    # Metadata is still visible: that is exactly what "see" grants.
    assert bob.get_node(3005)["node"]["id"] == 3005

    with pytest.raises(PermissionDenied) as listing:
        bob.list_renditions(3005)
    assert "see_contents" in listing.value.message

    with pytest.raises(PermissionDenied) as download:
        bob.fetch_rendition(3005, rendition_type="pdf")
    assert "see_contents" in download.value.message


# ---- audit event type labels ---------------------------------------------


def test_audit_event_labels_are_optional_and_never_replace_the_integer(service: Any) -> None:
    plain = service.audit(3001)
    assert "event_type_labels" not in plain
    assert all("event_type_label" not in event for event in plain["events"])
    assert all(isinstance(event["event_type"], int) for event in plain["events"])

    labelled = service.audit(3001, include_labels=True)
    assert labelled["event_type_labels"].startswith("advisory")
    by_code = {event["event_type"]: event for event in labelled["events"]}
    # 1 is "create" in the administration guide's table; the integer stays.
    assert by_code[1]["event_type_label"] == "create"
    assert all(isinstance(code, int) for code in by_code)


def test_an_unlisted_audit_code_gets_no_label_and_keeps_its_integer() -> None:
    from content_server_mcp.audit_labels import AUDIT_EVENT_LABELS, label_for
    from content_server_mcp.models import AuditEvent

    assert AUDIT_EVENT_LABELS[11] == "version_added"
    assert label_for(3) is None
    assert label_for(9999) is None
    assert label_for(None) is None

    event = AuditEvent(node_id=1, event_type=3, occurred_at="2026-01-01")
    assert "event_type_label" not in event.to_dict(include_label=True)
    assert event.to_dict(include_label=True)["event_type"] == 3
