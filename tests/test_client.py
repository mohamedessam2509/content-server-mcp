"""Client parsing and request shaping, including envelope variants."""

from __future__ import annotations

import json
from typing import Any

import pytest

from content_server_mcp.client import (
    ContentServerClient,
    collection,
    node_from,
    properties_of,
    single,
    unwrap,
)
from content_server_mcp.config import Settings
from content_server_mcp.errors import CapabilityUnsupported, ProtocolError
from content_server_mcp.simulator import PASSWORD
from content_server_mcp.transport import Response


class FakeTransport:
    """Records requests and replays canned responses."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.metrics = type("M", (), {"requests": 0, "snapshot": staticmethod(lambda: {})})()

    def _next(self, method: str, path: str, **kwargs: Any) -> Response:
        self.calls.append((method, path, kwargs))
        payload = self.responses.pop(0)
        body = json.dumps(payload).encode()
        return Response(
            status=200,
            headers={"content-type": "application/json"},
            body=body,
            url=path,
            elapsed_ms=1.0,
        )

    def get(self, path: str, **kwargs: Any) -> Response:
        return self._next("GET", path, **kwargs)

    def post_form(self, path: str, form: Any, **kwargs: Any) -> Response:
        return self._next("POST", path, form=form, **kwargs)

    def get_stream(self, path: str, **kwargs: Any) -> Response:
        return self._next("GET", path, **kwargs)


def make_client(responses: list[dict[str, Any]]) -> tuple[ContentServerClient, FakeTransport]:
    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "svc",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = FakeTransport(responses)
    return ContentServerClient(settings, transport), transport  # type: ignore[arg-type]


NODE = {
    "results": {
        "data": {
            "properties": {
                "id": 3001,
                "name": "Records Retention Policy 2026.pdf",
                "type": 144,
                "subtype": 0,
                "parent_id": 2001,
                "mime_type": "application/pdf",
                "size": 190120,
                "modify_date": "2026-11-11T05:10:22+00:00",
                "owner": "admin",
                "description": "Retention periods",
                "version_count": 2,
            }
        }
    }
}


# ---- envelope handling ----------------------------------------------------


def test_unwrap_handles_results_and_bare_objects() -> None:
    assert unwrap({"results": {"data": {}}}) == {"data": {}}
    assert unwrap({"properties": {}}) == {"properties": {}}


def test_unwrap_rejects_non_objects() -> None:
    with pytest.raises(ProtocolError):
        unwrap(["not", "an", "object"])


def test_collection_reads_v2_and_v1_shapes() -> None:
    assert collection({"results": {"collection": [{"id": 1}]}}) == [{"id": 1}]
    assert collection({"results": {"data": [{"id": 2}]}}) == [{"id": 2}]
    assert collection({"results": {"data": {"id": 3}}}) == [{"id": 3}]
    assert collection({"results": {}}) == []


def test_single_reads_nested_data() -> None:
    assert single(NODE)["properties"]["id"] == 3001
    assert single({"results": {"data": [{"properties": {"id": 9}}]}})["properties"]["id"] == 9


def test_single_without_node_raises_protocol_error() -> None:
    with pytest.raises(ProtocolError):
        single({"results": {}})


def test_properties_of_tolerates_flat_payloads() -> None:
    assert properties_of({"properties": {"id": 1}}) == {"id": 1}
    assert properties_of({"id": 2}) == {"id": 2}
    assert properties_of({"properties": "nonsense"}) == {"properties": "nonsense"}


def test_node_from_accepts_alternative_property_names() -> None:
    node = node_from(
        {
            "properties": {
                "data_id": "42",
                "name": "Flat",
                "type_id": 144,
                "modified_date": "2026-01-01T00:00:00Z",
                "mimetype": "application/pdf",
                "file_size": "10",
            }
        }
    )
    assert node.id == 42
    assert node.type == 144
    assert node.mime_type == "application/pdf"
    assert node.size == 10
    assert node.modified_at == "2026-01-01T00:00:00Z"


def test_node_from_requires_an_id() -> None:
    with pytest.raises(ProtocolError):
        node_from({"properties": {"name": "no id"}})


def test_container_detection_prefers_the_flag() -> None:
    assert node_from({"properties": {"id": 1, "name": "c", "container": True}}).container is True
    # no mime type and no size: treated as a container so the walk continues
    assert node_from({"properties": {"id": 2, "name": "c"}}).container is True
    # a document is not a container
    assert (
        node_from({"properties": {"id": 3, "name": "d", "mime_type": "application/pdf"}}).container
        is False
    )


# ---- requests -------------------------------------------------------------


def test_get_node_requests_properties_and_permissions_on_demand() -> None:
    client, transport = make_client([NODE, NODE])
    client.get_node(3001)
    client.get_node(3001, include_permissions=True)
    first = transport.calls[0]
    second = transport.calls[1]
    assert first[1] == "/api/v2/nodes/3001"
    assert first[2]["params"] == [("fields", "properties")]
    assert ("fields", "permissions") in second[2]["params"]


def test_search_sends_form_parameters_and_scopes_by_region() -> None:
    payload = {"results": {"collection": [], "total": 0}}
    client, transport = make_client([payload])
    client.search(query="contract", parent_id=2002, limit=500, page=2)
    _, path, kwargs = transport.calls[0]
    form = kwargs["form"]
    assert path == "/api/v2/search"
    assert form["query"] == "contract"
    assert form["regions"] == "{OTDataID:2002}"
    assert form["page"] == "2"
    assert int(form["limit"]) <= 100  # capped by max_search_limit


def test_search_pagination_from_links() -> None:
    payload = {
        "results": {
            "collection": [{"properties": {"id": 1, "name": "a"}}],
            "links": [{"rel": "next", "href": "?page=3&limit=10"}],
        }
    }
    client, _ = make_client([payload])
    page = client.search(query="a", limit=10, page=2)
    assert page.has_more is True
    assert page.next_page == 3


def test_search_pagination_from_total_when_links_are_absent() -> None:
    payload = {"results": {"collection": [{"properties": {"id": 1, "name": "a"}}], "total": 5}}
    client, _ = make_client([payload])
    page = client.search(query="a", limit=1, page=1)
    assert page.has_more is True
    assert page.next_page == 2


def test_list_versions_sorts_and_collects_rendition_types() -> None:
    payload = {
        "results": {
            "collection": [
                {
                    "properties": {
                        "version_number": 2,
                        "name": "doc.pdf",
                        "modify_date": "2026-02-01",
                    },
                    "renditions": {"collection": [{"type": "pdf"}, {"type": "thumb"}]},
                },
                {
                    "properties": {
                        "version_number": 1,
                        "name": "doc.pdf",
                        "modify_date": "2026-01-01",
                    }
                },
            ]
        }
    }
    client, _ = make_client([payload])
    versions = client.list_versions(3001)
    assert [version.version_number for version in versions] == [1, 2]
    assert versions[1].rendition_types == ("pdf", "thumb")


def test_permissions_parsing_accepts_dict_and_list_shapes() -> None:
    payload = {
        "results": {
            "data": {
                "properties": {"id": 1, "name": "x"},
                "permissions": [
                    {"name": "Legal", "type": "group", "permissions": ["SEE", "see_contents"]},
                    {"owner": "alice", "permissions": [{"name": "edit_attributes"}]},
                ],
            }
        }
    }
    client, _ = make_client([payload])
    entries = client.get_permissions(1)
    assert entries[0].kind == "group"
    assert entries[0].rights == ("see", "see_contents")
    assert entries[1].name == "alice"
    assert entries[1].rights == ("edit_attributes",)


def test_whoami_reports_capability_unsupported_when_endpoint_is_missing() -> None:
    from content_server_mcp.errors import NotFound

    class MissingMe(FakeTransport):
        def get(self, path: str, **kwargs: Any) -> Response:
            raise NotFound(path)

    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "a",
            "CSM_PASSWORD": "b",
        }
    )
    client = ContentServerClient(settings, MissingMe([]))  # type: ignore[arg-type]
    with pytest.raises(CapabilityUnsupported):
        client.whoami()


def test_audit_events_parse_and_sort_fields() -> None:
    payload = {
        "results": {
            "collection": [
                {"type": "addversion", "audit_date": "2026-01-01T00:00:00Z", "user_name": "alice"},
                {"event_type": "delete", "date": "2026-02-01T00:00:00Z"},
                {"type": "ignored-no-date"},
            ]
        }
    }
    client, _ = make_client([payload])
    events = client.audit_events(3001)
    assert [event.event_type for event in events] == ["addversion", "delete"]
    assert events[0].user == "alice"
    assert events[1].user is None
