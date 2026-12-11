"""Authentication strategies, including the OTDS flows.

The OTDS tests run against a tiny fake directory service rather than the
Content Server simulator, because OTDS is a different host with a different
protocol - which is exactly the part that is easy to get wrong.
"""

from __future__ import annotations

import base64
import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from content_server_mcp.auth import BasicAuth, BearerAuth, OtdsTicketAuth, TicketAuth, build_auth
from content_server_mcp.client import ContentServerClient
from content_server_mcp.config import Settings
from content_server_mcp.errors import ProtocolError, UpstreamAuthFailed
from content_server_mcp.simulator import PASSWORD, SimulatorServer
from content_server_mcp.transport import Transport


class FakeOtds:
    """Minimal OTDS: credential tickets and client-credentials tokens."""

    def __init__(
        self, *, ticket: str = "otds-ticket-1", access_token: str = "bearer-token-1"
    ) -> None:
        self.ticket = ticket
        self.access_token = access_token
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return None

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length).decode()
                outer.requests.append(
                    {"path": self.path, "body": body, "auth": self.headers.get("Authorization")}
                )
                if self.path.endswith("/otdsws/v1/authentication/credentials"):
                    payload = json.loads(body)
                    if payload.get("password") != PASSWORD:
                        self._json({"error": "invalid"}, 401)
                        return
                    self._json({"ticket": outer.ticket, "ticket_lifetime": 3600})
                    return
                if self.path.endswith("/otdsws/oauth2/token"):
                    self._json({"access_token": outer.access_token, "expires_in": 3600})
                    return
                self._json({"error": "not found"}, 404)

            def _json(self, payload: dict[str, Any], status: int = 200) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def __enter__(self) -> FakeOtds:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def transport_for(settings: Settings) -> Transport:
    transport = Transport(settings, sleeper=lambda _: None)
    transport.auth = build_auth(transport, settings)
    return transport


# ---- ticket ---------------------------------------------------------------


