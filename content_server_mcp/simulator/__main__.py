"""Run the simulator: ``python -m content_server_mcp.simulator``.

Prints the base URL and the seeded credentials so a developer can point the
connector at it immediately.
"""

from __future__ import annotations

import argparse
import sys
import time

from .seed import PASSWORD, build_repository
from .server import Faults, SimulatorServer


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the built-in Content Server simulator")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument(
        "--context-path",
        default="/otcs/cs.exe",
        help="Path prefix the connector should treat as the base URL",
    )
    parser.add_argument(
        "--rate-limit-every",
        type=int,
        default=0,
        help="Return 429 on every Nth request (0 disables)",
    )
    parser.add_argument(
        "--unavailable-every",
        type=int,
        default=0,
        help="Return 503 on every Nth request (0 disables)",
    )
    parser.add_argument("--latency-ms", type=int, default=0)
    parser.add_argument("--audit-disabled", action="store_true", help="Make /audit return 404")
    args = parser.parse_args(argv)

    repository = build_repository()
    server = SimulatorServer(
        repository,
        host=args.host,
        port=args.port,
        context_path=args.context_path,
        faults=Faults(
            rate_limit_every=args.rate_limit_every,
            unavailable_every=args.unavailable_every,
            latency_ms=args.latency_ms,
            audit_disabled=args.audit_disabled,
        ),
    )
    print(f"simulator listening on {server.base_url}")
    print(f"users: admin, alice, bob, carol (password: {PASSWORD})")
    print("nodes: 2000 Enterprise, 2001 Policies, 2002 Contracts, 2003 Engineering, 2004 HR")
    server.start()
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("stopping")
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
