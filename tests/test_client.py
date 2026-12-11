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
from content_server_mcp.errors import (
    CapabilityUnsupported,
    ConnectorError,
    ProtocolError,
    RenditionMissing,
    UpstreamUnavailable,
)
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
    # A full middle page: the server reports 3 pages of 10, so page 2 carries 10
    # rows. A short page here would contradict the paging block (see
    # test_a_short_middle_page_is_a_protocol_error).
    payload = {
        "results": [
            {"data": {"properties": {"id": index, "name": f"a{index}"}}} for index in range(10)
        ],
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
    history = client.list_versions(3001)
    versions = history.versions
    assert history.complete is True
    assert history.latest is not None and history.latest.version_number == 2
    assert [version.version_number for version in versions] == [1, 2]
    assert versions[1].name == "doc.pdf"
    assert versions[1].size == 190120
    assert versions[1].mime_type == "application/pdf"
    # owner_id is the version owner's id; the schema publishes no creator name, so
    # it is not turned into one.
    assert versions[1].owner_id == 101
    assert versions[1].created_by is None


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
    history = client.list_versions(3001)
    assert [version.version_number for version in history.versions] == [1, 2]
    assert history.complete is True
    assert len(transport.calls) == 2


def test_permissions_parse_the_26_4_entry_shape() -> None:
    # permissions_V2ResponsePermissions: results[] of data.permissions[].
    payload = {
        "results": [
            {
                "data": {
                    "permissions": [
                        {"permissions": "see,see_contents", "right_id": 12, "type": "group"},
                        {
                            "permissions": "see, see_contents,edit_attributes",
                            "right_id": 7,
                            "type": "owner",
                        },
                        {"permissions": "see", "right_id": 99, "type": "public"},
                        {"permissions": "see", "right_id": 42, "type": "custom"},
                    ]
                }
            }
        ],
        "links": {},
    }
    client, transport = make_client([payload])
    entries = client.get_permissions(1)
    assert transport.calls[0][1] == "/api/v2/nodes/1/permissions"
    assert entries[0].kind == "group"
    assert entries[0].rights == ("see", "see_contents")
    assert entries[0].right_id == 12
    # no name comes back in 26.4, so the id is what a log line can show
    assert entries[0].name == "12"
    # the four documented values are kept as sent, not flattened to "user"
    assert [entry.kind for entry in entries] == ["group", "owner", "public", "custom"]
    assert entries[1].rights == ("edit_attributes", "see", "see_contents")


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
                        # ``id`` is the node these records belong to
                        "id": 3001,
                        "audit_date": "2026-01-01",
                        "event_type": 2,
                        "user_id": 101,
                        "target_user_id": 0,
                        "audit_name": "doc.pdf",
                    },
                    {"id": 3001, "audit_date": "2026-02-01", "event_type": 4},
                    {"id": 3001, "event_type": 1},
                ]
            }
        },
        "collection": {"paging": {"total_count": 3}},
    }
    client, _ = make_client([payload])
    events = client.audit_events(3001)
    # event_type is an integer whose enum 26.4 does not publish
    assert [event.event_type for event in events] == [2, 4]
    assert events[0].user == "101"
    assert events[1].user is None
    # ``id`` is the node the record belongs to, never an event id, and a row
    # without an audit_date is not an event at all
    assert [event.node_id for event in events] == [3001, 3001]
    assert events[0].audit_name == "doc.pdf"
    assert len(events) == 2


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


# --- envelopes, paging and search shaping the 26.4 review turned up ----------


def test_children_read_both_documented_envelopes() -> None:
    two = {
        "results": [
            {"data": {"properties": {"id": 1, "name": "a.pdf"}}},
            {"data": {"properties": {"id": 2, "name": "b.pdf"}}},
        ],
        "collection": {"paging": {"total_count": 2, "page_total": 1, "limit": 100, "page": 1}},
    }
    one = {
        "results": {"data": {"properties": {"id": 3, "name": "only.pdf"}}},
        "collection": {"paging": {"total_count": 1, "page_total": 1}},
    }
    none = {"results": [], "collection": {"paging": {"total_count": 0, "page_total": 0}}}
    client, _ = make_client([two, one, none])

    both = client.list_children(1)
    assert [node.name for node in both.nodes] == ["a.pdf", "b.pdf"]
    assert both.total == 2
    # the schema's single-object shape must not read as "no children"
    single_child = client.list_children(2)
    assert [node.name for node in single_child.nodes] == ["only.pdf"]
    assert client.list_children(3).nodes == ()


