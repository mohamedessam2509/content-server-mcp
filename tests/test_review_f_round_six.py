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
