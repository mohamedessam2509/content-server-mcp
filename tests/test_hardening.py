"""Regression tests for the hostile review of e9d3bb7.

Each test here names the finding it closes. They are grouped the way the review
grouped them: authorization, sync and deletion, failure semantics, and the
process-identity limit that is documented rather than fixed.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from content_server_mcp.cli import http_exposure_problem, main
from content_server_mcp.client import ContentServerClient
from content_server_mcp.config import Settings
from content_server_mcp.errors import (
    CapabilityUnsupported,
    NotFound,
    PermissionDenied,
    ProtocolError,
    RedirectRefused,
    UpstreamUnavailable,
)
from content_server_mcp.models import SearchPage
from content_server_mcp.permissions import PermissionMirror
from content_server_mcp.simulator import PASSWORD
from content_server_mcp.simulator.seed import CONTRACTS, HR, POLICIES, ROOT
from content_server_mcp.simulator.server import AclEntry, SimNode
from content_server_mcp.transport import Response, Transport, check_redirect, origin_of

pytestmark = pytest.mark.sim


# --- authorization ---------------------------------------------------------


def test_cs_permissions_is_gated_in_mirror_mode(mirrored_service: Callable[..., Any]) -> None:
    """A permission read is a disclosure: it names every member and right.

    ``cs_permissions`` used to answer from the mirror without consulting the gate,
    so an identity that may not see a node could still read its whole access list.
    """
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    visible = alice.permissions(3003)
    assert visible["ok"] is True
    assert visible["entries"]
    with pytest.raises(PermissionDenied):
        alice.permissions(3007)  # under HR, which alice cannot see


def test_change_feed_hides_nodes_the_identity_may_not_see(
    mirrored_service: Callable[..., Any],
) -> None:
    """The feed used to return every node id, kind and timestamp in the mirror."""
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    feed = alice.changes(since_seq=0, limit=1000)
    # No count of what was hidden: a number of hidden rows is itself a fact about
    # documents the caller may not see.
    assert "filtered_out" not in feed
    shown = {change["node_id"] for change in feed["changes"]}
    assert 3007 not in shown
    assert HR not in shown
    assert 3003 in shown


def test_change_feed_reports_the_last_sequence_it_scanned(service: Any) -> None:
    """``last_seq`` was the global high-water mark, so a poll could jump the gap."""
    service.sync.run(mode="full")
    global_last = service.store.last_seq()
    assert global_last > 5
    page = service.changes(since_seq=0, limit=5)
    assert page["count"] == 5
    scanned = [change["seq"] for change in page["changes"]]
    assert page["last_seq"] == scanned[-1]
    assert page["has_more"] is True
    # The raw global sequence is not reported: it is a window into activity the
    # caller was filtered out of.
    assert "global_last_seq" not in page
    # Polling with last_seq continues where this page stopped: no gap.
    following = service.changes(since_seq=page["last_seq"], limit=1000)
    assert following["changes"]
    assert following["changes"][0]["seq"] == scanned[-1] + 1


def test_a_stale_acl_that_cannot_be_refreshed_denies(
    mirrored_service: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cached grant may not outlive a failed refresh."""
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    assert alice.get_node(3003)["ok"] is True

    alice.store.set_acl(3003, alice.store.get_acl(3003)[0], synced_at="2020-01-01T00:00:00+00:00")

    def deny(node_id: int, **kwargs: Any) -> Any:
        raise UpstreamUnavailable("refresh failed")

    monkeypatch.setattr(alice.client, "get_permissions", deny)
    with pytest.raises(PermissionDenied) as excinfo:
        alice.get_node(3003)
    assert "refresh failed" in str(excinfo.value)


def test_a_stale_acl_is_refreshed_before_it_authorizes(
    mirrored_service: Callable[..., Any],
) -> None:
    """An old copy is replaced by a live read, not trusted until an hour passes."""
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    alice.store.set_acl(3003, alice.store.get_acl(3003)[0], synced_at="2020-01-01T00:00:00+00:00")
    assert alice.get_node(3003)["ok"] is True
    _, synced_at = alice.store.get_acl(3003)
    assert synced_at is not None and synced_at != "2020-01-01T00:00:00+00:00"


def test_an_acl_with_no_timestamp_is_not_treated_as_fresh(settings: Settings) -> None:
    mirror = PermissionMirror(
        settings.with_overrides(permission_mode="mirror", identity=_alice(settings)),
        _alice(settings),
    )
    assert mirror.decide([_entry()], acl_age_seconds=None).allowed is True
    strict = mirror.decide([_entry()], acl_age_seconds=None, freshness_required=True)
    assert strict.allowed is False
    assert "age is unknown" in strict.reason


