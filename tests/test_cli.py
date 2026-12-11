"""CLI: exit codes and JSON output, the way a monitoring probe would use them."""

from __future__ import annotations

import json
from typing import Any

import pytest

from content_server_mcp.cli import main
from content_server_mcp.simulator import SimulatorServer

pytestmark = pytest.mark.sim


def set_env(monkeypatch: pytest.MonkeyPatch, base_url: str, db_path: str, **overrides: str) -> None:
    from tests.conftest import env_for

    for key, value in env_for(base_url, db_path, **overrides).items():
        monkeypatch.setenv(key, value)


def test_health_exit_code_is_degraded_before_the_first_sync(
    sim: SimulatorServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    set_env(monkeypatch, sim.base_url, str(tmp_path / "mirror.db"))
    code = main(["health"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 1
    assert payload["status"] == "degraded"


def test_health_is_ok_after_a_sync(
    sim: SimulatorServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    set_env(monkeypatch, sim.base_url, str(tmp_path / "mirror.db"))
    assert main(["sync", "--mode", "full"]) == 0
    capsys.readouterr()
    assert main(["health"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"


def test_health_is_down_when_upstream_is_unreachable(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Any
) -> None:
    set_env(
        monkeypatch,
        "http://127.0.0.1:9/otcs/cs.exe",
        str(tmp_path / "mirror.db"),
        CSM_MAX_RETRIES="0",
    )
    code = main(["health"])
    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["status"] == "down"


def test_sync_reports_completion(
    sim: SimulatorServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    set_env(monkeypatch, sim.base_url, str(tmp_path / "mirror.db"))
    assert main(["sync", "--mode", "full"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["pass"]["complete"] is True
    assert payload["pass"]["scanned"] > 0


def test_doctor_validates_and_prints_redacted_config(
    sim: SimulatorServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    set_env(monkeypatch, sim.base_url, str(tmp_path / "mirror.db"), CSM_PASSWORD="sim-password")
    assert main(["doctor"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["config"]["password"] == "<set>"
    assert "sim-password" not in json.dumps(payload)
    assert payload["upstream_identity"]["user"] == "admin"


def test_doctor_fails_on_bad_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["doctor"]) in {1, 2}
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False


def test_search_command(
    sim: SimulatorServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    set_env(monkeypatch, sim.base_url, str(tmp_path / "mirror.db"))
    assert main(["search", "policy", "--limit", "3"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["nodes"]


def test_local_search_command_after_sync(
    sim: SimulatorServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Any,
) -> None:
    set_env(monkeypatch, sim.base_url, str(tmp_path / "mirror.db"))
    main(["sync", "--mode", "full"])
    capsys.readouterr()
    assert main(["search", "retention", "--local"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["source"] == "mirror"


def test_version_flag(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0
    assert "content-server-mcp" in capsys.readouterr().out


def test_unknown_command_exits_nonzero() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["frobnicate"])
    assert excinfo.value.code != 0