def test_children_ask_for_hidden_objects_by_default() -> None:
    payload = {"results": [], "collection": {"paging": {"total_count": 0}}}
    client, transport = make_client([payload])
    client.list_children(1)
    params = dict(transport.calls[0][2]["params"])
    assert params["show_hidden"] == "true"


def test_search_sends_select_as_a_list_of_regions() -> None:
    payload = {"results": [], "collection": {"paging": {"total_count": 0}}}
    client, transport = make_client([payload])
    client.search(query="contract", select=["OTName", "OTFileSize"])
    form = transport.calls[0][2]["form"]
    assert form["select"] == ["OTName", "OTFileSize"]
    assert form["where"] == "contract"
    assert "query" not in form
    assert "regions" not in form


def test_lql_where_groups_every_expression_before_scoping_it() -> None:
    from content_server_mcp.client import lql_where

    assert lql_where(query="contract OR agreement", parent_id=2000) == (
        "(contract OR agreement) AND OTLocation:2000"
    )
    assert lql_where(where="OTName:a OR OTName:b", query="c OR d", parent_id=2000) == (
        "(OTName:a OR OTName:b) AND (c OR d) AND OTLocation:2000"
    )
    assert lql_where(where="{OTName:a}") == "{OTName:a}"


def test_delta_window_clause_is_closed_on_both_ends() -> None:
    from content_server_mcp.client import modify_date_clause
    from content_server_mcp.config import DEFAULT_DELTA_WHERE

    clause = modify_date_clause("20261201", "20261211", DEFAULT_DELTA_WHERE)
    assert clause == '{OTModifyDate:(QLRANGE "20261201 ~ 20261211")}'
    assert ".." not in clause


def test_whoami_sends_no_node_projection_and_reads_the_data_block() -> None:
    identity = {"data": {"id": 100, "name": "admin", "display_name": "Admin", "type": 1}}
    groups = {"results": [{"data": {"properties": {"id": 104, "name": "Administrators"}}}]}
    client, transport = make_client([identity, groups])
    me = client.whoami()
    # fields=properties is a node projection; this response has no properties block
    assert not transport.calls[0][2].get("params")
    assert me["user"] == "admin"
    assert me["display_name"] == "Admin"
    assert me["groups"] == ["Administrators"]
    assert me["groups_complete"] is True


def _group_page(names: list[str], start: int = 1) -> dict[str, Any]:
    return {
        "results": [
            {"data": {"properties": {"id": start + index, "name": name}}}
            for index, name in enumerate(names)
        ]
    }


def test_group_membership_is_paged_and_completeness_is_reported() -> None:
    full = [f"Group{i}" for i in range(100)]
    client, transport = make_client([_group_page(full), _group_page(["Last"], start=500)])
    names, _ids, complete = client.list_groups(page_size=100)
    assert len(names) == 101
    assert complete is True
    assert transport.calls[1][2]["params"] == [("page", "2"), ("limit", "100")]


def test_a_group_list_that_never_ends_is_reported_incomplete() -> None:
    pages = [_group_page(["A", "B"], start=index * 10) for index in range(3)]
    client, _ = make_client(pages)
    names, _, complete = client.list_groups(page_size=2, max_pages=3)
    assert names == ["A", "B"] * 3
    assert complete is False


def test_renditions_read_both_documented_envelopes() -> None:
    top = {"data": [{"rendition_type": "pdf", "mime_type": "application/pdf", "file_size": 10}]}
    as_list = {"results": {"data": [{"rendition_type": "thumb", "mime_type": "image/png"}]}}
    as_object = {"results": {"data": {"rendition_type": "pdf", "mime_type": "application/pdf"}}}
    client, _ = make_client([top, as_list, as_object])
    assert [item.rendition_type for item in client.list_renditions(1, 1)] == ["pdf"]
    assert [item.rendition_type for item in client.list_renditions(1, 1)] == ["thumb"]
    assert [item.rendition_type for item in client.list_renditions(1, 1)] == ["pdf"]