def test_a_tombstoned_node_is_not_authorized_by_its_old_acl(
    mirrored_service: Callable[..., Any],
) -> None:
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    alice.store.mark_deleted(3003, source="test")
    with pytest.raises(PermissionDenied) as excinfo:
        alice.get_node(3003)
    assert "tombstoned" in str(excinfo.value)


def test_a_stale_group_snapshot_is_refreshed_or_denied(
    mirrored_service: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Group membership read once at startup keeps a removed grant in force."""
    admin = mirrored_service("admin")  # no explicit groups: resolved upstream
    admin.sync.run(mode="full")
    assert admin.mirror.identity_source == "upstream"
    assert admin.get_node(3003)["ok"] is True

    admin.mirror._identity_resolved_at = admin.mirror._identity_resolved_at.replace(year=2020)

    def deny() -> Any:
        raise UpstreamUnavailable("whoami failed")

    monkeypatch.setattr(admin.client, "whoami", deny)
    with pytest.raises(PermissionDenied) as excinfo:
        admin.get_node(3003)
    assert "group membership could not be refreshed" in str(excinfo.value)


def test_a_removed_group_membership_loses_its_grant(
    repository: Any, mirrored_service: Callable[..., Any]
) -> None:
    """A successful group refresh must be able to take a grant away.

    The old refresh kept the previous groups whenever the new list was empty, so a
    membership removed upstream kept authorizing every node that group could see.
    Here the only thing that lets the identity read the node is its group.
    """
    repository.add_node(
        SimNode(
            id=9001,
            name="Administrators only",
            type=0,
            subtype=0,
            parent_id=ROOT,
            container=False,
            owner="carol",
            acl=(AclEntry("Administrators", "group", ("see", "see_contents")),),
        )
    )
    # The connector authenticates as admin and mirrors admin, so its group
    # membership really is read upstream (a service account cannot ask for
    # another user's groups).
    admin = mirrored_service("admin")
    admin.sync.run(mode="full")
    assert admin.mirror.identity_source == "upstream"
    assert admin.mirror.identity.groups == ("Administrators",)
    assert admin.get_node(9001)["ok"] is True

    repository.set_groups("admin", ())
    admin.mirror._identity_resolved_at = admin.mirror._identity_resolved_at.replace(year=2020)
    with pytest.raises(PermissionDenied):
        admin.get_node(9001)
    assert admin.mirror.identity.groups == ()


def test_a_group_refresh_replaces_the_snapshot_instead_of_merging(
    repository: Any, mirrored_service: Callable[..., Any]
) -> None:
    admin = mirrored_service("admin")
    admin.sync.run(mode="full")
    assert admin.mirror.identity.groups == ("Administrators",)
    repository.set_groups("admin", ("Legal",))
    admin.mirror._identity_resolved_at = admin.mirror._identity_resolved_at.replace(year=2020)
    with pytest.raises(PermissionDenied):
        admin.get_node(3003)
    # Replaced, not merged and not preferred: the old group is gone.
    assert admin.mirror.identity.groups == ("Legal",)


def test_an_incomplete_group_snapshot_is_refused_and_keeps_the_timestamp(
    mirrored_service: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short group list looks exactly like a revocation, so it is not used."""
    admin = mirrored_service("admin")
    admin.sync.run(mode="full")
    admin.mirror._identity_resolved_at = admin.mirror._identity_resolved_at.replace(year=2020)
    before = admin.mirror._identity_resolved_at

    def short_page() -> dict[str, Any]:
        return {
            "user": "admin",
            "display_name": "Admin",
            "groups": [],
            "group_ids": [],
            "groups_complete": False,
            "groups_error": "protocol_error",
            "id": 100,
        }

    monkeypatch.setattr(admin.client, "whoami", short_page)
    with pytest.raises(PermissionDenied) as excinfo:
        admin.get_node(3003)
    assert "could not be refreshed" in str(excinfo.value)
    assert "complete" in str(excinfo.value)
    assert admin.mirror.identity.groups == ("Administrators",)
    assert admin.mirror._identity_resolved_at == before


# --- credentials and redirects ---------------------------------------------


def test_a_cross_origin_redirect_is_refused(make_settings: Callable[..., Any]) -> None:
    """A redirect must not carry the ticket to a host the operator never named."""
    target_hits: list[str] = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            target_hits.append(self.path)
            body = json.dumps({"results": {"data": {"properties": {"id": 1}}}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            return None

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, daemon=True).start()

    class Redirector(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/api/v2/nodes/1")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return None

    redirector = ThreadingHTTPServer(("127.0.0.1", 0), Redirector)
    threading.Thread(target=redirector.serve_forever, daemon=True).start()
    try:
        settings = make_settings(f"http://127.0.0.1:{redirector.server_port}/otcs/cs.exe")
        transport = Transport(settings)
        transport.auth = _StaticAuth()
        with pytest.raises(RedirectRefused):
            transport.get("/api/v2/nodes/1")
        assert target_hits == [], "the redirect target must never receive the request"
    finally:
        redirector.shutdown()
        target.shutdown()


def test_an_https_to_http_redirect_is_refused() -> None:
    origin = origin_of("https://cs.example.com/otcs/cs.exe")
    with pytest.raises(RedirectRefused):
        check_redirect(origin, "http://cs.example.com/otcs/cs.exe/api/v2/nodes/1")


def test_a_same_origin_redirect_is_allowed() -> None:
    origin = origin_of("https://cs.example.com/otcs/cs.exe")
    check_redirect(origin, "https://cs.example.com/otcs/cs.exe/api/v2/nodes/1")
    check_redirect(origin, "https://CS.Example.com:443/api/v2/nodes/1")


def test_a_removal_notice_is_neutral_and_advances_the_cursor(
    mirrored_service: Callable[..., Any],
) -> None:
    """Deleted and moved-out look the same, and an all-filtered page still advances."""
    alice = mirrored_service("alice", groups="Legal")
    alice.sync.run(mode="full")
    # One node deleted, one removed because it left the roots: the feed must not
    # let a caller tell those apart.
    alice.store.mark_deleted(3003, source="verify")
    alice.store.mark_deleted(3004, source="out-of-scope")
    feed = alice.changes(since_seq=0, limit=1000)
    removals = [change for change in feed["changes"] if change["kind"] == "removed"]
    assert len(removals) == 2
    for change in removals:
        assert set(change) == {"seq", "node_id", "kind", "at"}

    # A page whose rows are all filtered out still moves the cursor past them, so
    # a caller cannot stall on the same page for ever.
    last = feed["last_seq"]
    empty = alice.changes(since_seq=last, limit=1000)
    assert empty["count"] == 0
    assert empty["last_seq"] == last


# --- sync, scoping and deletion --------------------------------------------


def test_delta_search_is_scoped_to_each_configured_root(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A date window alone mirrors nodes from outside the configured subtree."""
    service.sync.run(mode="full")
    scopes: list[int | None] = []
    original = service.client.search

    def spy(**kwargs: Any) -> Any:
        scopes.append(kwargs.get("parent_id"))
        return original(**kwargs)

    monkeypatch.setattr(service.client, "search", spy)
    stats = service.sync.run(mode="incremental")
    assert stats.complete is True
    assert scopes, "the delta pass must search"
    assert all(scope == ROOT for scope in scopes)


def test_a_node_that_moves_out_of_the_roots_is_removed_not_kept_live(
    service: Any, repository: Any
) -> None:
    """A row outside every configured root is out of scope, not a live document.

    The realistic way this happens is an operator narrowing ``CSM_SYNC_ROOTS``:
    the nodes that were mirrored under the old root still read back fine, so the
    old code re-applied them as "moved" and left them searchable forever.
    """
    service.sync.run(mode="full")
    assert service.store.get_node(3004) is not None
    service.sync.settings = service.settings.with_overrides(sync_roots=(POLICIES,))
    stats = service.sync.run(mode="full")
    assert stats.out_of_scope >= 1
    assert service.store.get_node(3004) is None


def test_a_proxy_404_does_not_delete_a_mirror_row(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 with no Content Server error body is a routing answer, not a deletion."""
    service.sync.run(mode="full")
    repository.delete_node(3004)
    repository.touch(CONTRACTS)

    def proxy_404(node_id: int, **kwargs: Any) -> Any:
        raise NotFound(node_id, authoritative=False)

    monkeypatch.setattr(service.client, "get_node", proxy_404)
    stats = service.sync.run(mode="incremental")
    assert stats.deleted == 0
    assert stats.unverified >= 1
    assert service.store.get_node(3004) is not None


def test_an_empty_page_that_claims_more_pages_marks_the_pass_incomplete(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A truncated page must not read as "nothing changed"."""
    service.sync.run(mode="full")
    cursor = service.store.get_state("search_cursor")

    def truncated(**kwargs: Any) -> SearchPage:
        return SearchPage(nodes=(), page=kwargs.get("page", 1), limit=10, has_more=True)

    monkeypatch.setattr(service.client, "search", truncated)
    stats = service.sync.run(mode="incremental")
    assert stats.complete is False
    assert any("came back empty" in error for error in stats.errors)
    assert service.store.get_state("search_cursor") == cursor


def test_a_page_that_contradicts_its_total_is_a_protocol_error() -> None:
    """``total_count`` says there are rows on this page; the body carries none."""
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _FakeTransport(
        [
            {
                "results": [],
                "collection": {
                    "paging": {"total_count": 5, "page_total": 2, "page": 1, "limit": 25}
                },
            }
        ]
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(ProtocolError) as excinfo:
        client.search(query="contract")
    assert "total_count=5" in str(excinfo.value)


def test_an_empty_page_for_an_empty_container_is_still_an_answer() -> None:
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _FakeTransport(
        [
            {
                "results": [],
                "collection": {
                    "paging": {"total_count": 0, "page_total": 1, "page": 1, "limit": 100}
                },
            }
        ]
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    page = client.list_children(2000)
    assert page.nodes == ()
    assert page.has_more is False


def test_a_search_hit_may_not_revive_a_tombstone(service: Any, repository: Any) -> None:
    """Indexed search data is older than the node; only a live read revives a row."""
    service.sync.run(mode="full")
    service.store.mark_deleted(3004, source="test")
    repository.touch(3004)
    stats = service.sync.run(mode="incremental")
    assert stats.complete is True
    assert service.store.get_node(3004) is None


def test_a_short_middle_page_is_a_protocol_error() -> None:
    """The server says there are more pages and this one is short: rows are missing."""
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _FakeTransport(
        [
            {
                "results": [{"data": {"properties": {"id": 1, "name": "a"}}}],
                "collection": {
                    "paging": {"total_count": 25, "page_total": 3, "page": 1, "limit": 10}
                },
            }
        ]
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(ProtocolError) as excinfo:
        client.search(query="contract", limit=10, page=1)
    assert "requested rows" in str(excinfo.value)


def test_a_page_past_the_last_page_is_a_protocol_error() -> None:
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _FakeTransport(
        [
            {
                "results": [{"data": {"properties": {"id": 1, "name": "a"}}}],
                "collection": {"paging": {"total_count": 5, "page_total": 1, "page": 4}},
            }
        ]
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(ProtocolError) as excinfo:
        client.list_children(2000, page=4, limit=10)
    assert "reports 1 pages" in str(excinfo.value)


def test_a_root_that_returns_fewer_rows_than_it_reported_marks_the_pass_incomplete(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A short answer inside the paging block is not a complete window."""
    service.sync.run(mode="full")
    cursor = service.store.get_state("search_cursor")
    original = service.client.search

    def short(**kwargs: Any) -> Any:
        page = original(**kwargs)
        if kwargs.get("parent_id") == ROOT and kwargs.get("page") == 1:
            return SearchPage(
                nodes=page.nodes[:1],
                total=(page.total or 0) + 5,
                page=1,
                limit=kwargs.get("limit", 10),
                has_more=False,
            )
        return page

    monkeypatch.setattr(service.client, "search", short)
    stats = service.sync.run(mode="incremental")
    assert stats.complete is False
    assert any("the server reported" in error for error in stats.errors)
    assert service.store.get_state("search_cursor") == cursor


def test_a_persistently_failing_root_is_visible_and_recoverable(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken root stalls the cursor; the operator gets a named root and a way out."""
    service.sync.run(mode="full")

    def broken(**kwargs: Any) -> Any:
        raise UpstreamUnavailable("root is unreachable")

    monkeypatch.setattr(service.client, "search", broken)
    for _ in range(service.settings.root_failure_threshold):
        assert service.sync.run(mode="incremental").complete is False

    status = service.sync.status()
    assert [item["root"] for item in status["stalled_roots"]] == [ROOT]
    # The verdict reaches the caller; the named root is operator diagnostics.
    checks = {check["name"]: check for check in service.health_check()["health"]["checks"]}
    assert checks["sync_roots"]["status"] == "degraded"
    operator = {
        check["name"]: check for check in service.health_check(operator=True)["health"]["checks"]
    }
    assert str(ROOT) in operator["sync_roots"]["detail"]

    monkeypatch.undo()
    requested = service.sync.request_reconciliation(reason="test")
    assert requested["reconcile_requested_at"]
    stats = service.sync.run(mode="incremental")
    # The request forces the full walk that a delta cannot be.
    assert stats.mode == "full"
    assert stats.complete is True
    assert service.sync.status()["stalled_roots"] == []
    assert not service.sync.status()["reconcile_requested_at"]


# --- failure semantics ------------------------------------------------------


def test_a_failed_deep_read_degrades_the_overall_status(
    service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The overall status used to be computed before the deep check was appended."""
    service.sync.run(mode="full")
    assert service.health_check()["health"]["status"] == "ok"

    def broken(node_id: int) -> Any:
        raise UpstreamUnavailable("version listing failed")

    monkeypatch.setattr(service.client, "list_versions", broken)
    report = service.health_check(deep=True)["health"]
    checks = {check["name"]: check for check in report["checks"]}
    assert checks["deep_read"]["status"] == "degraded"
    assert report["status"] == "degraded"


def test_a_rendition_without_a_content_type_is_refused() -> None:
    """An allowlist that accepts "no Content-Type" is not an allowlist."""
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _FakeTransport([], stream=_Response(headers={}, body=b"%PDF-1.4"))
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(CapabilityUnsupported) as excinfo:
        client.download_rendition(3001, rendition_type="pdf", version_number=1, cache_dir="/tmp")
    assert "no Content-Type" in str(excinfo.value)


def test_a_rendition_mime_prefix_does_not_pass_the_allowlist() -> None:
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "u",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _FakeTransport(
        [], stream=_Response(headers={"content-type": "application/pdfx"}, body=b"%PDF-1.4")
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(CapabilityUnsupported):
        client.download_rendition(3001, rendition_type="pdf", version_number=1, cache_dir="/tmp")


# --- the process-identity limit, refused rather than papered over ----------


def test_http_on_a_shared_interface_is_refused() -> None:
    """No per-caller binding means no shared listener."""
    assert http_exposure_problem("stdio", "0.0.0.0", allow_shared=False) is None
    assert http_exposure_problem("streamable-http", "127.0.0.1", allow_shared=False) is None
    problem = http_exposure_problem("streamable-http", "0.0.0.0", allow_shared=False)
    assert problem is not None and "no per-caller authentication" in problem
    assert http_exposure_problem("streamable-http", "0.0.0.0", allow_shared=True) is None


def test_serve_refuses_a_shared_binding_before_starting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CSM_BASE_URL", "http://127.0.0.1:9/otcs/cs.exe")
    code = main(["serve", "--transport", "streamable-http", "--host", "0.0.0.0"])
    assert code == 2
    assert "per-caller" in capsys.readouterr().err


# --- helpers ---------------------------------------------------------------


class _StaticAuth:
    def headers(self) -> dict[str, str]:
        return {"OTCSTicket": "ticket"}

    def invalidate(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {"mode": "static"}


class _Response(Response):
    def __init__(self, *, headers: dict[str, str], body: bytes) -> None:
        super().__init__(status=200, headers=headers, body=body, url="/rendition", elapsed_ms=1.0)


class _FakeTransport:
    def __init__(self, responses: list[dict[str, Any]], *, stream: Response | None = None) -> None:
        self.responses = responses
        self.stream = stream
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.metrics = type("M", (), {"requests": 0, "snapshot": staticmethod(lambda: {})})()

    def _next(self, method: str, path: str, **kwargs: Any) -> Response:
        self.calls.append((method, path, kwargs))
        payload = self.responses.pop(0)
        return Response(
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps(payload).encode(),
            url=path,
            elapsed_ms=1.0,
        )

    def get(self, path: str, **kwargs: Any) -> Response:
        return self._next("GET", path, **kwargs)

    def post_form(self, path: str, form: Any, **kwargs: Any) -> Response:
        return self._next("POST", path, form=form, **kwargs)

    def get_stream(self, path: str, **kwargs: Any) -> Response:
        assert self.stream is not None
        return self.stream


def _entry() -> Any:
    from content_server_mcp.models import PermissionEntry

    return PermissionEntry(name="alice", kind="user", rights=("see",), right_id=101)


def _alice(settings: Settings) -> Any:
    from content_server_mcp.config import Identity

    return Identity(user="alice", user_id=101)
