# Contributing

## Getting set up

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest -q
```

No Content Server is needed: the test suite starts the built-in simulator on an
ephemeral port.

## The checks CI runs

```bash
ruff check . && ruff format --check .
mypy
python -m pytest -q --cov=content_server_mcp --cov-fail-under=85
```

## Where things live

| Path | What belongs there |
| --- | --- |
| `content_server_mcp/transport.py` | retries, timeouts, byte caps, metrics. Nothing else may open a socket. |
| `content_server_mcp/client.py` | REST wire format and envelope normalisation. |
| `content_server_mcp/endpoints.py` | every REST path, once. |
| `content_server_mcp/permissions.py` | ACL evaluation. Keep it fail-closed. |
| `content_server_mcp/sync.py` | deltas, walks, tombstones. |
| `content_server_mcp/service.py` | tool operations; every node-touching method goes through `_gate`. |
| `content_server_mcp/server.py` | MCP tool and resource definitions only. |
| `content_server_mcp/simulator/` | the fake Content Server used by tests and demos. |

## Ground rules

1. **Every new tool goes through `ConnectorService._gate`** before it touches a
   node. A tool that reads metadata without the gate is a bug even if the tests
   pass in passthrough mode.
2. **No write operations.** If you need one, open an issue first: the authority
   model has to be designed, not bolted on.
3. **A tombstone needs a completed walk.** Deletion logic is the one place where
   a bug silently empties someone's repository.
4. **New behaviour gets a test against the simulator**, not a mock. If the
   simulator cannot express the case, extend the simulator.
5. **Errors are values at the MCP boundary** (`{"ok": false, "error": {...}}`)
   and exceptions inside the service. Keep that split.

## Adding an endpoint

Add the path to `endpoints.py`, a typed method to `ContentServerClient`, the
matching handler to the simulator, a test in `tests/test_client.py`, and a row in
the endpoint table in the README. Four places, on purpose: the README is the
contract a Content Server administrator reads to decide whether this will work
against their instance.
