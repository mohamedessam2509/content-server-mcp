"""HTTP transport: retries, timeouts, backoff, byte caps and metrics.

This is the only module that knows about sockets. It exists so the rest of the
connector can stay declarative about *what* to ask Content Server, while the
unpleasant parts - 429 with ``Retry-After``, transient 503s, slow nodes, a
``Content-Length`` that lies - are handled in one place and tested in one place.

Two rules are enforced here rather than trusted to callers:

* secrets never reach a log line: only method, path and status are logged;
* a rendition download never exceeds ``rendition_max_bytes``, even if the server
  does not send a content length.
"""

from __future__ import annotations

import base64
import json
import logging
import random
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import Settings
from .errors import (
    ConnectorError,
    RateLimited,
    RedirectRefused,
    UpstreamTimeout,
    UpstreamUnavailable,
    error_for_status,
)

logger = logging.getLogger(__name__)

Sleeper = Callable[[float], None]

# scheme, host, port. The one origin this transport will ever send a credential to.
Origin = tuple[str, str, int]


def origin_of(url: str) -> Origin:
    """The ``(scheme, host, port)`` a URL points at, with the default port filled in."""
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80
    return (scheme, host, port)


def check_redirect(origin: Origin, new_url: str) -> None:
    """Refuse a redirect that would carry the credential off its origin.

    Two cases matter and both are refused:

    * a different host or port - the credential belongs to one server, and a
      redirect to another one is how a credential leaves;
    * a different scheme - an HTTPS-to-HTTP redirect would replay the credential
      in clear text over the wire, which is worse than sending it to a stranger.
    """
    target = origin_of(new_url)
    if target == origin:
        return
    scheme, host, port = origin
    target_scheme, target_host, target_port = target
    if target_scheme != scheme:
        raise RedirectRefused(
            f"refusing a redirect from {scheme}://{host}:{port} to "
            f"{target_scheme}://{target_host}:{target_port}",
            details={"from": f"{scheme}://{host}:{port}", "to": new_url},
        )
    raise RedirectRefused(
        f"refusing a redirect from {scheme}://{host}:{port} to a different host "
        f"({target_host}:{target_port})",
        details={"from": f"{scheme}://{host}:{port}", "to": new_url},
    )


class OriginBoundRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib's redirect handler, with the destination origin pinned."""

    def __init__(self, origin: Origin) -> None:
        super().__init__()
        self.origin = origin

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        check_redirect(self.origin, newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_opener(
    origin: Origin | None, context: ssl.SSLContext | None = None
) -> urllib.request.OpenerDirector:
    """An opener that follows redirects only inside ``origin``.

    ``urllib``'s default opener follows a redirect anywhere and re-sends the
    headers it was given, which for this connector includes a ticket or a bearer
    token. Passing ``None`` for the origin keeps that default for callers that
    have no credential to protect.
    """
    handlers: list[Any] = []
    if origin is not None:
        handlers.append(OriginBoundRedirectHandler(origin))
    handlers.append(urllib.request.HTTPSHandler(context=context))
    handlers.append(urllib.request.HTTPHandler())
    return urllib.request.build_opener(*handlers)


class AuthProvider(Protocol):
    """Supplies request headers for the acting identity."""

    def headers(self) -> dict[str, str]: ...

    def invalidate(self) -> None: ...

    def describe(self) -> dict[str, Any]: ...


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    url: str
    elapsed_ms: float

    def json(self) -> Any:
        try:
            return json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            from .errors import ProtocolError

            raise ProtocolError(
                "Content Server returned a body that is not JSON",
                details={"url": self.url, "status": self.status, "bytes": len(self.body)},
            ) from exc


@dataclass
class Metrics:
    """Counters for the health endpoint. Cheap, bounded, no per-request rows."""

    requests: int = 0
    retries: int = 0
    failures: int = 0
    auth_refreshes: int = 0
    status_counts: dict[int, int] = field(default_factory=dict)
    _latencies: deque[float] = field(default_factory=lambda: deque(maxlen=200))
    last_error: str | None = None
    last_error_at: str | None = None

    def record(self, status: int, elapsed_ms: float) -> None:
        self.requests += 1
        self.status_counts[status] = self.status_counts.get(status, 0) + 1
        self._latencies.append(elapsed_ms)
        if status >= 400:
            self.failures += 1

    def record_error(self, message: str, at: str) -> None:
        self.last_error = message
        self.last_error_at = at

    def snapshot(self) -> dict[str, Any]:
        latencies = list(self._latencies)
        ordered = sorted(latencies)
        p50 = ordered[len(ordered) // 2] if ordered else None
        p95 = (
            ordered[int(len(ordered) * 0.95) - 1]
            if len(ordered) > 1
            else (ordered[0] if ordered else None)
        )
        return {
            "requests": self.requests,
            "retries": self.retries,
            "failures": self.failures,
            "auth_refreshes": self.auth_refreshes,
            "status_counts": {str(k): v for k, v in sorted(self.status_counts.items())},
            "latency_ms": {
                "last": round(latencies[-1], 1) if latencies else None,
                "p50": round(p50, 1) if p50 is not None else None,
                "p95": round(p95, 1) if p95 is not None else None,
                "samples": len(latencies),
            },
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
        }


class Transport:
    """urllib-based JSON transport with bounded retries."""

    def __init__(
        self,
        settings: Settings,
        *,
        auth: AuthProvider | None = None,
        sleeper: Sleeper = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.auth = auth
        self.metrics = Metrics()
        self._sleep = sleeper
        self._rng = rng or random.Random()
        self._ssl_context = self._build_ssl_context()
        self.origin = origin_of(settings.base_url)
        self._opener = build_opener(self.origin, self._ssl_context)

    # ---- setup --------------------------------------------------------

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        if not self.settings.base_url.startswith("https://"):
            return None
        if not self.settings.verify_tls:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            logger.warning("TLS verification is disabled (CSM_VERIFY_TLS=false)")
            return context
        if self.settings.ca_bundle:
            return ssl.create_default_context(cafile=self.settings.ca_bundle)
        return ssl.create_default_context()

    # ---- public API ---------------------------------------------------

    def get(
        self,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        authenticated: bool = True,
        node_id: int | None = None,
    ) -> Response:
        """GET a path. ``node_id`` names the node the path is about, when it is.

        It is used only to classify a 404: a tombstone may only be written from a
        deletion answer that names this node, and the transport is the only place
        that sees the error body.
        """
        return self.request(
            "GET", path, params=params, authenticated=authenticated, node_id=node_id
        )

    def post_form(
        self,
        path: str,
        form: Mapping[str, str | Sequence[str]],
        *,
        params: list[tuple[str, str]] | None = None,
        authenticated: bool = True,
    ) -> Response:
        return self.request(
            "POST",
            path,
            params=params,
            form=form,
            authenticated=authenticated,
            content_type="application/x-www-form-urlencoded",
        )

    def get_stream(
        self,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        max_bytes: int,
    ) -> Response:
        """Download a body with a hard byte cap.

        ``Response.body`` holds the bytes when the payload fits; callers that
        want a file should use :meth:`download_to`, which streams to disk.
        """
        return self.request("GET", path, params=params, max_bytes=max_bytes)

    def download_to(
        self,
        path: str,
        destination: str,
        *,
        params: list[tuple[str, str]] | None = None,
        max_bytes: int,
    ) -> Response:
        return self.request("GET", path, params=params, max_bytes=max_bytes, stream_to=destination)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        form: Mapping[str, str | Sequence[str]] | None = None,
        authenticated: bool = True,
        content_type: str | None = None,
        max_bytes: int | None = None,
        stream_to: str | None = None,
        node_id: int | None = None,
    ) -> Response:
        url = self._url(path, params)
        attempts = self.settings.max_retries + 1
        last_error: ConnectorError | None = None
        refreshed = False

        for attempt in range(attempts):
            headers = {"Accept": "application/json", "User-Agent": self.settings.user_agent}
            if content_type:
                headers["Content-Type"] = content_type
            if authenticated:
                if self.auth is None:
                    from .errors import ConfigError

                    raise ConfigError("no auth provider is configured")
                headers.update(self.auth.headers())

            body: bytes | None = None
            if form is not None:
                body = urllib.parse.urlencode(dict(form), doseq=True).encode("utf-8")

            started = time.monotonic()
            try:
                response = self._once(
                    method, url, headers, body, max_bytes=max_bytes, stream_to=stream_to
                )
            except urllib.error.HTTPError as exc:
                elapsed = (time.monotonic() - started) * 1000
                self.metrics.record(exc.code, elapsed)
                error_body = self._read_error_body(exc)
                if exc.code == 401 and authenticated and self.auth is not None and not refreshed:
                    # One re-authentication per call: an expired ticket is the
                    # normal case, a wrong password must not loop.
                    refreshed = True
                    self.auth.invalidate()
                    self.metrics.auth_refreshes += 1
                    logger.info("re-authenticating after 401 on %s", path)
                    continue
                if exc.code == 429:
                    retry_after = self._retry_after(exc.headers.get("Retry-After"))
                    last_error = RateLimited(retry_after, message=f"429 on {path}")
                    if attempt + 1 < attempts:
                        self._backoff(attempt, retry_after)
                        continue
                    raise last_error from exc
                if exc.code >= 500 and attempt + 1 < attempts:
                    last_error = error_for_status(
                        exc.code, error_body, resource=path, node_id=node_id
                    )
                    self._backoff(attempt, self._retry_after(exc.headers.get("Retry-After")))
                    continue
                raise error_for_status(
                    exc.code, error_body, resource=path, node_id=node_id
                ) from exc
            except TimeoutError as exc:
                elapsed = (time.monotonic() - started) * 1000
                self.metrics.record(0, elapsed)
                last_error = UpstreamTimeout(f"request to {path} timed out")
                if attempt + 1 < attempts:
                    self._backoff(attempt, None)
                    continue
                raise last_error from exc
            except urllib.error.URLError as exc:
                elapsed = (time.monotonic() - started) * 1000
                self.metrics.record(0, elapsed)
                reason = str(exc.reason)
                last_error = UpstreamUnavailable(f"cannot reach {url}: {reason}")
                if attempt + 1 < attempts:
                    self._backoff(attempt, None)
                    continue
                raise last_error from exc

            elapsed = (time.monotonic() - started) * 1000
            self.metrics.record(response.status, elapsed)
            return response

        raise last_error or UpstreamUnavailable(f"request to {path} failed")

    # ---- internals ----------------------------------------------------

    def open_absolute(self, request: urllib.request.Request, *, allowed_origin: str) -> Any:
        """Open an absolute URL (OTDS lives on its own origin) with redirects pinned.

        OTDS is a different server from Content Server, so it gets its own origin
        rather than the transport's: a credential is still only ever sent to the
        host it was configured for, and a redirect anywhere else is refused.
        """
        opener = build_opener(origin_of(allowed_origin), self._ssl_context)
        return opener.open(request, timeout=self.settings.timeout_seconds)

    def _url(self, path: str, params: list[tuple[str, str]] | None) -> str:
        url = f"{self.settings.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
        return url

    def _once(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        *,
        max_bytes: int | None,
        stream_to: str | None,
    ) -> Response:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        started = time.monotonic()
        try:
            raw = self._opener.open(request, timeout=self.settings.timeout_seconds)
        except urllib.error.HTTPError:
            raise

        with raw:
            status = raw.status
            response_headers = {key.lower(): value for key, value in raw.headers.items()}
            declared = response_headers.get("content-length")
            if (
                max_bytes is not None
                and declared
                and declared.isdigit()
                and int(declared) > max_bytes
            ):
                from .errors import CapabilityUnsupported

                raise CapabilityUnsupported(
                    "rendition",
                    f"rendition is {int(declared)} bytes, above the {max_bytes} byte limit",
                )
            if stream_to is not None:
                written = 0
                with open(stream_to, "wb") as handle:  # noqa: PTH123 - explicit path from caller
                    while True:
                        chunk = raw.read(65536)
                        if not chunk:
                            break
                        written += len(chunk)
                        if max_bytes is not None and written > max_bytes:
                            handle.close()
                            from pathlib import Path

                            Path(stream_to).unlink(missing_ok=True)
                            from .errors import CapabilityUnsupported

                            raise CapabilityUnsupported(
                                "rendition",
                                f"rendition exceeded the {max_bytes} byte limit mid-stream",
                            )
                        handle.write(chunk)
                payload = b""
            else:
                payload = raw.read() if max_bytes is None else raw.read(max_bytes + 1)
                if max_bytes is not None and len(payload) > max_bytes:
                    from .errors import CapabilityUnsupported

                    raise CapabilityUnsupported(
                        "rendition", f"response exceeded the {max_bytes} byte limit"
                    )
            elapsed = (time.monotonic() - started) * 1000
            return Response(
                status=status,
                headers=response_headers,
                body=payload,
                url=url,
                elapsed_ms=elapsed,
            )

    @staticmethod
    def _read_error_body(exc: urllib.error.HTTPError) -> str:
        try:
            return exc.read().decode("utf-8", errors="replace")
        except Exception:  # pragma: no cover - defensive
            return ""

    @staticmethod
    def _retry_after(raw: str | None) -> float | None:
        if not raw:
            return None
        raw = raw.strip()
        try:
            return max(0.0, float(raw))
        except ValueError:
            return None

    def _backoff(self, attempt: int, retry_after: float | None) -> None:
        self.metrics.retries += 1
        if retry_after is not None:
            delay = min(retry_after, self.settings.backoff_max_seconds)
        else:
            base = self.settings.backoff_base_seconds * (2**attempt)
            jitter = self._rng.uniform(0, self.settings.backoff_base_seconds)
            delay = min(base + jitter, self.settings.backoff_max_seconds)
        logger.debug("backing off %.2fs after attempt %d", delay, attempt + 1)
        self._sleep(delay)


def basic_auth_header(username: str, password: str) -> str:
    token = base64.b64encode(f"{username}:{password}".encode()).decode()
    return f"Basic {token}"
