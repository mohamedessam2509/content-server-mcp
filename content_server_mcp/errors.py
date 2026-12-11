"""Error taxonomy for the connector.

Every failure that can reach an MCP client carries a stable ``code`` so an agent
can branch on it instead of pattern matching on English. Errors are also the
place where "the connector refused" is kept distinct from "the server said no":
``PermissionDenied`` is ours, ``UpstreamForbidden`` is Content Server's.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ConnectorError(Exception):
    """Base class for every connector error."""

    code: str = "connector_error"
    message: str = "connector error"
    hint: str | None = None
    retryable: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.hint:
            payload["hint"] = self.hint
        if self.details:
            payload["details"] = self.details
        return payload


class ConfigError(ConnectorError):
    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(code="config_error", message=message, hint=hint)


class ProtocolError(ConnectorError):
    """The upstream answer did not look like the REST envelope we expect."""

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="protocol_error",
            message=message,
            hint="The response envelope did not match the documented v2 shape. "
            "Check the Content Server version and the endpoint map in "
            "content_server_mcp/endpoints.py.",
            details=details or {},
        )


class UpstreamUnavailable(ConnectorError):
    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="upstream_unavailable",
            message=message,
            hint="Content Server did not answer. Check the host, network path and service state.",
            retryable=True,
            details=details or {},
        )


class UpstreamTimeout(ConnectorError):
    def __init__(self, message: str) -> None:
        super().__init__(
            code="upstream_timeout",
            message=message,
            hint="Raise CSM_TIMEOUT_SECONDS or narrow the query.",
            retryable=True,
        )


class UpstreamAuthFailed(ConnectorError):
    def __init__(self, message: str = "authentication with Content Server failed") -> None:
        super().__init__(
            code="upstream_auth_failed",
            message=message,
            hint="Check CSM_USERNAME/CSM_PASSWORD (or the OTDS client credentials) "
            "and whether the account is locked or its password expired.",
            retryable=False,
        )


class UpstreamForbidden(ConnectorError):
    """Content Server refused the *acting identity* for this object."""

    def __init__(self, message: str, node_id: int | None = None) -> None:
        super().__init__(
            code="upstream_forbidden",
            message=message,
            hint="The acting identity does not have the required right on this node upstream.",
            retryable=False,
            details={"node_id": node_id} if node_id is not None else {},
        )


class NotFound(ConnectorError):
    def __init__(self, node_id: int | str) -> None:
        super().__init__(
            code="not_found",
            message=f"node {node_id} does not exist or is not visible to the acting identity",
            retryable=False,
            details={"node_id": node_id},
        )


class RenditionMissing(ConnectorError):
    """The version has no rendition of the requested type.

    Content Server reports an absent rendition with a generic 500 ("Unable to get
    node rendition") and does not send a 404 for it, so this error exists to keep
    "there is no such rendition" apart from "the server is broken". The two lead
    an agent to different next steps: list the renditions, or check health.
    """

    def __init__(
        self,
        node_id: int,
        *,
        version_number: int,
        rendition_type: str | None = None,
        status: int | None = None,
        upstream: str | None = None,
    ) -> None:
        details: dict[str, Any] = {
            "node_id": node_id,
            "version_number": version_number,
        }
        if rendition_type:
            details["rendition_type"] = rendition_type
        if status is not None:
            details["status"] = status
        if upstream:
            details["upstream"] = upstream
        message = f"node {node_id} version {version_number} has no renditions"
        if rendition_type:
            message = (
                f"node {node_id} version {version_number} has no rendition of type "
                f"{rendition_type!r}"
            )
        super().__init__(
            code="rendition_missing",
            message=message,
            hint=(
                "Content Server answers a request for an absent rendition with a generic 500 "
                "and no 404, so this is read as a missing rendition rather than an outage. "
                "Call cs_list_renditions and request one of the rendition_type values it "
                "returns; do not assume a pdf rendition exists."
            ),
            retryable=False,
            details=details,
        )


class RateLimited(ConnectorError):
    def __init__(
        self,
        retry_after_seconds: float | None,
        message: str = "Content Server rate limited the request",
    ) -> None:
        super().__init__(
            code="rate_limited",
            message=message,
            hint="The connector backs off automatically; slow the caller down if this persists.",
            retryable=True,
            details={"retry_after_seconds": retry_after_seconds},
        )


class PermissionDenied(ConnectorError):
    """The connector's own policy refused the call (never upstream's answer)."""

    def __init__(self, message: str, node_id: int | None = None) -> None:
        super().__init__(
            code="permission_denied",
            message=message,
            hint="The mirrored permissions for the acting identity do not allow this. "
            "This is the connector's decision, not Content Server's.",
            retryable=False,
            details={"node_id": node_id} if node_id is not None else {},
        )


class IdentityUnresolved(ConnectorError):
    def __init__(self, message: str) -> None:
        super().__init__(
            code="identity_unresolved",
            message=message,
            hint="Set CSM_IDENTITY_USER (and CSM_IDENTITY_GROUPS if needed) so the connector "
            "knows whose permissions to mirror. It refuses to guess.",
            retryable=False,
        )


class SyncBusy(ConnectorError):
    def __init__(self, message: str = "a sync pass is already running") -> None:
        super().__init__(
            code="sync_busy",
            message=message,
            hint="Wait for the running pass or inspect cs_sync_status.",
            retryable=True,
        )


class CapabilityUnsupported(ConnectorError):
    def __init__(self, capability: str, message: str | None = None) -> None:
        super().__init__(
            code="capability_unsupported",
            message=message or f"{capability} is not available on this Content Server deployment",
            hint="The deployment does not expose this REST operation, or it is disabled "
            "(for example audit logging). See docs/live-instance-checklist.md.",
            retryable=False,
            details={"capability": capability},
        )


class ReadOnlyViolation(ConnectorError):
    def __init__(self, attempted: str) -> None:
        super().__init__(
            code="read_only_violation",
            message=f"this connector is read-only and refuses: {attempted}",
            hint="Write operations are deliberately out of scope for this connector.",
            retryable=False,
        )


def error_for_status(
    status: int,
    body: str,
    *,
    node_id: int | None = None,
    resource: str | None = None,
) -> ConnectorError:
    """Map an HTTP status to the connector's error type.

    The upstream body is included but trimmed: Content Server can return a full
    HTML error page for a bad path, and pasting that into an agent's context is
    noise.
    """
    trimmed = " ".join(body.split())[:400]
    if status == 404:
        return NotFound(node_id if node_id is not None else (resource or "unknown"))
    if status == 403:
        return UpstreamForbidden(f"Content Server returned 403: {trimmed}", node_id=node_id)
    if status == 401:
        return UpstreamAuthFailed(f"Content Server returned 401: {trimmed}")
    if status == 429:
        return RateLimited(None, message=f"Content Server returned 429: {trimmed}")
    if status >= 500:
        return UpstreamUnavailable(
            f"Content Server returned {status}: {trimmed}", details={"status": status}
        )
    if status == 400:
        return ProtocolError(f"Content Server rejected the request (400): {trimmed}")
    return ConnectorError(
        code="upstream_error",
        message=f"Content Server returned {status}: {trimmed}",
        retryable=False,
        details={"status": status},
    )
