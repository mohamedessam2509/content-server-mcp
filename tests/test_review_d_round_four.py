"""Round four: the four findings from the third verification pass.

Each test pins one defect: a resumed delta moving the cursor past the interval it
never read, a continuation claiming roots and deletion checks it did not finish, a
``permission_unknown`` that named the objects it could not authorize, and a deep
health check that called an incomplete version history healthy.
"""

from __future__ import annotations

import dataclasses
import importlib
from datetime import datetime, timedelta
from typing import Any

import pytest

sync_module = importlib.import_module("content_server_mcp.sync")

pytestmark = pytest.mark.sim


def _shifting_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """A ``utc_now`` that can be pushed forward, so two passes cannot share a stamp."""
    offset: dict[str, float] = {"seconds": 0.0}
    real = sync_module.utc_now

    def shifted() -> str:
        moment = datetime.fromisoformat(real()) + timedelta(seconds=offset["seconds"])
        return moment.isoformat(timespec="seconds")

    monkeypatch.setattr(sync_module, "utc_now", shifted)
    return offset


# --- N06: the cursor is the window that finished, not the run that finished it --


def test_a_resumed_delta_moves_the_cursor_to_the_window_it_finished(
    service: Any, repository: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Advancing to the new pass's start skipped everything between the two windows."""
    offset = _shifting_clock(monkeypatch)
    service.sync.run(mode="full")
    for node_id in (3001, 3002, 3003, 3004):
        repository.touch(node_id)

    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=1, sync_page_size=1
    )
    first = service.sync.run(mode="incremental")
    assert first.complete is False
    continuation = service.sync.continuation()
    assert continuation is not None and continuation["kind"] == "delta"
    window_until = continuation["window"]["until"]

    # The next pass starts an hour later, and resumes the older window. The cursor
    # belongs to the window that finished, so the hour in between stays unread rather
    # than being declared done.
    offset["seconds"] = 3600
    service.sync.settings = dataclasses.replace(
        service.sync.settings, sync_max_pages_per_pass=500, sync_page_size=100
    )
    resumed = service.sync.run(mode="incremental")
    assert resumed.complete is True
    assert resumed.started_at != window_until
    assert service.store.get_state("search_cursor") == window_until
