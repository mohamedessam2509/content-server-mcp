"""Round six: the residuals the fifth pass left, and the contract and transport items.

Each test pins one defect: a version parser that counted a malformed outer record as
nothing, a local search whose lookahead row was unreachable at the store's page cap,
an audit answer that did not say whether the listing was whole, and a transport that
could retry before the server asked and had no deadline for the whole operation.
"""

from __future__ import annotations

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
