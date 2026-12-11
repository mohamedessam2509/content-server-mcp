"""Authentication strategies for Content Server and OTDS.

Content Server accepts four things in practice, and deployments differ, so all
four are supported explicitly rather than assumed:

* ``ticket``     - ``POST /api/v1/auth`` with username/password, then send the
                   returned ticket in the ``OTCSTicket`` header (default);
* ``basic``      - HTTP Basic on every request (some reverse proxies only allow
                   this);
* ``otds_ticket``- username/password against OTDS, ticket sent as
                   ``OTDSTicket``;
* ``bearer``     - an OAuth2 access token, either supplied directly or fetched
                   from OTDS with client credentials.

Tickets and tokens are held in memory only. Nothing is written to disk, and
``describe()`` returns whether a credential is present, never its value.
"""

from __future__ import annotations

import base64
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .endpoints import DEFAULT_ENDPOINTS, Endpoints
from .errors import (
    ConnectorError,
    ProtocolError,
    RateLimited,
    UpstreamAuthFailed,
    UpstreamUnavailable,
)
from .transport import Transport, basic_auth_header

logger = logging.getLogger(__name__)

# Refresh a ticket this many seconds before its nominal expiry.
EXPIRY_MARGIN_SECONDS = 60
# Content Server tickets are valid for the session; refresh conservatively.
DEFAULT_TICKET_TTL_SECONDS = 1800


@dataclass
class _Cached:
    value: str | None = None
    expires_at: float = 0.0

    def valid(self) -> bool:
        return bool(self.value) and time.monotonic() < self.expires_at


class TicketAuth:
    """Username/password exchanged for a Content Server ticket."""

    def __init__(
        self,
        transport: Transport,
        settings: Settings,
        endpoints: Endpoints = DEFAULT_ENDPOINTS,
    ) -> None:
        self._transport = transport
        self._settings = settings
        self._endpoints = endpoints
        self._cache = _Cached()
        self._lock = threading.Lock()

    def headers(self) -> dict[str, str]:
        with self._lock:
            if not self._cache.valid():
                self._cache = self._login()
            assert self._cache.value is not None
            return {self._settings.ticket_header: self._cache.value}

    def invalidate(self) -> None:
        with self._lock:
            self._cache = _Cached()

    def describe(self) -> dict[str, Any]:
        return {
            "mode": "ticket",
            "ticket_header": self._settings.ticket_header,
            "username": self._settings.username,
            "ticket_cached": self._cache.valid(),
        }

    def _login(self) -> _Cached:
        username = self._settings.username
        password = self._settings.password
        if not username or not password:
            raise UpstreamAuthFailed("ticket authentication requires a username and password")
        response = self._transport.post_form(
            self._endpoints.auth,
            {"username": username, "password": password},
            authenticated=False,
        )
        payload = response.json()
        ticket = None
        if isinstance(payload, dict):
            ticket = payload.get("ticket") or payload.get("OTCSTicket")
        if not ticket:
            raise ProtocolError(
                "auth response did not contain a ticket",
                details={
                    "keys": sorted(payload) if isinstance(payload, dict) else type(payload).__name__
                },
            )
        ttl = _ttl_from(response.headers, DEFAULT_TICKET_TTL_SECONDS)
        logger.info("obtained a Content Server ticket for %s (ttl %ss)", username, int(ttl))
        return _Cached(
            value=str(ticket), expires_at=time.monotonic() + max(ttl - EXPIRY_MARGIN_SECONDS, 30)
        )


class BasicAuth:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        if not (settings.username and settings.password):
            raise UpstreamAuthFailed("basic authentication requires a username and password")
        self._header = {"Authorization": basic_auth_header(settings.username, settings.password)}

    def headers(self) -> dict[str, str]:
        return dict(self._header)

    def invalidate(self) -> None:
        return None

    def describe(self) -> dict[str, Any]:
        return {"mode": "basic", "username": self._settings.username}


class OtdsTicketAuth:
    """Username/password exchanged for an OTDS ticket (``OTDSTicket`` header)."""

    def __init__(
        self,
        transport: Transport,
        settings: Settings,
        endpoints: Endpoints = DEFAULT_ENDPOINTS,
    ) -> None:
        self._transport = transport
        self._settings = settings
        self._endpoints = endpoints
        self._cache = _Cached()
        self._lock = threading.Lock()

    def headers(self) -> dict[str, str]:
        with self._lock:
            if not self._cache.valid():
                self._cache = self._login()
            assert self._cache.value is not None
            return {"OTDSTicket": self._cache.value}

    def invalidate(self) -> None:
        with self._lock:
            self._cache = _Cached()

    def describe(self) -> dict[str, Any]:
        return {
            "mode": "otds_ticket",
            "otds_url": self._settings.otds_url,
            "username": self._settings.username,
            "ticket_cached": self._cache.valid(),
        }

    def _login(self) -> _Cached:
        otds_url = (self._settings.otds_url or "").rstrip("/")
        if not otds_url:
            raise UpstreamAuthFailed("OTDS URL is not configured")
        payload = self._transport_json(
            f"{otds_url}{self._endpoints.otds_credentials}",
            {"user_name": self._settings.username, "password": self._settings.password},
            origin=otds_url,
        )
        ticket = payload.get("ticket")
        if not ticket:
            raise ProtocolError("OTDS credentials response did not contain a ticket")
        ttl = float(payload.get("ticket_lifetime") or DEFAULT_TICKET_TTL_SECONDS)
        return _Cached(
            value=str(ticket), expires_at=time.monotonic() + max(ttl - EXPIRY_MARGIN_SECONDS, 30)
        )

    def _transport_json(self, url: str, body: dict[str, Any], *, origin: str) -> dict[str, Any]:
        """POST JSON to an absolute OTDS URL through the shared transport."""
        import json
        import urllib.error

        data = json.dumps(body).encode()
        headers = {
            "Content-Type": "application/json;charset=utf-8",
            "Accept": "application/json",
            "User-Agent": self._settings.user_agent,
        }
        import urllib.request

        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            # Through the transport, so a redirect that would carry the
            # credential off the OTDS origin is refused instead of followed.
            with self._transport.open_absolute(request, allowed_origin=origin) as response:
                return dict(json.loads(response.read().decode()))
        except urllib.error.HTTPError as exc:
            raise _otds_error(exc.code, _error_body(exc), url) from exc
        except urllib.error.URLError as exc:
            raise UpstreamUnavailable(f"cannot reach OTDS at {url}: {exc.reason}") from exc


