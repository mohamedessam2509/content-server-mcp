"""The connector's service layer: tool operations with permission gating.

Everything an MCP tool can do goes through one method here, and every method
that touches a specific node passes through :meth:`ConnectorService._gate`
first. Keeping that in one place is the difference between a permission model
and a permission hope: there is no code path from an MCP client to a node's
metadata that skips the gate.

Results are plain dicts with an explicit ``ok`` flag. An agent that gets
``{"ok": false, "error": {"code": "permission_denied", ...}}`` can act on it; an
agent that gets a raised exception in a tool result usually cannot.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from .client import ContentServerClient
from .config import Identity, Settings
from .errors import ConnectorError, PermissionDenied, RenditionMissing
from .health import HealthService
from .models import Node, NodeVersion
from .permissions import SEE, SEE_CONTENTS, PermissionMirror, acl_age_seconds
from .store import Store
from .sync import SyncEngine
from .transport import Transport

logger = logging.getLogger(__name__)


class ConnectorService:
    """Composes transport, client, mirror, sync and health for the tool layer."""

    def __init__(
        self,
        settings: Settings,
        client: ContentServerClient,
        store: Store,
        sync: SyncEngine,
        health: HealthService,
        mirror: PermissionMirror,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self.sync = sync
        self.health = health
        self.mirror = mirror

    # ---- construction -------------------------------------------------

    @classmethod
    def from_settings(cls, settings: Settings) -> ConnectorService:
        from .auth import build_auth

        transport = Transport(settings)
        transport.auth = build_auth(transport, settings)
        client = ContentServerClient(settings, transport)
        store = Store(settings.db_path)
        identity = settings.identity
        if settings.permission_mode == "mirror" and not identity.groups:
            identity = _resolve_groups(client, identity)
        effective = settings.with_overrides(identity=identity)
        mirror = PermissionMirror(effective, identity)
        sync = SyncEngine(effective, client, store, mirror=mirror)
        health = HealthService(effective, client, store, sync, mirror=mirror)
        return cls(effective, client, store, sync, health, mirror)

    def close(self) -> None:
        self.store.close()

    # ---- permission gate ----------------------------------------------

    def _acl_for(self, node_id: int) -> tuple[Sequence[Any], float | None]:
        entries, synced_at = self.store.get_acl(node_id)
        age = acl_age_seconds(synced_at)
        if entries:
            return entries, age
        try:
            fresh = self.client.get_permissions(node_id)
        except ConnectorError as exc:
            raise PermissionDenied(
                f"no mirrored ACL for node {node_id} and the upstream read failed "
                f"({exc.code}); failing closed",
                node_id=node_id,
            ) from exc
        self.store.set_acl(node_id, fresh)
        return fresh, 0.0

    def _gate(self, node_id: int, *, require: str = SEE) -> None:
        """Refuse a call the mirrored identity may not make.

        ``see`` answers "may this identity know the node exists"; anything that
        hands back bytes - a rendition list, a rendition download - passes
        ``see_contents`` instead, because Content Server defines See as seeing the
        item's name and See Contents as opening or downloading it.
        """
        if not self.mirror.enabled:
            return
        entries, age = self._acl_for(node_id)
        self.mirror.require(entries, require=require, acl_age_seconds=age, node_id=node_id)

    def _filter(self, nodes: Sequence[Node], *, require: str = SEE) -> tuple[Node, ...]:
        """Apply the mirror to a result set (mirror mode only)."""
        if not self.mirror.enabled:
            return tuple(nodes)
        kept: list[Node] = []
        for node in nodes:
            try:
                self._gate(node.id, require=require)
            except PermissionDenied:
                continue
            kept.append(node)
        return tuple(kept)

    # ---- tools --------------------------------------------------------

    def search(
        self,
        *,
        query: str | None = None,
        where: str | None = None,
        parent_id: int | None = None,
        limit: int = 25,
        page: int = 1,
    ) -> dict[str, Any]:
        result = self.client.search(
            query=query, where=where, parent_id=parent_id, limit=limit, page=page
        )
        nodes = self._filter(result.nodes)
        filtered_out = len(result.nodes) - len(nodes)
        payload: dict[str, Any] = {
            "ok": True,
            "nodes": [node.to_dict() for node in nodes],
            "page": result.page,
            "limit": result.limit,
            "total": result.total,
            "has_more": result.has_more,
            "next_page": result.next_page,
            "source": "upstream",
        }
        if self.mirror.enabled:
            payload["permission_mode"] = "mirror"
            payload["filtered_out"] = filtered_out
        return payload

    def get_node(self, node_id: int) -> dict[str, Any]:
        self._gate(node_id)
        node = self.client.get_node(node_id)
        return {"ok": True, "node": node.to_dict()}

    def list_children(self, node_id: int, *, page: int = 1, limit: int = 100) -> dict[str, Any]:
        self._gate(node_id)
        result = self.client.list_children(node_id, page=page, limit=limit)
        nodes = self._filter(result.nodes)
        return {
            "ok": True,
            "parent_id": node_id,
            "children": [node.to_dict() for node in nodes],
            "page": result.page,
            "limit": result.limit,
            "total": result.total,
            "has_more": result.has_more,
            "next_page": result.next_page,
        }

    def list_versions(self, node_id: int) -> dict[str, Any]:
        self._gate(node_id)
        versions = self.client.list_versions(node_id)
        return {
            "ok": True,
            "node_id": node_id,
            "versions": [version.to_dict() for version in versions],
            "latest": versions[-1].version_number if versions else None,
        }

    def list_renditions(self, node_id: int, *, version: int | None = None) -> dict[str, Any]:
        self._gate(node_id, require=SEE_CONTENTS)
        resolved = self._resolve_version(node_id, version)
        renditions = self.client.list_renditions(node_id, resolved)
        return {
            "ok": True,
            "node_id": node_id,
            "version": resolved,
            "renditions": [rendition.to_dict() for rendition in renditions],
        }

    def fetch_rendition(
        self, node_id: int, *, rendition_type: str | None = None, version: int | None = None
    ) -> dict[str, Any]:
        """Download one rendition, gated on ``see_contents``.

        Two rules, both from what the documents actually say:

        * **``see_contents``, not ``see``.** See reveals that an item exists; See
          Contents is what opens or downloads it. A download path that accepted
          ``see`` would hand out bytes to an identity that may only know the item
          is there.
        * **No assumed rendition type.** No document publishes a factory-default
          list of ``rendition_type`` values, and a document need not have a PDF,
          so when the caller names no type the first type the rendition list
          returns is used and reported back with ``rendition_type_source``.
          Nothing here defaults to ``"pdf"``.
        """
        self._gate(node_id, require=SEE_CONTENTS)
        resolved = self._resolve_version(node_id, version)
        from_list = not rendition_type
        if not rendition_type:
            rendition_type = self._first_rendition_type(node_id, resolved)
        file = self.client.download_rendition(
            node_id, rendition_type=rendition_type, version_number=resolved
        )
        payload: dict[str, Any] = {"ok": True, "rendition": file.to_dict()}
        if from_list:
            payload["rendition_type_source"] = "rendition list (no type was requested)"
        return payload

    def permissions(self, node_id: int) -> dict[str, Any]:
        """Effective rights for the acting identity, plus the raw mirrored ACL.

        A caller that cannot read permissions upstream gets the mirror's copy
        instead of an error: that is the whole point of mirroring them.
        """
        entries, synced_at = self.store.get_acl(node_id)
        source = "mirror"
        if not entries:
            entries = self.client.get_permissions(node_id)
            self.store.set_acl(node_id, entries)
            source = "upstream"
        payload: dict[str, Any] = {
            "ok": True,
            "node_id": node_id,
            "identity": self.mirror.identity.to_dict(),
            "permission_mode": self.settings.permission_mode,
            "entries": [entry.to_dict() for entry in entries],
            "acl_synced_at": synced_at,
            "source": source,
        }
        if self.mirror.enabled:
            payload["effective_rights"] = sorted(self.mirror.rights_for(entries))
        else:
            # Passthrough means Content Server decides, for the identity whose
            # credentials we hold. Reporting a locally computed answer here
            # would be a guess dressed as a fact.
            payload["effective_rights"] = None
            payload["note"] = (
                "passthrough mode: access is enforced by Content Server for the "
                "authenticated identity, so no local evaluation is reported"
            )
        return payload

    def whoami(self) -> dict[str, Any]:
        resolved: dict[str, Any] | None = None
        upstream_error: dict[str, Any] | None = None
        try:
            resolved = self.client.whoami()
        except ConnectorError as exc:
            upstream_error = exc.to_dict()
        return {
            "ok": True,
            "configured_identity": self.settings.identity.to_dict(),
            "upstream_identity": resolved,
            "upstream_error": upstream_error,
            "auth_mode": self.settings.auth_mode,
            "permission_mode": self.settings.permission_mode,
            "base_url": self.settings.base_url,
        }

    def health_check(self, *, deep: bool = False) -> dict[str, Any]:
        report = self.health.check(deep=deep)
        return {"ok": report["status"] != "down", "health": report}

    def sync_status(self) -> dict[str, Any]:
        return {"ok": True, "sync": self.sync.status()}

    def sync_now(self, *, mode: str = "incremental", max_seconds: float = 60.0) -> dict[str, Any]:
        stats = self.sync.run(mode=mode, deadline_seconds=max_seconds)
        return {"ok": True, "pass": stats.to_dict(), "sync": self.sync.status()}

    def local_search(self, query: str, *, limit: int = 25) -> dict[str, Any]:
        rows = self.store.local_search(query, limit=limit)
        visible: list[dict[str, Any]] = []
        for row in rows:
            if self.mirror.enabled:
                decision = self.mirror.decide(
                    row.acl,
                    require=SEE,
                    acl_age_seconds=acl_age_seconds(row.acl_synced_at),
                )
                if not decision.allowed:
                    continue
            visible.append(row.node.to_dict())
        return {
            "ok": True,
            "nodes": visible,
            "count": len(visible),
            "source": "mirror",
            "mirror_lag_seconds": self.sync.status().get("lag_seconds"),
        }

    def changes(self, *, since_seq: int = 0, limit: int = 100) -> dict[str, Any]:
        records = self.store.changes_since(since_seq, limit=limit)
        return {
            "ok": True,
            "changes": [record.to_dict() for record in records],
            "count": len(records),
            "last_seq": self.store.last_seq(),
        }

    def audit(
        self,
        node_id: int,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        include_labels: bool = False,
    ) -> dict[str, Any]:
        """Audit rows for a node.

        ``event_type`` stays the integer Content Server sent. ``include_labels``
        adds an advisory ``event_type_label`` for the codes the OpenText
        administration guide names; unlisted codes keep the integer and get no
        label (see :mod:`content_server_mcp.audit_labels`).
        """
        self._gate(node_id)
        events = self.client.audit_events(node_id, since=since, until=until, limit=limit)
        payload: dict[str, Any] = {
            "ok": True,
            "node_id": node_id,
            "events": [event.to_dict(include_label=include_labels) for event in events],
            "count": len(events),
        }
        if include_labels:
            payload["event_type_labels"] = (
                "advisory: from the OpenText administration guide, not a 26.4 enum; "
                "unlisted codes keep the integer and get no label"
            )
        return payload

    # ---- helpers ------------------------------------------------------

    def _first_rendition_type(self, node_id: int, version: int) -> str:
        """The first ``rendition_type`` the rendition list reports for a version."""
        renditions = self.client.list_renditions(node_id, version)
        if not renditions:
            raise RenditionMissing(node_id, version_number=version)
        return renditions[0].rendition_type

    def _resolve_version(self, node_id: int, version: int | None) -> int:
        if version is not None and version > 0:
            return version
        versions = self.client.list_versions(node_id)
        if not versions:
            return 0
        latest: NodeVersion = versions[-1]
        return latest.version_number


def _resolve_groups(client: ContentServerClient, identity: Identity) -> Identity:
    """Fill in the identity's member ids and groups, but only from a source about it.

    ``GET /api/v1/auth`` and ``GET /api/v2/members/memberof`` describe the
    *authenticated* user. In mirror mode the authenticated user is usually a
    service account, so its ids and groups say nothing about the identity being
    mirrored. Trusting them would grant the wrong ACLs, which is exactly the kind
    of quiet wrongness a permission layer must not have: when the names differ,
    nothing is filled in and the caller is told to set CSM_IDENTITY_ID and
    CSM_IDENTITY_GROUPS explicitly.

    The id matters as much as the name here. 26.4 ACL entries carry ``right_id``
    and no name, so without the id a mirrored identity matches no entry at all
    and every gate fails closed.
    """
    try:
        me = client.whoami()
    except ConnectorError as exc:
        logger.warning(
            "cannot resolve the upstream identity for %s (%s); ACL entries will only match "
            "by name. Set CSM_IDENTITY_ID / CSM_IDENTITY_GROUPS explicitly.",
            identity.user,
            exc.code,
        )
        return identity

    authenticated = (me.get("user") or "").lower()
    if authenticated and authenticated == (identity.user or "").lower():
        groups = tuple(identity.groups) or tuple(me.get("groups") or ())
        group_ids = tuple(identity.group_ids) or tuple(me.get("group_ids") or ())
        logger.info(
            "resolved identity %s: id=%s, %d groups (%d ids) from the upstream session",
            identity.user,
            me.get("id"),
            len(groups),
            len(group_ids),
        )
        return Identity(
            user=identity.user,
            groups=groups,
            display_name=identity.display_name or me.get("display_name"),
            user_id=identity.user_id if identity.user_id is not None else me.get("id"),
            group_ids=group_ids,
        )

    logger.warning(
        "the connector authenticates as %r but mirrors %r, and Content Server has no "
        "cheap 'groups of another user' call; ACL entries will only match by name until "
        "CSM_IDENTITY_ID and CSM_IDENTITY_GROUPS / CSM_IDENTITY_GROUP_IDS are set",
        authenticated or "an unknown user",
        identity.user,
    )
    return identity
