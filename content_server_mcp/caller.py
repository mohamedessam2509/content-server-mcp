"""Per-caller identity: an opt-in so a shared HTTP listener authorizes as the caller.

The default deployment of this connector is one process identity: one Content
Server credential, and in mirror mode one mirrored principal, for every session
the process serves. That is the right model for stdio, where the client that
launched the process is the only caller, and it is not a trust model for a
listener several callers can reach.

This module adds the one thing that makes a shared listener defensible: the
caller can hand the connector *its own* Content Server ticket, per request, and
every upstream call made while handling that request uses it. Content Server then
authorizes as the caller, and the connector holds no standing credential of its
own for that call.

Three rules make it safe rather than decorative:

* **Opt-in.** ``CSM_PER_CALLER_IDENTITY=true`` switches it on; the default stays
  the single-identity process with the CLI's existing binding guard.
* **No silent fallback.** When it is on and a request arrives without a ticket,
  the call is refused with ``caller_identity_required``. Falling back to the
  process credential would quietly restore the shared identity the operator
  turned this on to remove.
* **Per request, not per process.** The ticket lives in a context variable that
  the server sets from the request's own headers and resets when the request
  ends, so two concurrent callers cannot see each other's credential. It is also
  never refreshed or replaced: an invalid caller ticket is the caller's problem,
  and a 401 must not turn into a login as somebody else.

Mirror mode is refused with per-caller identity. A mirror evaluates the ACLs of
one named identity locally, which is a different model from "authorize as whoever
is calling", and mixing them would produce a gate that evaluates one identity
while the upstream call acts as another.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Any

from .config import Settings
from .errors import CallerIdentityRequired

logger = logging.getLogger(__name__)

# The ticket of the request being handled. ``None`` means "this request supplied
# no caller identity", which is refused rather than replaced by the process
# credential when per-caller identity is on.
_CALLER_TICKET: ContextVar[str | None] = ContextVar("csm_caller_ticket", default=None)


def current_caller_ticket() -> str | None:
    """The ticket the current request supplied, if any."""
    return _CALLER_TICKET.get()


@contextmanager
def caller_ticket(ticket: str | None) -> Iterator[None]:
    """Bind a caller ticket to the current context for the duration of a request."""
    token: Token[str | None] = _CALLER_TICKET.set(ticket)
    try:
        yield
    finally:
        _CALLER_TICKET.reset(token)


def caller_cache_namespace() -> str | None:
    """A stable, non-secret namespace for one caller's cached files.

    Renditions land on disk, and in per-caller mode two callers must not share the
    directory their downloads go to: a file one caller fetched for a node it may
    read would otherwise sit at a path the next caller's fetch overwrites or, worse,
    reuses. The namespace is a hash of the ticket, so it is stable for a session and
    reveals nothing about the ticket itself.
    """
    ticket = current_caller_ticket()
    if not ticket:
        return None
    return "caller-" + hashlib.sha256(ticket.encode("utf-8")).hexdigest()[:16]


def ticket_from_headers(headers: Mapping[str, str] | None, header_name: str) -> str | None:
    """Read the caller's ticket out of request headers, case-insensitively.

    HTTP header names are case-insensitive and ASGI passes them lowercased, while
    a reverse proxy in front of the connector may pass them through unchanged, so
    both spellings are looked for. An empty header counts as absent: a proxy that
    sets the header to "" must not become a credential.
    """
    if not headers:
        return None
    wanted = header_name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            candidate = (value or "").strip()
            return candidate or None
    return None


class CallerTicketAuth:
    """Auth provider that sends the current request's caller ticket.

    It implements the same three-method interface as the other providers so the
    transport does not need a special case, but two of the methods mean something
    different here:

    * ``invalidate()`` does nothing. The ticket belongs to the caller; the
      connector cannot renew it, and quietly authenticating some other way after a
      401 is exactly the fallback this mode exists to prevent.
    * ``describe()`` never carries the ticket itself, only whether this request
      supplied one.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.header_name = settings.ticket_header

    def headers(self) -> dict[str, str]:
        ticket = current_caller_ticket()
        if not ticket:
            raise CallerIdentityRequired(
                "per-caller identity is on and this request carried no Content Server ticket "
                f"in the {self.header_name} header",
                hint=(
                    f"Send the caller's own Content Server ticket as the {self.header_name} "
                    "header on every MCP request. The connector will not fall back to its own "
                    "credential: set CSM_PER_CALLER_IDENTITY=false if one shared identity is "
                    "what you want."
                ),
            )
        return {self.header_name: ticket}

    def invalidate(self) -> None:
        """No-op: the caller's ticket is not the connector's to refresh."""
        return

    def describe(self) -> dict[str, Any]:
        return {
            "mode": "caller_ticket",
            "header": self.header_name,
            "per_request": True,
            "supplied": bool(current_caller_ticket()),
        }


class CallerIdentityMiddleware:
    """Bind each inbound MCP request's ticket to the context the tool call runs in.

    Registered on the MCP server (``ServerMiddleware``), so it runs for every
    inbound request before the handler: ``initialize``, ``tools/call`` and
    notifications alike. The ticket is read from that request's own headers and
    reset afterwards, which is what keeps concurrent callers apart - the value is
    per request and per task, never process-wide state.
    """

    def __init__(self, header_name: str) -> None:
        self.header_name = header_name

    async def __call__(self, ctx: Any, call_next: Any) -> Any:
        headers: Mapping[str, str] | None = getattr(ctx, "headers", None)
        ticket = ticket_from_headers(headers, self.header_name)
        with caller_ticket(ticket):
            if ticket is None:
                logger.info(
                    "request %s carried no %s header; per-caller identity will refuse its "
                    "upstream calls",
                    getattr(ctx, "method", "unknown"),
                    self.header_name,
                )
            return await call_next(ctx)