class BearerAuth:
    """Static bearer token, or OTDS client-credentials with refresh."""

    def __init__(
        self,
        transport: Transport,
        settings: Settings,
        endpoints: Endpoints = DEFAULT_ENDPOINTS,
    ) -> None:
        self._transport = transport
        self._settings = settings
        self._endpoints = endpoints
        self._cache = _Cached(
            value=settings.bearer_token, expires_at=float("inf") if settings.bearer_token else 0.0
        )
        self._lock = threading.Lock()

    def headers(self) -> dict[str, str]:
        with self._lock:
            if not self._cache.valid():
                self._cache = self._fetch_token()
            assert self._cache.value is not None
            return {"Authorization": f"Bearer {self._cache.value}"}

    def invalidate(self) -> None:
        with self._lock:
            if self._settings.bearer_token:
                # A static token cannot be refreshed; drop it so the next call
                # fails loudly instead of replaying a dead credential.
                self._cache = _Cached()
            else:
                self._cache = _Cached()

    def describe(self) -> dict[str, Any]:
        return {
            "mode": "bearer",
            "source": "static" if self._settings.bearer_token else "otds_client_credentials",
            "otds_url": self._settings.otds_url,
            "token_cached": self._cache.valid(),
        }

    def _fetch_token(self) -> _Cached:
        otds_url = (self._settings.otds_url or "").rstrip("/")
        client_id = self._settings.otds_client_id
        client_secret = self._settings.otds_client_secret
        if not (otds_url and client_id and client_secret):
            raise UpstreamAuthFailed(
                "bearer authentication has no token and no OTDS client credentials"
            )
        form = {
            "grant_type": "client_credentials",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
        }
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        import json
        import urllib.error
        import urllib.parse
        import urllib.request

        request = urllib.request.Request(
            f"{otds_url}{self._endpoints.otds_token}",
            data=urllib.parse.urlencode(form).encode(),
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": self._settings.user_agent,
            },
            method="POST",
        )
        try:
            with self._transport.open_absolute(request, allowed_origin=otds_url) as response:
                payload = json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            raise _otds_error(exc.code, _error_body(exc), otds_url) from exc
        except urllib.error.URLError as exc:
            raise UpstreamUnavailable(f"cannot reach OTDS: {exc.reason}") from exc
        token = payload.get("access_token")
        if not token:
            raise ProtocolError("OTDS token response did not contain access_token")
        expires_in = float(payload.get("expires_in") or 3600)
        return _Cached(
            value=str(token),
            expires_at=time.monotonic() + max(expires_in - EXPIRY_MARGIN_SECONDS, 30),
        )


def build_auth(
    transport: Transport, settings: Settings, endpoints: Endpoints = DEFAULT_ENDPOINTS
) -> Any:
    if settings.auth_mode == "ticket":
        return TicketAuth(transport, settings, endpoints)
    if settings.auth_mode == "basic":
        return BasicAuth(settings)
    if settings.auth_mode == "bearer":
        return BearerAuth(transport, settings, endpoints)
    if settings.auth_mode == "otds_ticket":
        return OtdsTicketAuth(transport, settings, endpoints)
    raise ConnectorError(code="config_error", message=f"unknown auth mode {settings.auth_mode!r}")


def _error_body(exc: Exception) -> str:
    """The body of an HTTPError, trimmed, for classification and for a log line."""
    reader = getattr(exc, "read", None)
    if reader is None:
        return ""
    try:
        body: str = reader().decode("utf-8", errors="replace")[:400]
    except Exception:  # pragma: no cover - defensive
        return ""
    return body


def _otds_error(status: int, body: str, url: str) -> ConnectorError:
    """Classify an OTDS HTTP failure.

    Every status used to become ``UpstreamAuthFailed``, so a 503 from OTDS - a
    temporary service error - was reported as "OTDS rejected the credentials". An
    operator then looks for a wrong password while a gateway restarts, and the health
    report's auth check says the credential is bad when the service is.

    Only 400/401/403 are about the credential; 429 and 5xx are the service, and the
    rest is an endpoint that did not answer as documented.
    """
    trimmed = " ".join(body.split())[:200]
    if status in (400, 401, 403):
        return UpstreamAuthFailed(f"OTDS rejected the credentials ({status}): {trimmed}")
    if status == 429:
        return RateLimited(None, message=f"OTDS rate limited the request ({status}): {trimmed}")
    if status >= 500:
        return UpstreamUnavailable(
            f"OTDS is unavailable ({status}): {trimmed}",
            details={"status": status, "url": url},
        )
    return ProtocolError(
        f"OTDS answered {status}: {trimmed}", details={"status": status, "url": url}
    )


def _ttl_from(headers: dict[str, str], default: float) -> float:
    raw = headers.get("x-otcsticket-expires") or headers.get("x-auth-expires")
    if raw and raw.isdigit():
        return float(raw)
    return default
