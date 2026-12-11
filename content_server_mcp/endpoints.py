"""Endpoint map for the Content Server REST API.

Every path the connector uses lives here, once. That is deliberate: the REST
surface differs between Content Server releases (v1 calls still used for a few
operations, v2 for most), and a single deployment may sit behind a different
``otcs`` context path. When a live instance disagrees with this file, the fix is
one edit in one place instead of a hunt through the client.

The shapes below follow the published Content Server REST API (v1 + v2 calls,
"Content Server 26.x" on developer.opentext.com) and the public Postman
collection of the same API. They have **not** been exercised against a real
Content Server by this project - see docs/live-instance-checklist.md for what to
verify first.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Endpoints:
    """Path templates relative to ``Settings.base_url``."""

    # Auth (v1 is the documented ticket endpoint; there is no v2 equivalent).
    auth: str = "/api/v1/auth"
    # Identity of the acting ticket. Not part of the documented v2 surface on
    # every release; the connector treats a 404/400 here as "unknown" and
    # requires CSM_IDENTITY_USER instead of guessing.
    me: str = "/api/v2/me"

    # Nodes
    node: str = "/api/v2/nodes/{node_id}"
    children: str = "/api/v2/nodes/{node_id}/nodes"
    versions: str = "/api/v2/nodes/{node_id}/versions"
    node_audit: str = "/api/v2/nodes/{node_id}/audit"
    node_permissions: str = "/api/v2/nodes/{node_id}/permissions"
    member_permissions: str = "/api/v2/members/{member_id}/permissions"

    # Renditions: list under a version, content download from the same path.
    version_renditions: str = "/api/v2/nodes/{node_id}/versions/{version_number}/renditions"
    version_rendition_content: str = (
        "/api/v2/nodes/{node_id}/versions/{version_number}/renditions/content"
    )

    # Search is a POST with form parameters (where/query/regions/sort/page/limit).
    search: str = "/api/v2/search"

    # OTDS (only used when auth_mode is bearer or otds_ticket).
    otds_credentials: str = "/otdsws/v1/authentication/credentials"
    otds_token: str = "/otdsws/oauth2/token"


DEFAULT_ENDPOINTS = Endpoints()


def node_path(endpoints: Endpoints, node_id: int | str) -> str:
    return endpoints.node.format(node_id=node_id)


def children_path(endpoints: Endpoints, node_id: int | str) -> str:
    return endpoints.children.format(node_id=node_id)


def versions_path(endpoints: Endpoints, node_id: int | str) -> str:
    return endpoints.versions.format(node_id=node_id)


def audit_path(endpoints: Endpoints, node_id: int | str) -> str:
    return endpoints.node_audit.format(node_id=node_id)


def version_renditions_path(endpoints: Endpoints, node_id: int | str, version_number: int) -> str:
    return endpoints.version_renditions.format(node_id=node_id, version_number=version_number)


def rendition_content_path(endpoints: Endpoints, node_id: int | str, version_number: int) -> str:
    return endpoints.version_rendition_content.format(
        node_id=node_id, version_number=version_number
    )
