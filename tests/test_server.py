"""The MCP surface: tool list, structured results, error envelopes, resources."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

import pytest

from content_server_mcp.server import build_server

pytestmark = pytest.mark.sim

EXPECTED_TOOLS = {
    "cs_search",
    "cs_local_search",
    "cs_get_node",
    "cs_list_children",
    "cs_list_versions",
    "cs_list_renditions",
    "cs_fetch_rendition",
    "cs_permissions",
    "cs_audit",
    "cs_whoami",
    "cs_health",
    "cs_sync_status",
    "cs_sync_now",
    "cs_changes",
}


def call(server: Any, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    result = asyncio.run(server.call_tool(name, arguments or {}))
    payload = result.structured_content
    assert payload is not None, "every tool returns structured content"
    return payload


def test_all_tools_are_registered(service: Any) -> None:
    server = build_server(service)
    tools = asyncio.run(server.list_tools())
    assert {tool.name for tool in tools} == EXPECTED_TOOLS
    for tool in tools:
        assert tool.description, f"{tool.name} has no description"


def test_search_tool(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_search", {"query": "contract", "limit": 5})
    assert payload["ok"] is True
    assert payload["nodes"]


def test_get_node_tool(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_get_node", {"node_id": 3001})
    assert payload["node"]["id"] == 3001


def test_error_is_a_value_not_a_crash(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_get_node", {"node_id": 999999})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "not_found"
    assert payload["error"]["retryable"] is False


def test_health_tool_and_resource(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_health")
    assert payload["health"]["status"] in {"ok", "degraded", "down"}
    resources = asyncio.run(server.list_resources())
    uris = {str(resource.uri) for resource in resources}
    assert {"cs://health", "cs://sync/state", "cs://identity"} <= uris


def test_resource_contents_are_json(service: Any) -> None:
    server = build_server(service)
    contents = asyncio.run(server.read_resource("cs://health"))
    first = contents[0]
    body = first.content if hasattr(first, "content") else first
    parsed = json.loads(body)
    # The resource answers in the same envelope as the cs_health tool, ok included:
    # a resource that dropped the flag made "resource degraded, tool ok" a real
    # question.
    tool = service.health_check()
    assert set(parsed) == set(tool) == {"ok", "health"}
    assert parsed["ok"] == tool["ok"]
    assert parsed["health"]["status"] == tool["health"]["status"]
    assert set(parsed["health"]) == set(tool["health"])


def test_sync_and_changes_tools(service: Any) -> None:
    server = build_server(service)
    sync = call(server, "cs_sync_now", {"mode": "full", "max_seconds": 30})
    assert sync["pass"]["complete"] is True
    assert sync["ok"] is True
    changes = call(server, "cs_changes", {"since_seq": 0, "limit": 3})
    assert changes["count"] == 3


def test_rendition_tool_returns_a_path(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_fetch_rendition", {"node_id": 3001, "rendition_type": "pdf"})
    assert payload["rendition"]["path"].endswith(".pdf")


def test_audit_tool(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_audit", {"node_id": 3001, "limit": 5})
    assert payload["count"] >= 1


def test_tool_schemas_expose_required_arguments(service: Any) -> None:
    server = build_server(service)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    schema = tools["cs_get_node"].input_schema
    assert schema["properties"]["node_id"]["type"] == "integer"
    assert "node_id" in schema.get("required", [])


def test_mirror_mode_tool_refusal(mirrored_service: Callable[..., Any]) -> None:
    bob = mirrored_service("bob", groups="Engineering")
    bob.sync.run(mode="full")
    server = build_server(bob)
    payload = call(server, "cs_get_node", {"node_id": 3007})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "permission_denied"
    assert "Salary" not in json.dumps(payload)


def test_rendition_tool_can_take_its_type_from_the_rendition_list(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_fetch_rendition", {"node_id": 3001})
    assert payload["ok"] is True
    assert "rendition list" in payload["rendition_type_source"]


def test_missing_rendition_is_a_named_tool_error(service: Any) -> None:
    server = build_server(service)
    payload = call(server, "cs_fetch_rendition", {"node_id": 3001, "rendition_type": "docx"})
    assert payload["ok"] is False
    assert payload["error"]["code"] == "rendition_missing"
    assert payload["error"]["retryable"] is False


def test_audit_tool_labels_are_opt_in(service: Any) -> None:
    server = build_server(service)
    plain = call(server, "cs_audit", {"node_id": 3001, "limit": 5})
    assert all("event_type_label" not in event for event in plain["events"])
    labelled = call(server, "cs_audit", {"node_id": 3001, "limit": 5, "include_labels": True})
    assert any(event.get("event_type_label") == "create" for event in labelled["events"])
