"""End-to-end over stdio: the way a real MCP client launches this server.

Nothing here touches the Python API. The test starts the installed console
script the way an MCP client would, speaks JSON-RPC on stdin/stdout, and checks
that a tool call comes back with real repository data. If this passes, a client
config with the same environment block works.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
from typing import Any

import pytest

from content_server_mcp.simulator import PASSWORD, SimulatorServer

pytestmark = [pytest.mark.sim, pytest.mark.slow]

PROTOCOL_VERSION = "2025-06-18"


class StdioClient:
    def __init__(self, env: dict[str, str]) -> None:
        self.process = subprocess.Popen(
            [sys.executable, "-m", "content_server_mcp.cli", "serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            bufsize=1,
        )
        self._next_id = 0

    def send(
        self, method: str, params: dict[str, Any] | None = None, *, notify: bool = False
    ) -> int | None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if not notify:
            self._next_id += 1
            payload["id"] = self._next_id
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        return None if notify else self._next_id

    def read_response(self, request_id: int, timeout: float = 20.0) -> dict[str, Any]:
        assert self.process.stdout is not None
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready, _, _ = select.select([self.process.stdout], [], [], 0.2)
            if not ready:
                continue
            line = self.process.stdout.readline()
            if not line:
                break
            message = json.loads(line)
            if message.get("id") == request_id:
                return message
        raise AssertionError(f"no response for request {request_id}")

    def close(self) -> None:
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self.process.kill()


@pytest.fixture
def stdio_env(sim: SimulatorServer, tmp_path: Any) -> dict[str, str]:
    return {
        **os.environ,
        "CSM_BASE_URL": sim.base_url,
        "CSM_USERNAME": "admin",
        "CSM_PASSWORD": PASSWORD,
        "CSM_DB_PATH": str(tmp_path / "mirror.db"),
        "CSM_SYNC_ROOTS": "2000",
        "CSM_LOG_LEVEL": "WARNING",
    }


def test_stdio_session_lists_tools_and_reads_a_node(stdio_env: dict[str, str]) -> None:
    client = StdioClient(stdio_env)
    try:
        init_id = client.send(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "1.0"},
            },
        )
        init = client.read_response(init_id)
        assert "result" in init, init
        assert init["result"]["serverInfo"]["name"] == "content-server"

        client.send("notifications/initialized", notify=True)

        list_id = client.send("tools/list")
        tools = client.read_response(list_id)["result"]["tools"]
        assert "cs_search" in {tool["name"] for tool in tools}

        call_id = client.send(
            "tools/call",
            {"name": "cs_search", "arguments": {"query": "retention", "limit": 3}},
        )
        result = client.read_response(call_id)["result"]
        payload = result.get("structuredContent") or json.loads(result["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["nodes"][0]["name"].startswith("Records Retention")
    finally:
        client.close()
