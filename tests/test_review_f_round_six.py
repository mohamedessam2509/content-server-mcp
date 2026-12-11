"""Round six: the residuals the fifth pass left, and the contract and transport items.

Each test pins one defect: a version parser that counted a malformed outer record as
nothing, a local search whose lookahead row was unreachable at the store's page cap,
an audit answer that did not say whether the listing was whole, and a transport that
could retry before the server asked and had no deadline for the whole operation.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

pytestmark = pytest.mark.sim


class FakeResponse:
    """A transport answer carrying one prepared payload."""

    def __init__(self, payload: Any, headers: dict[str, str] | None = None) -> None:
        self._payload = payload
        self.headers = headers or {}

    def json(self) -> Any:
        return self._payload


def client_with(payload: Any) -> Any:
    from content_server_mcp.client import ContentServerClient
    from content_server_mcp.config import Settings
    from content_server_mcp.transport import Transport

    settings = Settings(base_url="http://example.invalid/otcs/cs.exe")
    transport = Transport(settings)
    client = ContentServerClient(settings, transport)
    transport.get = lambda *args, **kwargs: FakeResponse(payload)  # type: ignore[method-assign]
    return client


# --- F08 residual: the outer record of a versions answer is validated too -------


def test_a_malformed_outer_version_record_is_not_read_as_nothing() -> None:
    """A ``results[]`` element nothing could read used to count as zero unreadable."""
    from content_server_mcp.client import block_items_report

    payload: dict[str, Any] = {
        "results": [
            {"data": {"versions": [{"version_number": 1}]}},
            "a record this parser cannot read",
            {"data": {"properties": {"id": 3001}}},
        ],
        "collection": [{"paging": [{"page_total": 1}]}],
    }
    records, unreadable = block_items_report(payload, "versions")
    assert [record["version_number"] for record in records] == [1]
    assert unreadable == 2, "the outer records were dropped without being counted"

    history = client_with(payload).list_versions(3001)
    assert [version.version_number for version in history.versions] == [1]
    assert history.complete is False
    assert history.latest is None
    assert "could not be read" in (history.reason or ""), history.reason


def test_a_versions_answer_with_no_versions_block_is_not_the_whole_history() -> None:
    """A missing block is not an empty history: it is an answer nothing could read."""
    from content_server_mcp.client import block_items_report

    payload: dict[str, Any] = {
        "results": [{"data": {"properties": {"id": 3001}}}],
        "collection": [{"paging": [{"page_total": 1}]}],
    }
    records, unreadable = block_items_report(payload, "versions")
    assert records == []
    assert unreadable == 1

    history = client_with(payload).list_versions(3001)
    assert history.versions == ()
    assert history.complete is False
    assert history.latest is None


def test_a_body_that_is_not_an_object_is_one_unreadable_record() -> None:
    from content_server_mcp.client import block_items_report

    assert block_items_report(["not", "an", "object"], "versions") == ([], 1)
    assert block_items_report({"results": {"data": "not an object"}}, "audit") == ([], 1)


# --- F05 residual: the lookahead row is reachable at the store's page cap -------


def _mirror_documents(service: Any, count: int) -> None:
    from content_server_mcp.models import Node

    for index in range(count):
        service.store.upsert_node(
            Node(id=9000 + index, name=f"doc-{index:04d}.pdf", type=144), source="sync"
        )


def test_a_full_page_at_the_cap_still_reports_the_row_that_follows(
    make_settings: Any,
) -> None:
    """The store capped retrieval at the page size, so the lookahead row was lost."""
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(make_settings("http://example.invalid/otcs/cs.exe"))
    try:
        _mirror_documents(service, 201)
        page = service.local_search("", limit=200)
        assert page["count"] == 200
        assert page["has_more"] is True, "a full page at the cap claimed to be the whole set"
        assert page["next_offset"] == 200

        rest = service.local_search("", limit=200, offset=page["next_offset"])
        assert rest["count"] == 1
        assert rest["has_more"] is False
        assert "next_offset" not in rest
    finally:
        service.close()


def test_a_match_set_that_is_exactly_one_page_carries_no_continuation(
    make_settings: Any,
) -> None:
    from content_server_mcp.service import ConnectorService

    service = ConnectorService.from_settings(make_settings("http://example.invalid/otcs/cs.exe"))
    try:
        _mirror_documents(service, 200)
        page = service.local_search("", limit=200)
        assert page["count"] == 200
        assert page["has_more"] is False, "the lookahead row does not exist, so nothing follows"
        assert "next_offset" not in page
    finally:
        service.close()


# --- M02-M07: the tool contracts say what the tools actually do ----------------


def _tools(service: Any) -> dict[str, Any]:
    from content_server_mcp.server import build_server

    return {tool.name: tool for tool in asyncio.run(build_server(service).list_tools())}


def test_the_local_search_description_states_its_freshness_and_its_per_caller_gap(
    service: Any,
) -> None:
    """It promised speed and lag, and said nothing about authorization or availability."""
    description = _tools(service)["cs_local_search"].description or ""
    assert "mirror_lag_seconds" in description
    assert "authorization" in description.lower(), description
    assert "per-caller" in description, description
    assert "capability_unsupported" in description, description
    assert "best effort" in description, description


def test_the_permissions_description_does_not_promise_effective_rights_in_passthrough(
    service: Any,
) -> None:
    description = _tools(service)["cs_permissions"].description or ""
    assert "effective_rights" in description
    assert "null" in description and "passthrough" in description, description

    payload = service.permissions(3001)
    assert payload["permission_mode"] == "passthrough"
    assert payload["effective_rights"] is None


def test_the_version_description_ties_latest_to_a_complete_listing(service: Any) -> None:
    description = _tools(service)["cs_list_versions"].description or ""
    assert "versions_complete" in description
    assert "complete" in description and "latest" in description


def test_the_rendition_description_says_where_the_path_is(service: Any) -> None:
    description = _tools(service)["cs_fetch_rendition"].description or ""
    assert "host running this connector" in description, description

    payload = service.fetch_rendition(3001, rendition_type="pdf")
    assert payload["rendition"]["path"]
    assert "connector" in payload["path_scope"], payload["path_scope"]


def test_audit_says_whether_the_page_is_the_whole_trail(service: Any) -> None:
    """One page used to be returned as the trail, and dates as if they were timestamps."""
    first = service.audit(3001, limit=2)
    assert first["count"] == 2
    assert first["has_more"] is True
    assert first["next_page"] == 2
    assert first["audit_complete"] is False
    assert first["audit_note"], "an incomplete trail has to say what is missing"

    rest = service.audit(3001, page=first["next_page"], limit=2)
    assert rest["has_more"] is False
    assert rest["next_page"] is None
    assert rest["audit_complete"] is True

    dated = service.audit(3001, since="2026-01-01T10:30:00Z")
    assert "date" in dated["date_filter_precision"]
    assert "truncated" in dated["date_filter_precision"]


def test_audit_reports_a_page_that_could_not_be_read_as_incomplete() -> None:
    payload = {
        "results": {"data": {"audit": [{"id": 3001, "audit_date": "2026-01-01"}, {"id": 3001}]}},
        "collection": {"paging": {"total_count": 2, "page_total": 1}},
    }
    listing = client_with(payload).audit_listing(3001)
    assert len(listing.events) == 1
    assert listing.complete is False
    assert "no date" in (listing.reason or ""), listing.reason


def test_sync_now_refuses_a_mode_and_a_duration_it_cannot_use(service: Any) -> None:
    from content_server_mcp.errors import InvalidRequest

    for mode in ("everything", 7, None):
        with pytest.raises(InvalidRequest):
            service.sync_now(mode=mode)  # type: ignore[arg-type]
    for seconds in (-1, float("nan"), float("inf"), "60", 10_000):
        with pytest.raises(InvalidRequest):
            service.sync_now(max_seconds=seconds)  # type: ignore[arg-type]

    # The tool turns the refusal into a value an agent can act on, not a crash.
    from content_server_mcp.server import build_server

    result = asyncio.run(build_server(service).call_tool("cs_sync_now", {"mode": "everything"}))
    assert result.structured_content is not None
    assert result.structured_content["ok"] is False
    assert result.structured_content["error"]["code"] == "invalid_request"


# --- C03: an OTDS outage is not a rejected credential --------------------------


class OtdsTransport:
    """A transport whose OTDS calls fail with one prepared status."""

    def __init__(self, status: int, body: str = "", headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.body = body
        self.headers = headers or {}

    def open_absolute(self, request: Any, *, allowed_origin: str) -> Any:
        import io
        import urllib.error

        raise urllib.error.HTTPError(
            request.full_url, self.status, "failed", self.headers, io.BytesIO(self.body.encode())
        )


def _otds_settings(**overrides: Any) -> Any:
    from content_server_mcp.config import Settings

    base: dict[str, Any] = {
        "base_url": "http://example.invalid/otcs/cs.exe",
        "auth_mode": "otds_ticket",
        "otds_url": "https://otds.example/",
        "username": "svc",
        "password": "secret",
    }
    base.update(overrides)
    return Settings(**base)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_an_otds_service_error_is_not_reported_as_bad_credentials(status: int) -> None:
    from content_server_mcp.auth import OtdsTicketAuth
    from content_server_mcp.errors import UpstreamUnavailable

    auth = OtdsTicketAuth(OtdsTransport(status, "<html>gateway</html>"), _otds_settings())  # type: ignore[arg-type]
    with pytest.raises(UpstreamUnavailable) as excinfo:
        auth.headers()
    assert excinfo.value.retryable is True


def test_an_otds_refusal_of_the_credentials_stays_an_auth_failure() -> None:
    from content_server_mcp.auth import OtdsTicketAuth
    from content_server_mcp.errors import UpstreamAuthFailed

    auth = OtdsTicketAuth(OtdsTransport(401, '{"error":"invalid_grant"}'), _otds_settings())  # type: ignore[arg-type]
    with pytest.raises(UpstreamAuthFailed) as excinfo:
        auth.headers()
    assert excinfo.value.retryable is False


def test_an_otds_token_service_error_is_not_an_auth_failure() -> None:
    from content_server_mcp.auth import BearerAuth
    from content_server_mcp.errors import UpstreamUnavailable

    settings = _otds_settings(auth_mode="bearer", otds_client_id="id", otds_client_secret="secret")
    auth = BearerAuth(OtdsTransport(503), settings)  # type: ignore[arg-type]
    with pytest.raises(UpstreamUnavailable):
        auth.headers()


# --- C04: Retry-After is honoured in both forms, and never retried early ------


def test_parse_retry_after_reads_seconds_and_http_dates() -> None:
    import email.utils

    from content_server_mcp.transport import parse_retry_after

    assert parse_retry_after("5") == 5.0
    assert parse_retry_after(" 0 ") == 0.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("soon") is None
    now = 1_800_000_000.0
    header = email.utils.formatdate(now + 120, usegmt=True)
    assert parse_retry_after(header, now=now) == pytest.approx(120, abs=1)


def _failing_transport(make_settings: Any, status: int, headers: dict[str, str], **env: str) -> Any:
    import io
    import urllib.error

    from content_server_mcp.auth import build_auth
    from content_server_mcp.transport import Transport

    settings = make_settings("http://example.invalid/otcs/cs.exe", **env)
    sleeps: list[float] = []
    transport = Transport(settings, sleeper=sleeps.append)
    transport.auth = build_auth(transport, settings)

    def once(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.HTTPError(
            "http://example.invalid/otcs/cs.exe/api/v2/nodes/1",
            status,
            "failed",
            headers,
            io.BytesIO(b""),
        )

    transport._once = once  # type: ignore[method-assign]
    return transport, sleeps


def test_a_retry_after_longer_than_the_backoff_ceiling_is_not_retried_early(
    make_settings: Any,
) -> None:
    from content_server_mcp.errors import RateLimited

    transport, sleeps = _failing_transport(
        make_settings, 429, {"Retry-After": "120"}, CSM_BACKOFF_MAX_SECONDS="5"
    )
    with pytest.raises(RateLimited) as excinfo:
        transport.get("/api/v2/nodes/1")
    assert sleeps == [], "it waited and retried instead of reporting the delay it was given"
    assert excinfo.value.details["retry_after_seconds"] == 120


def test_a_retry_after_that_fits_is_waited_exactly(make_settings: Any) -> None:
    from content_server_mcp.errors import RateLimited

    transport, sleeps = _failing_transport(
        make_settings, 429, {"Retry-After": "3"}, CSM_BACKOFF_MAX_SECONDS="20", CSM_MAX_RETRIES="1"
    )
    with pytest.raises(RateLimited):
        transport.get("/api/v2/nodes/1")
    assert sleeps == [3.0], "the server's own delay is the delay, not a capped one"


def test_an_http_date_retry_after_is_waited_not_ignored(make_settings: Any) -> None:
    import email.utils
    import time

    from content_server_mcp.errors import RateLimited

    header = email.utils.formatdate(time.time() + 4, usegmt=True)
    transport, sleeps = _failing_transport(
        make_settings,
        429,
        {"Retry-After": header},
        CSM_BACKOFF_MAX_SECONDS="30",
        CSM_MAX_RETRIES="1",
    )
    with pytest.raises(RateLimited):
        transport.get("/api/v2/nodes/1")
    assert sleeps, "a date form was read as no guidance at all"
    assert 0 < sleeps[0] <= 5


# --- C05: one deadline covers retries, pages and ACL refreshes ----------------


def test_an_operation_deadline_stops_the_retry_loop(make_settings: Any) -> None:
    import urllib.error

    from content_server_mcp.auth import build_auth
    from content_server_mcp.errors import UpstreamTimeout
    from content_server_mcp.transport import Transport, operation_deadline

    settings = make_settings("http://example.invalid/otcs/cs.exe", CSM_MAX_RETRIES="6")
    now = [0.0]
    transport = Transport(settings, sleeper=lambda delay: None)
    transport.auth = build_auth(transport, settings)
    attempts: list[int] = []

    def once(*args: Any, **kwargs: Any) -> Any:
        attempts.append(1)
        now[0] += 6.0
        raise urllib.error.URLError("boom")

    transport._once = once  # type: ignore[method-assign]
    with operation_deadline(10.0, clock=lambda: now[0]), pytest.raises(UpstreamTimeout):
        transport.get("/api/v2/nodes/1")
    assert len(attempts) < 6, "the deadline did not stop the retries"


def test_a_wait_longer_than_the_deadline_is_not_awaited(make_settings: Any) -> None:
    import urllib.error

    from content_server_mcp.auth import build_auth
    from content_server_mcp.errors import UpstreamTimeout
    from content_server_mcp.transport import Transport, operation_deadline

    settings = make_settings(
        "http://example.invalid/otcs/cs.exe",
        CSM_MAX_RETRIES="6",
        CSM_BACKOFF_BASE_SECONDS="1",
    )
    now = [0.0]
    slept: list[float] = []

    def sleeper(delay: float) -> None:
        slept.append(delay)
        now[0] += delay

    transport = Transport(settings, sleeper=sleeper)
    transport.auth = build_auth(transport, settings)
    transport._once = lambda *a, **k: (_ for _ in ()).throw(urllib.error.URLError("boom"))  # type: ignore[method-assign]

    with operation_deadline(2.5, clock=lambda: now[0]), pytest.raises(UpstreamTimeout):
        transport.get("/api/v2/nodes/1")
    assert len(slept) == 1 and slept[0] < 2.5, "it slept past the deadline instead of reporting it"


def test_a_page_walk_stops_at_the_operation_deadline() -> None:
    """Pagination used to be bounded per page, so a walk had no ceiling of its own."""
    from content_server_mcp.client import ContentServerClient
    from content_server_mcp.config import Settings
    from content_server_mcp.errors import UpstreamTimeout
    from content_server_mcp.transport import Transport, operation_deadline

    settings = Settings(base_url="http://example.invalid/otcs/cs.exe")
    transport = Transport(settings)
    client = ContentServerClient(settings, transport)
    pages: list[int] = []
    now = [0.0]

    class Page:
        def json(self) -> dict[str, Any]:
            page = len(pages) + 1
            pages.append(page)
            now[0] += 1.0
            return {
                "results": [
                    {
                        "data": {
                            "versions": [
                                {"version_number": page * 100 + index} for index in range(100)
                            ]
                        }
                    }
                ]
            }

    transport.get = lambda *a, **k: Page()  # type: ignore[method-assign]
    with operation_deadline(3.0, clock=lambda: now[0]), pytest.raises(UpstreamTimeout):
        client.list_versions(3001)
    assert len(pages) < 5, "the page walk ignored the operation deadline"


def test_a_tool_call_runs_inside_one_operation_deadline(service: Any) -> None:
    from content_server_mcp.transport import current_deadline

    assert current_deadline() is None
    with service.operation():
        deadline = current_deadline()
        assert deadline is not None
        assert deadline.seconds == service.settings.operation_deadline_seconds
    assert current_deadline() is None


def test_a_sync_pass_keeps_the_budget_it_was_given(service: Any) -> None:
    """A 120s pass must not be cut at the tool call's default deadline."""
    from content_server_mcp.models import SyncStats
    from content_server_mcp.transport import current_deadline

    seen: dict[str, Any] = {}

    def fake_run(*, mode: str = "incremental", deadline_seconds: float | None = None) -> Any:
        seen["deadline"] = current_deadline()
        seen["budget"] = deadline_seconds
        return SyncStats(mode=mode, started_at="2026-12-11T00:00:00Z")

    service.sync.run = fake_run  # type: ignore[method-assign]
    service.sync_now(mode="full", max_seconds=120)
    assert seen["budget"] == 120
    assert seen["deadline"] is not None and seen["deadline"].seconds == 120

    service.sync_now(mode="full", max_seconds=0)
    assert seen["deadline"] is not None and seen["deadline"].seconds is None