def test_unrecognised_search_envelope_is_a_protocol_error() -> None:
    client, _ = make_client([{"items": [], "meta": {"truncated": True}}])
    with pytest.raises(ProtocolError):
        client.search(query="contract")


def test_unrecognised_children_envelope_is_a_protocol_error() -> None:
    client, _ = make_client([{"children": []}])
    with pytest.raises(ProtocolError):
        client.list_children(2000)


def test_permissions_page_to_the_end_without_a_published_paging_block() -> None:
    first = {
        "results": [
            {
                "data": {
                    "permissions": [
                        {"permissions": "see", "right_id": 1, "type": "custom"},
                        {"permissions": "see", "right_id": 2, "type": "custom"},
                    ]
                }
            }
        ]
    }
    second = {
        "results": [
            {
                "data": {
                    "permissions": [
                        {"permissions": "see", "right_id": 3, "type": "owner"},
                    ]
                }
            }
        ]
    }
    client, transport = make_client([first, second])
    entries = client.get_permissions(1, page_size=2)
    assert [entry.right_id for entry in entries] == [1, 2, 3]
    assert transport.calls[1][2]["params"] == [("page", "2"), ("limit", "2")]


def test_audit_date_filters_are_dates_not_timestamps() -> None:
    payload = {"results": {"data": {"audit": []}}, "collection": {"paging": {"total_count": 0}}}
    client, transport = make_client([payload])
    client.audit_events(3001, since="2026-01-01T10:30:00Z", until="20260131")
    params = dict(transport.calls[0][2]["params"])
    assert params["where_audit_date_start"] == "2026-01-01"
    assert params["where_audit_date_end"] == "2026-01-31"


class _RenditionFailureTransport(FakeTransport):
    """Answers the rendition list normally and fails the content download."""

    def __init__(
        self,
        error: ConnectorError,
        listing: dict[str, Any] | None,
        listing_error: ConnectorError | None = None,
    ) -> None:
        super().__init__([listing] if listing is not None else [])
        self.error = error
        self.listing_error = listing_error

    def get(self, path: str, **kwargs: Any) -> Response:
        if self.listing_error is not None:
            raise self.listing_error
        return super().get(path, **kwargs)

    def get_stream(self, path: str, **kwargs: Any) -> Response:
        raise self.error


def test_a_500_on_rendition_content_is_a_missing_rendition(tmp_path: Any) -> None:
    """The product reports an absent rendition as a generic 500, not a 404.

    The distinction matters to an agent: "there is no such rendition, list them"
    and "the server is broken, check health" are different next steps, and only
    the second is worth retrying. A 500 alone does not tell them apart, so the
    rendition listing does: it is a valid listing for this version and it does not
    carry a pdf, so absence is confirmed.
    """
    listing = {"data": [{"rendition_type": "thumb", "mime_type": "image/png"}]}
    client, _ = make_client([])
    client.transport = _RenditionFailureTransport(  # type: ignore[assignment]
        UpstreamUnavailable(
            "Content Server returned 500: Unable to get node rendition",
            details={"status": 500},
        ),
        listing,
    )
    with pytest.raises(RenditionMissing) as excinfo:
        client.download_rendition(
            3001, rendition_type="pdf", version_number=2, cache_dir=str(tmp_path)
        )
    assert excinfo.value.code == "rendition_missing"
    assert excinfo.value.retryable is False
    assert excinfo.value.details == {
        "node_id": 3001,
        "version_number": 2,
        "rendition_type": "pdf",
        "status": 500,
        "upstream": "Content Server returned 500: Unable to get node rendition",
    }


