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


# A node exactly as 26.4 publishes it: properties plus the latest version, which
# is where size and mime type live. There is no version count in either block.
NODE = {
    "results": {
        "data": {
            "properties": {
                "id": 3001,
                "name": "Records Retention Policy 2026.pdf",
                "type": 144,
                "parent_id": 2001,
                "container": False,
                "modify_date": "2026-11-11T05:10:22+00:00",
                "create_date": "2026-05-01T00:00:00+00:00",
                "owner": "admin",
                "description": "Retention periods",
                "versionable": True,
            },
            "versions": {
                "version_number": 2,
                "file_name": "Records Retention Policy 2026.pdf",
                "file_size": 190120,
                "mime_type": "application/pdf",
                "create_date": "2026-11-11T05:10:22+00:00",
            },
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


def test_get_node_asks_for_properties_and_the_latest_version() -> None:
    client, transport = make_client([NODE, NODE])
    client.get_node(3001)
    client.get_node(3001, include_permissions=True)
    first = transport.calls[0]
    second = transport.calls[1]
    assert first[1] == "/api/v2/nodes/3001"
    # size and mime type are version facts in 26.4, so the latest version is
    # requested alongside the properties.
    assert first[2]["params"] == [("fields", "properties"), ("fields", "versions.element(0)")]
    assert ("fields", "permissions") in second[2]["params"]


def test_search_sends_one_lql_clause_and_no_query_or_regions_field() -> None:
    payload = {"results": [], "collection": {"paging": {"total_count": 0}}}
    client, transport = make_client([payload])
    client.search(query="contract", parent_id=2002, limit=500, page=2)
    _, path, kwargs = transport.calls[0]
    form = kwargs["form"]
    assert path == "/api/v2/search"
    assert form["where"] == "contract AND OTLocation:2002"
    assert "query" not in form
    assert "regions" not in form
    assert "fields" not in form  # not a search body parameter in 26.4
    assert form["page"] == "2"
    assert int(form["limit"]) <= 100  # capped by max_search_limit


def test_lql_where_keeps_an_or_clause_together() -> None:
    from content_server_mcp.client import lql_where

    assert lql_where(where="OTName:a OR OTName:b", parent_id=2000) == (
        "(OTName:a OR OTName:b) AND OTLocation:2000"
    )
    assert lql_where(where="{OTModifiedDate:2026-01-01..}") == "{OTModifiedDate:2026-01-01..}"
    assert lql_where() is None


def test_search_pagination_from_the_paging_block() -> None:
    payload = {
        "results": [{"data": {"properties": {"id": 1, "name": "a"}}}],
        "collection": {"paging": {"total_count": 25, "page_total": 3, "page": 2, "limit": 10}},
    }
    client, _ = make_client([payload])
    page = client.search(query="a", limit=10, page=2)
    assert page.total == 25
    assert page.has_more is True
    assert page.next_page == 3


def test_search_pagination_from_total_when_page_total_is_absent() -> None:
    payload = {
        "results": [{"data": {"properties": {"id": 1, "name": "a"}}}],
        "collection": {"paging": {"total_count": 5}},
    }
    client, _ = make_client([payload])
    page = client.search(query="a", limit=1, page=1)
    assert page.has_more is True
    assert page.next_page == 2


def test_list_children_reads_the_results_array() -> None:
    payload = {
        "results": [
            {"data": {"properties": {"id": 1, "name": "Policies", "container": True}}},
            {"data": {"properties": {"id": 2, "name": "Contracts", "container": True}}},
        ],
        "collection": {"paging": {"total_count": 2, "page_total": 1}},
    }
    client, _ = make_client([payload])
    page = client.list_children(2000)
    assert [node.name for node in page.nodes] == ["Policies", "Contracts"]
    assert page.total == 2
    assert page.has_more is False


def test_list_versions_reads_the_versions_block() -> None:
    payload = {
        "results": [
            {
                "data": {
                    "versions": {
                        "version_number": 2,
                        "file_name": "doc.pdf",
                        "file_size": 190120,
                        "mime_type": "application/pdf",
                        "create_date": "2026-02-01T00:00:00Z",
                        "owner_id": 101,
                    }
                }
            },
            {
                "data": {
                    "versions": {
                        "version_number": 1,
                        "file_name": "doc.pdf",
                        "file_size": 184320,
                        "mime_type": "application/pdf",
                        "create_date": "2026-01-01T00:00:00Z",
                        "owner_id": 101,
                    }
                }
            },
        ],
        "collection": [{"paging": [{"page_total": 1}]}],
    }
    client, _ = make_client([payload])
    versions = client.list_versions(3001)
    assert [version.version_number for version in versions] == [1, 2]
    assert versions[1].name == "doc.pdf"
    assert versions[1].size == 190120
    assert versions[1].mime_type == "application/pdf"
    assert versions[1].created_by == "101"


def test_list_versions_follows_page_total() -> None:
    page_one = {
        "results": [{"data": {"versions": {"version_number": 1, "file_name": "d.pdf"}}}],
        "collection": [{"paging": [{"page_total": 2}]}],
    }
    page_two = {
        "results": [{"data": {"versions": {"version_number": 2, "file_name": "d.pdf"}}}],
        "collection": [{"paging": [{"page_total": 2}]}],
    }
    client, transport = make_client([page_one, page_two])
    versions = client.list_versions(3001)
    assert [version.version_number for version in versions] == [1, 2]
    assert len(transport.calls) == 2


def test_permissions_parse_the_26_4_entry_shape() -> None:
    payload = {
        "results": {
            "data": {
                "permissions": [
                    {"permissions": "see,see_contents", "right_id": 12, "type": "group"},
                    {
                        "permissions": "see, see_contents,edit_attributes",
                        "right_id": 7,
                        "type": "owner",
                    },
                    {"permissions": "see", "right_id": 99, "type": "public"},
                ]
            }
        }
    }
    client, transport = make_client([payload])
    entries = client.get_permissions(1)
    assert transport.calls[0][1] == "/api/v2/nodes/1/permissions"
    assert entries[0].kind == "group"
    assert entries[0].rights == ("see", "see_contents")
    assert entries[0].right_id == 12
    # no name comes back in 26.4, so the id is what a log line can show
    assert entries[0].name == "12"
    assert entries[1].kind == "user"
    assert entries[1].rights == ("edit_attributes", "see", "see_contents")
    assert entries[2].kind == "public"


def test_permissions_use_a_name_when_the_response_has_one() -> None:
    payload = {
        "results": {
            "data": {
                "permissions": [
                    {"permissions": ["see"], "right_id": 12, "type": "group", "name": "Legal"}
                ]
            }
        }
    }
    client, _ = make_client([payload])
    entries = client.get_permissions(1)
    assert entries[0].name == "Legal"
    assert entries[0].rights == ("see",)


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


def test_audit_events_read_the_audit_block() -> None:
    payload = {
        "results": {
            "data": {
                "audit": [
                    {
                        "id": 1,
                        "audit_date": "2026-01-01T00:00:00Z",
                        "event_type": 2,
                        "user_id": 101,
                        "target_user_id": 0,
                        "audit_name": "doc.pdf",
                    },
                    {"id": 2, "audit_date": "2026-02-01T00:00:00Z", "event_type": 4},
                    {"id": 3, "event_type": 1},
                ]
            }
        },
        "collection": {"paging": {"total_count": 3}},
    }
    client, _ = make_client([payload])
    events = client.audit_events(3001)
    assert [event.event_type for event in events] == ["2", "4"]
    assert events[0].user == "101"
    assert events[1].user is None
    assert events[0].event_id == 1


def test_whoami_reads_the_identity_and_the_groups() -> None:
    identity = {"data": {"id": 100, "name": "admin", "display_name": "Admin", "type": 1}}
    groups = {
        "results": [
            {"data": {"properties": {"id": 104, "name": "Administrators", "type": 2}}},
            {"data": {"properties": {"id": 105, "name": "Legal", "type": 2}}},
        ]
    }
    client, transport = make_client([identity, groups])
    me = client.whoami()
    assert transport.calls[0][1] == "/api/v1/auth"
    assert transport.calls[1][1] == "/api/v2/members/memberof"
    assert me["user"] == "admin"
    assert me["id"] == 100
    assert me["groups"] == ["Administrators", "Legal"]
    assert me["group_ids"] == [104, 105]
    assert me["groups_error"] is None


def test_whoami_reports_a_group_lookup_failure_without_losing_the_identity() -> None:
    identity = {"data": {"id": 100, "name": "admin", "display_name": "Admin"}}

    class NoGroups(FakeTransport):
        def get(self, path: str, **kwargs: Any) -> Response:
            if path.endswith("/memberof"):
                from content_server_mcp.errors import CapabilityUnsupported

                raise CapabilityUnsupported("groups", "not permitted")
            return super().get(path, **kwargs)

    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "a",
            "CSM_PASSWORD": "b",
        }
    )
    client = ContentServerClient(settings, NoGroups([identity]))  # type: ignore[arg-type]
    me = client.whoami()
    assert me["user"] == "admin"
    assert me["groups"] == []
    assert me["groups_error"] is not None
