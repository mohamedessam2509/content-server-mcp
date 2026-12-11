"""Endpoint map for the Content Server REST API.

Every path the connector uses lives here, once. That is deliberate: the REST
surface differs between Content Server releases (v1 calls still used for a few
operations, v2 for most), and a single deployment may sit behind a different
``otcs`` context path. When a live instance disagrees with this file, the fix is
one edit in one place instead of a hunt through the client.

Everything here is relative to ``Settings.base_url``, which carries the whole
site-specific part: ``/OTCS/cs.exe`` for the default IIS alias, ``/otcs/cs`` for
the Linux/Tomcat example in the installation guide, or ``livelink`` for the Linux
installer's default CGI alias. Nothing here may hard-code one of them.

The paths below are the ones published in the **Content Server 26.4 REST API
specification** (OpenText Developer, "Content Server Rest API" 2.1.0, OAS 3.0)
and its Implementation Notes. Each line names the operation it maps to, because
a path that exists for a different verb is a trap:

* ``POST /v1/auth`` authenticate, ``GET /v1/auth`` current user, ``DELETE`` and
  ``HEAD /v1/auth`` session and verification. There is **no** ``/v2/me`` in the
  26.4 specification; the identity call is the v1 auth resource.
* ``GET /v2/nodes/{id}`` node, ``GET /v2/nodes/{id}/nodes`` subnodes,
  ``GET /v2/nodes/{id}/versions`` versions, ``GET /v2/nodes/{id}/audit`` audit,
  ``GET /v2/nodes/{id}/permissions`` all node permissions.
* ``GET /v2/nodes/{id}/versions/{version_number}/renditions`` list or get a
  rendition, ``.../renditions/content`` download it (``rendition_type`` is a
  required query parameter on the content call).
* ``POST /v2/search`` search. The ``GET`` form is marked deprecated in 26.4.
* ``GET /v2/members/memberof`` groups of the authenticated user.

These shapes follow the published specification; they have **not** been
exercised against a real Content Server by this project - see
docs/live-instance-checklist.md for what to verify first.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Endpoints:
    """Path templates relative to ``Settings.base_url``."""

    # Auth. One resource, four verbs: POST authenticate, GET current user,
    # DELETE the session, HEAD to verify. There is no v2 equivalent.
    auth: str = "/api/v1/auth"

    # Identity detail that the auth resource does not carry: the groups the
    # authenticated user belongs to, as members with ids.
    member_groups: str = "/api/v2/members/memberof"

    # Nodes
    node: str = "/api/v2/nodes/{node_id}"
    children: str = "/api/v2/nodes/{node_id}/nodes"
    versions: str = "/api/v2/nodes/{node_id}/versions"
    node_audit: str = "/api/v2/nodes/{node_id}/audit"
    node_permissions: str = "/api/v2/nodes/{node_id}/permissions"

    # Dynamic (role based) permissions are attached to a member, not a node.
    member_dynamic_permissions: str = "/api/v2/members/{member_id}/permissions/dynamic"

    # Renditions: list under a version, content download from the same path.
    version_renditions: str = "/api/v2/nodes/{node_id}/versions/{version_number}/renditions"
    version_rendition_content: str = (
        "/api/v2/nodes/{node_id}/versions/{version_number}/renditions/content"
    )

    # Search is a POST with form parameters (where/sort/page/limit/select).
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


def node_permissions_path(endpoints: Endpoints, node_id: int | str) -> str:
    return endpoints.node_permissions.format(node_id=node_id)


def version_renditions_path(endpoints: Endpoints, node_id: int | str, version_number: int) -> str:
    return endpoints.version_renditions.format(node_id=node_id, version_number=version_number)


def rendition_content_path(endpoints: Endpoints, node_id: int | str, version_number: int) -> str:
    return endpoints.version_rendition_content.format(
        node_id=node_id, version_number=version_number
    )