def test_ticket_is_cached_across_calls(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    transport = transport_for(make_settings(sim.base_url))
    transport.get("/api/v2/nodes/3001")
    after_first = transport.metrics.requests
    transport.get("/api/v2/nodes/3001")
    assert transport.metrics.requests == after_first + 1  # no second /auth


def test_invalidate_forces_a_new_ticket(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    transport = transport_for(make_settings(sim.base_url))
    transport.get("/api/v2/nodes/3001")
    assert transport.auth is not None
    transport.auth.invalidate()
    assert transport.auth.describe()["ticket_cached"] is False
    transport.get("/api/v2/nodes/3001")
    assert transport.auth.describe()["ticket_cached"] is True


def test_wrong_password_is_an_auth_error(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    transport = transport_for(make_settings(sim.base_url, CSM_PASSWORD="nope"))
    with pytest.raises(UpstreamAuthFailed):
        transport.get("/api/v2/nodes/3001")


def test_auth_response_without_a_ticket_is_a_protocol_error(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    settings = make_settings(sim.base_url)
    transport = Transport(settings, sleeper=lambda _: None)

    class NoTicket(TicketAuth):
        def _login(self) -> Any:  # type: ignore[override]
            raise ProtocolError("auth response did not contain a ticket")

    transport.auth = NoTicket(transport, settings)
    with pytest.raises(ProtocolError):
        transport.get("/api/v2/nodes/3001")


def test_ticket_auth_requires_credentials(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    settings = make_settings(sim.base_url)
    transport = Transport(settings, sleeper=lambda _: None)
    bare = settings.with_overrides(username=None, password=None)
    with pytest.raises(UpstreamAuthFailed):
        TicketAuth(transport, bare).headers()


# ---- basic ----------------------------------------------------------------


def test_basic_auth_header_is_well_formed(make_settings: Callable[..., Any]) -> None:
    settings = make_settings("http://127.0.0.1:1/otcs/cs.exe")
    auth = BasicAuth(settings)
    header = auth.headers()["Authorization"]
    assert header.startswith("Basic ")
    decoded = base64.b64decode(header.split(" ", 1)[1]).decode()
    assert decoded == f"admin:{PASSWORD}"
    assert auth.describe()["mode"] == "basic"
    auth.invalidate()  # no-op, must not raise
    assert auth.headers()["Authorization"] == header


def test_basic_auth_requires_credentials(make_settings: Callable[..., Any]) -> None:
    settings = make_settings("http://127.0.0.1:1/otcs/cs.exe")
    with pytest.raises(UpstreamAuthFailed):
        BasicAuth(settings.with_overrides(password=None))


# ---- bearer ---------------------------------------------------------------


def test_static_bearer_token_is_used(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    sim.repository.tickets["static-token"] = "admin"
    settings = make_settings(sim.base_url, CSM_AUTH_MODE="bearer", CSM_BEARER_TOKEN="static-token")
    transport = transport_for(settings)
    response = transport.get("/api/v2/nodes/3001")
    assert response.status == 200
    assert transport.auth is not None
    assert transport.auth.describe()["source"] == "static"


def test_client_credentials_token_is_fetched_from_otds(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    with FakeOtds(access_token="otds-access") as otds:
        sim.repository.tickets["otds-access"] = "admin"
        settings = make_settings(
            sim.base_url,
            CSM_AUTH_MODE="bearer",
            CSM_OTDS_URL=otds.url,
            CSM_OTDS_CLIENT_ID="client",
            CSM_OTDS_CLIENT_SECRET="shh",
        )
        transport = transport_for(settings)
        client = ContentServerClient(settings, transport)
        assert client.get_node(3001).id == 3001
        assert otds.requests[0]["path"].endswith("/otdsws/oauth2/token")
        assert otds.requests[0]["auth"].startswith("Basic ")


def test_client_credentials_without_configuration_fails(make_settings: Callable[..., Any]) -> None:
    settings = make_settings("http://127.0.0.1:1/otcs/cs.exe")
    transport = Transport(settings, sleeper=lambda _: None)
    auth = BearerAuth(transport, settings.with_overrides(bearer_token=None, otds_client_id=None))
    with pytest.raises(UpstreamAuthFailed):
        auth.headers()


# ---- OTDS ticket ----------------------------------------------------------


def test_otds_ticket_flow(sim: SimulatorServer, make_settings: Callable[..., Any]) -> None:
    with FakeOtds(ticket="otds-sso-ticket") as otds:
        sim.repository.tickets["otds-sso-ticket"] = "admin"
        settings = make_settings(
            sim.base_url,
            CSM_AUTH_MODE="otds_ticket",
            CSM_OTDS_URL=otds.url,
        )
        transport = transport_for(settings)
        client = ContentServerClient(settings, transport)
        assert client.get_node(3001).id == 3001
        assert otds.requests[0]["path"].endswith("/otdsws/v1/authentication/credentials")
        assert transport.auth is not None
        assert transport.auth.describe()["mode"] == "otds_ticket"


def test_otds_ticket_rejects_bad_credentials(
    sim: SimulatorServer, make_settings: Callable[..., Any]
) -> None:
    with FakeOtds() as otds:
        settings = make_settings(
            sim.base_url,
            CSM_AUTH_MODE="otds_ticket",
            CSM_OTDS_URL=otds.url,
            CSM_PASSWORD="wrong",
        )
        transport = transport_for(settings)
        with pytest.raises(UpstreamAuthFailed):
            transport.get("/api/v2/nodes/3001")


def test_otds_ticket_needs_a_url(make_settings: Callable[..., Any]) -> None:
    settings = make_settings("http://127.0.0.1:1/otcs/cs.exe")
    transport = Transport(settings, sleeper=lambda _: None)
    auth = OtdsTicketAuth(transport, settings.with_overrides(otds_url=None))
    with pytest.raises(UpstreamAuthFailed):
        auth.headers()