def test_a_500_that_the_rendition_list_contradicts_stays_an_outage(tmp_path: Any) -> None:
    """The listing says the pdf is there, so the 500 is the server failing."""
    listing = {"data": [{"rendition_type": "pdf", "mime_type": "application/pdf"}]}
    client, _ = make_client([])
    client.transport = _RenditionFailureTransport(  # type: ignore[assignment]
        UpstreamUnavailable("Content Server returned 500", details={"status": 500}),
        listing,
    )
    with pytest.raises(UpstreamUnavailable):
        client.download_rendition(
            3001, rendition_type="pdf", version_number=2, cache_dir=str(tmp_path)
        )


def test_a_500_with_an_unreadable_rendition_list_stays_an_outage(tmp_path: Any) -> None:
    """ "I could not check" is not "it is missing"."""
    client, _ = make_client([])
    client.transport = _RenditionFailureTransport(  # type: ignore[assignment]
        UpstreamUnavailable("Content Server returned 500", details={"status": 500}),
        None,
        listing_error=UpstreamUnavailable("the rendition list timed out"),
    )
    with pytest.raises(UpstreamUnavailable):
        client.download_rendition(
            3001, rendition_type="pdf", version_number=2, cache_dir=str(tmp_path)
        )


def test_a_503_on_rendition_content_stays_an_outage(tmp_path: Any) -> None:
    """Only a 500 means "no such rendition"; a 503 is still the server failing."""

    class FailingTransport(FakeTransport):
        def get_stream(self, path: str, **kwargs: Any) -> Response:
            raise UpstreamUnavailable("Content Server returned 503", details={"status": 503})

    client, _ = make_client([])
    client.transport = FailingTransport([])  # type: ignore[assignment]
    with pytest.raises(UpstreamUnavailable):
        client.download_rendition(
            3001, rendition_type="pdf", version_number=2, cache_dir=str(tmp_path)
        )


def test_a_malformed_rendition_listing_does_not_confirm_absence() -> None:
    """A 500 plus an unreadable listing is an upstream error, not a missing rendition."""
    from content_server_mcp.errors import UpstreamUnavailable

    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "svc",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _RenditionTransport(
        listing={"results": {"data": [{"unexpected": "shape"}]}}, download_status=500
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(UpstreamUnavailable):
        client.download_rendition(3001, rendition_type="pdf", version_number=1, cache_dir="/tmp")


def test_a_valid_empty_rendition_listing_confirms_absence() -> None:
    from content_server_mcp.errors import RenditionMissing

    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "svc",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _RenditionTransport(listing={"data": []}, download_status=500)
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(RenditionMissing):
        client.download_rendition(3001, rendition_type="pdf", version_number=1, cache_dir="/tmp")


def test_a_listing_that_carries_the_type_keeps_the_upstream_error() -> None:
    from content_server_mcp.errors import UpstreamUnavailable

    settings = Settings.from_env(
        {
            "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
            "CSM_USERNAME": "svc",
            "CSM_PASSWORD": PASSWORD,
        }
    )
    transport = _RenditionTransport(
        listing={"data": [{"rendition_type": "pdf", "file_name": "a.pdf"}]}, download_status=500
    )
    client = ContentServerClient(settings, transport)  # type: ignore[arg-type]
    with pytest.raises(UpstreamUnavailable):
        client.download_rendition(3001, rendition_type="pdf", version_number=1, cache_dir="/tmp")


class _RenditionTransport:
    """A transport whose rendition download fails and whose listing is canned."""

    def __init__(self, *, listing: dict[str, Any], download_status: int) -> None:
        self.listing = listing
        self.download_status = download_status
        self.calls: list[tuple[str, str]] = []
        self.metrics = type("M", (), {"requests": 0, "snapshot": staticmethod(lambda: {})})()

    def get(self, path: str, **kwargs: Any) -> Any:
        from content_server_mcp.transport import Response

        self.calls.append(("GET", path))
        return Response(
            status=200,
            headers={"content-type": "application/json"},
            body=json.dumps(self.listing).encode(),
            url=path,
            elapsed_ms=1.0,
        )

    def get_stream(self, path: str, **kwargs: Any) -> Any:
        from content_server_mcp.errors import UpstreamUnavailable

        raise UpstreamUnavailable(
            f"Content Server returned {self.download_status}: Unable to get node rendition",
            details={"status": self.download_status},
        )
