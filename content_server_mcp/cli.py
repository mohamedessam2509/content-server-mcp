"""Command line entry points.

``serve`` is what an MCP client launches. The rest exist so the connector can be
operated without an agent: run a sync from cron, ask for health in a monitoring
probe (exit codes 0/1/2 for ok/degraded/down), or check a config before wiring
it into a client.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Any

from . import __version__
from .config import Settings, load_settings
from .errors import ConnectorError
from .service import ConnectorService


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stderr,
    )


def _settings(args: argparse.Namespace) -> Settings:
    return load_settings(config_file=getattr(args, "config", None))


def _emit(payload: Any) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))


# Bind addresses that only this machine can reach. Anything else is a listener
# other hosts can talk to, which this connector is not built to serve.
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", ""}

SHARED_HTTP_REFUSAL = (
    "refusing to serve MCP over HTTP on {host}: this connector acts as one process "
    "identity with no per-caller authentication or binding, so every caller would share "
    "that identity, its Content Server credential and - in mirror mode - the same "
    "mirrored principal. Bind 127.0.0.1 for a single local caller, or pass --allow-shared "
    "if you have put authenticated isolation in front of it and accept that the "
    "connector itself cannot tell callers apart."
)


def http_exposure_problem(
    transport: str, host: str, *, allow_shared: bool, per_caller_identity: bool = False
) -> str | None:
    """Why this HTTP binding must be refused, or ``None`` when it may serve.

    stdio is a private channel between one client and one process, which is the
    trust model this connector is written for. HTTP is not: a listener that other
    hosts can reach hands the same process identity to every caller, and there is
    no caller-to-Content-Server binding anywhere in the request path. So HTTP is
    allowed on loopback (one local caller, one operator) and refused elsewhere
    unless the operator says they have isolated it themselves - or unless
    per-caller identity is on, in which case each request carries the caller's own
    Content Server ticket and there is no shared identity left to hand out.
    """
    if transport == "stdio":
        return None
    if per_caller_identity:
        return None
    if allow_shared:
        return None
    if host in LOOPBACK_HOSTS:
        return None
    return SHARED_HTTP_REFUSAL.format(host=host)


def per_caller_from_env() -> bool:
    """The per-caller opt-in, read without validating the rest of the config.

    The binding guard has to run before config validation: refusing a shared
    listener is a decision about the binding, and an operator who got that wrong
    should hear about it whether or not the rest of their environment is complete.
    """
    raw = (os.environ.get("CSM_PER_CALLER_IDENTITY") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def cmd_serve(args: argparse.Namespace) -> int:
    problem = http_exposure_problem(
        args.transport,
        args.host,
        allow_shared=getattr(args, "allow_shared", False),
        per_caller_identity=per_caller_from_env(),
    )
    if problem is not None:
        print(problem, file=sys.stderr)
        return 2
    try:
        settings = _settings(args)
    except ConnectorError as exc:
        _emit({"ok": False, "error": exc.to_dict()})
        return 2
    _configure_logging(settings.log_level)
    from .server import build_server

    service = ConnectorService.from_settings(settings)
    server = build_server(service)
    transport = args.transport
    logger = logging.getLogger(__name__)
    logger.info(
        "starting MCP server over %s against %s (permission mode: %s, identity: %s)",
        transport,
        settings.base_url,
        settings.permission_mode,
        "per-caller" if settings.per_caller_identity else "process",
    )
    if transport != "stdio" and settings.per_caller_identity:
        logger.warning(
            "MCP over HTTP with per-caller identity: each request must carry its own "
            "Content Server ticket in the %s header. A request without one is refused "
            "with caller_identity_required; nothing falls back to the process account.",
            settings.ticket_header,
        )
    elif transport != "stdio":
        logger.warning(
            "MCP over HTTP: every session is served as the one configured identity "
            "(%s). There is no per-caller authentication, so anything that can reach "
            "%s:%s acts as that identity. Set CSM_PER_CALLER_IDENTITY=true to make each "
            "caller authorize as itself.",
            settings.identity.user or settings.username or "the configured account",
            args.host,
            args.port,
        )
    try:
        if transport == "streamable-http":
            server.run(
                transport,
                host=args.host,
                port=args.port,
                stateless_http=args.stateless_http,
            )
        else:
            server.run(transport)
    finally:
        service.close()
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    settings = _settings(args)
    _configure_logging(settings.log_level)
    service = ConnectorService.from_settings(settings)
    try:
        with service.operation():
            if getattr(args, "reconcile", False):
                # The recovery path for a root that cannot be trusted: walk the roots
                # again instead of advancing a cursor, and record that this was asked
                # for so it is visible in status and health.
                requested = service.sync.request_reconciliation(
                    reason="operator ran sync --reconcile"
                )
                result = service.sync_now(mode="full", max_seconds=args.max_seconds)
                result["reconciliation"] = requested
            else:
                result = service.sync_now(mode=args.mode, max_seconds=args.max_seconds)
        _emit(result)
        return 0 if result["pass"]["complete"] else 1
    except ConnectorError as exc:
        _emit({"ok": False, "error": exc.to_dict()})
        return 2
    finally:
        service.close()


def cmd_health(args: argparse.Namespace) -> int:
    settings = _settings(args)
    _configure_logging(settings.log_level)
    service = ConnectorService.from_settings(settings)
    try:
        # The CLI runs on the operator's own host, as the operator's identity: this is
        # where the full diagnostic report belongs. The MCP tool and resource expose
        # only the caller-facing verdict.
        with service.operation():
            report = service.health_check(deep=args.deep, operator=True)["health"]
        _emit(report)
        return int(report["exit_code"])
    finally:
        service.close()


def cmd_doctor(args: argparse.Namespace) -> int:
    """Validate configuration and connectivity without serving anything."""
    try:
        settings = _settings(args)
    except ConnectorError as exc:
        _emit({"ok": False, "error": exc.to_dict()})
        return 2
    _configure_logging(settings.log_level)
    report: dict[str, Any] = {"ok": True, "config": settings.redacted()}
    service = ConnectorService.from_settings(settings)
    try:
        try:
            report["upstream_identity"] = service.client.whoami()
        except ConnectorError as exc:
            report["ok"] = False
            report["whoami_error"] = exc.to_dict()
        report["sync"] = service.sync_status()["sync"]
        report["health"] = service.health_check(operator=True)["health"]["status"]
    finally:
        service.close()
    _emit(report)
    return 0 if report["ok"] else 1


def cmd_search(args: argparse.Namespace) -> int:
    settings = _settings(args)
    _configure_logging(settings.log_level)
    service = ConnectorService.from_settings(settings)
    try:
        with service.operation():
            if args.local:
                result = service.local_search(args.query, limit=args.limit, offset=args.offset)
            else:
                result = service.search(query=args.query, parent_id=args.parent, limit=args.limit)
        _emit(result)
        return 0
    except ConnectorError as exc:
        _emit({"ok": False, "error": exc.to_dict()})
        return 1
    finally:
        service.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="content-server-mcp",
        description="Read-only MCP connector for OpenText Content Server",
    )
    parser.add_argument("--version", action="version", version=f"content-server-mcp {__version__}")
    parser.add_argument("--config", help="Path to a TOML config file (environment wins)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    serve = subparsers.add_parser("serve", help="Run the MCP server")
    serve.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="MCP transport (stdio is what MCP clients launch)",
    )
    serve.add_argument("--host", default="127.0.0.1", help="bind address for HTTP transports")
    serve.add_argument("--port", type=int, default=8000, help="port for HTTP transports")
    serve.add_argument(
        "--stateless-http",
        action="store_true",
        help="disable HTTP session state for Streamable HTTP transport",
    )
    serve.add_argument(
        "--allow-shared",
        action="store_true",
        help="serve HTTP on a non-loopback address. The connector has no per-caller "
        "authentication: every caller becomes the one configured identity, so only pass "
        "this behind isolation you trust.",
    )
    serve.set_defaults(func=cmd_serve)

    sync = subparsers.add_parser("sync", help="Run one sync pass")
    sync.add_argument("--mode", choices=["incremental", "full"], default="incremental")
    sync.add_argument(
        "--reconcile",
        action="store_true",
        help="request a full walk of the sync roots and run it, instead of advancing a "
        "cursor; use it when cs_sync_status reports stalled_roots",
    )
    sync.add_argument("--max-seconds", type=float, default=120.0)
    sync.set_defaults(func=cmd_sync)

    health = subparsers.add_parser("health", help="Print a health report; exit code 0/1/2")
    health.add_argument("--deep", action="store_true", help="Add one extra upstream round trip")
    health.set_defaults(func=cmd_health)

    doctor = subparsers.add_parser("doctor", help="Validate config and connectivity")
    doctor.set_defaults(func=cmd_doctor)

    search = subparsers.add_parser("search", help="Search upstream or the mirror")
    search.add_argument("query")
    search.add_argument("--parent", type=int, default=None, help="Limit to a container node id")
    search.add_argument("--limit", type=int, default=10)
    search.add_argument(
        "--offset",
        type=int,
        default=0,
        help="Local search only: where to resume, from a previous answer's next_offset",
    )
    search.add_argument(
        "--local", action="store_true", help="Search the mirror instead of upstream"
    )
    search.set_defaults(func=cmd_search)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func: Any = args.func
    return int(func(args))


if __name__ == "__main__":
    sys.exit(main())
