"""Error taxonomy for the connector.

Every failure that can reach an MCP client carries a stable ``code`` so an agent
can branch on it instead of pattern matching on English. Errors are also the
place where "the connector refused" is kept distinct from "the server said no":
``PermissionDenied`` is ours, ``UpstreamForbidden`` is Content Server's.
"""

from __future__ import annotations

import json
import re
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


class InvalidRequest(ConnectorError):
    """A tool argument the connector will not act on.

    Distinct from a permission problem and from an upstream failure: the call was
    well-formed JSON but asked for something this connector does not do, such as an
    unknown sync mode or a duration that is negative, not a number, or beyond the
    bound. Answering it as a pass that then behaves surprisingly is worse than
    refusing it.
    """

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            code="invalid_request",
            message=message,
            hint=hint,
            retryable=False,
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
    """A node is gone, or something in the path said so.

    ``authoritative`` is the difference between the two. Content Server answers
    for itself with a JSON error body, so a 404 that carries one is the server
    saying the node is gone. A 404 with an HTML body, an empty body or no body at
    all is what a reverse proxy, a load balancer or a WAF in front of it returns
    for a path it does not route - the node may still be there. Only an
    authoritative 404 may be treated as a deletion.
    """

    def __init__(self, node_id: int | str, *, authoritative: bool = True) -> None:
        super().__init__(
            code="not_found",
            message=f"node {node_id} does not exist or is not visible to the acting identity",
            retryable=False,
            details={"node_id": node_id, "authoritative": authoritative},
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


class RedirectRefused(ConnectorError):
    """A redirect pointed somewhere the connector's credential does not belong.

    The credential is issued for one origin. Following a redirect to another
    host, another port, or from HTTPS to plain HTTP would hand it to whoever
    controls that destination, so the redirect is refused before the second
    request is made.
    """

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="redirect_refused",
            message=message,
            hint="Content Server answered with a redirect off the configured origin. "
            "Point CSM_BASE_URL at the host that actually serves the API, or fix the "
            "proxy rule that redirects it.",
            retryable=False,
            details=details or {},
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


class PermissionUnknown(PermissionDenied):
    """The connector could not establish the ACL, so "may not" is not the answer.

    A refresh that failed, a spent refresh budget, a cooldown that is still running
    and a mirrored ACL whose age cannot be established all leave the same state: the
    connector does not know what this identity may see. That is a different answer
    from a denial. A denial is a fact about the ACL; an unknown one is a fact about
    the connector, and a search that turned the second into "no rows" told the caller
    the repository was empty when it had not looked.

    It subclasses :class:`PermissionDenied` so a caller that only knows "closed" still
    sees a closed answer; the distinct code is what lets a result set refuse to be a
    partial one.
    """

    def __init__(self, message: str, node_id: int | None = None) -> None:
        ConnectorError.__init__(
            self,
            code="permission_unknown",
            message=message,
            hint="The connector could not establish this node's permissions, so it cannot "
            "say whether the acting identity may see it. This is not a denial. Retry "
            "when Content Server answers again, or ask the live tools (cs_search), which "
            "have Content Server filter as the caller.",
            retryable=True,
            details={"node_id": node_id} if node_id is not None else {},
        )


class CallerIdentityRequired(ConnectorError):
    """Per-caller identity is on and this request supplied no ticket.

    Refusing is the point: the alternative - answering with the process's own
    credential - is the shared identity that per-caller mode exists to remove.
    """

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(
            code="caller_identity_required",
            message=message,
            hint=hint
            or "Send the caller's Content Server ticket on each request, or turn "
            "CSM_PER_CALLER_IDENTITY off to serve one shared identity.",
            retryable=False,
        )


class MirrorBindingMismatch(ConnectorError):
    """The mirror database was opened for a different server, root scope or principal.

    A mirror carries ACLs and tombstones for one repository and one principal.
    Reusing that file against another server - or with another mirrored identity -
    would evaluate one deployment's cached grants for another, so the store
    refuses instead of opening it.
    """

    def __init__(self, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(
            code="mirror_binding_mismatch",
            message=message,
            hint="Point CSM_DB_PATH at a new file (or delete the old one) so this "
            "deployment gets a mirror of its own.",
            retryable=False,
            details=details or {},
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


class VersionHistoryIncomplete(ConnectorError):
    """A version listing stopped before the end, so "latest" cannot be established.

    A partial history is still useful - it names versions the caller can ask for -
    but its last entry is not the newest version, and treating it as one fetches an
    old document version and reports it as current.
    """

    def __init__(self, message: str, node_id: int | None = None) -> None:
        super().__init__(
            code="version_history_incomplete",
            message=message,
            hint="Pass an explicit `version` to cs_list_renditions / cs_fetch_rendition, or "
            "read the history page by page; the connector will not guess which version is "
            "current from a partial listing.",
            retryable=False,
            details={"node_id": node_id} if node_id is not None else {},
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


def _authoritative_404(body: str, node_id: int | None = None) -> bool:
    """Whether a 404 is Content Server's own, node-specific "this node is gone".

    A tombstone is a claim that a document was deleted, and an agent has no way to
    check it. So the bar is not "the body is JSON" - a proxy, a gateway or a WAF
    in front of the server happily answers ``{"error": "not found"}`` for a path it
    does not route - but that the answer is Content Server's error object *and*
    that it names this node:

    * a JSON object with an ``error`` object carrying a code or a message;
    * that object naming the node id (as ``node_id``/``id``, or in its message or
      detail text), so it is an answer about this node rather than about the
      deployment or the path.

    Everything else stays unverified, which leaves the mirror row alone and counts
    the check as unverified. An ambiguous 404 must never be able to delete a
    document that still exists; a deletion the connector cannot confirm is a stale
    row, which is a far smaller problem than a live document reported as gone.
    """
    text = (body or "").strip()
    if not text or node_id is None:
        return False
    try:
        payload = json.loads(text)
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    block = error if isinstance(error, dict) else None
    if block is None:
        return False
    if block.get("code") is None and not block.get("message"):
        return False
    for key in ("node_id", "id", "object_id"):
        if key in block and _as_int_ish(block[key]) == node_id:
            return True
    # "node 3004", "Node id: 3004", "object #3004" - a phrase that says the number
    # is this node. A bare number, or the id inside a path ("/nodes/3004"), is not
    # enough: a proxy echoing the request path names the node without knowing
    # anything about it.
    wanted = re.compile(rf"(?i)\b(?:node|object|item)\s*(?:id)?\s*[:#=]?\s*{node_id}(?![\d])")
    return any(isinstance(value, str) and wanted.search(value) for value in block.values())


def _as_int_ish(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    return None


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
        return NotFound(
            node_id if node_id is not None else (resource or "unknown"),
            authoritative=_authoritative_404(body, node_id),
        )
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
