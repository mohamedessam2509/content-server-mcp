"""A mirror database belongs to one deployment.

Its rows are one repository's metadata and one principal's cached ACLs, so opening
the same file for another server, root scope, mode or principal would answer
questions about one deployment from another deployment's data. The store is bound
on first open and refuses a file bound to something else.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from content_server_mcp.config import Settings
from content_server_mcp.errors import MirrorBindingMismatch
from content_server_mcp.service import ConnectorService

pytestmark = pytest.mark.sim


def _open(
    make_settings: Callable[..., Settings], base_url: str, db: Path, **overrides: str
) -> ConnectorService:
    return ConnectorService.from_settings(make_settings(base_url, CSM_DB_PATH=str(db), **overrides))


def test_a_mirror_bound_to_one_server_is_refused_for_another(
    sim: Any, sim_factory: Callable[..., Any], make_settings: Callable[..., Any], tmp_path: Path
) -> None:
    db = tmp_path / "shared.db"
    first = _open(make_settings, sim.base_url, db)
    first.sync.run(mode="full")
    assert first.store.binding()["server"].endswith("/otcs/cs.exe")
    first.close()

    other = sim_factory()
    with pytest.raises(MirrorBindingMismatch) as excinfo:
        _open(make_settings, other.base_url, db)
    assert "server" in str(excinfo.value)
    assert "CSM_DB_PATH" in (excinfo.value.hint or "")
    assert excinfo.value.details["differences"]["server"]["mirror"]


def test_a_mirror_bound_to_a_root_scope_is_refused_for_another_scope(
    sim: Any, make_settings: Callable[..., Any], tmp_path: Path
) -> None:
    db = tmp_path / "shared.db"
    first = _open(make_settings, sim.base_url, db)
    first.close()
    with pytest.raises(MirrorBindingMismatch) as excinfo:
        _open(make_settings, sim.base_url, db, CSM_SYNC_ROOTS="2000,2001")
    assert "roots" in str(excinfo.value)


def test_a_mirror_bound_to_a_mode_and_principal_is_refused_for_another(
    sim: Any, repository: Any, make_settings: Callable[..., Any], tmp_path: Path
) -> None:
    db = tmp_path / "shared.db"
    first = _open(make_settings, sim.base_url, db)
    first.close()

    with pytest.raises(MirrorBindingMismatch) as mode_error:
        _open(
            make_settings,
            sim.base_url,
            db,
            CSM_PERMISSION_MODE="mirror",
            CSM_IDENTITY_USER="alice",
            CSM_IDENTITY_ID=str(repository.member_id("alice")),
        )
    assert "permission_mode" in str(mode_error.value)

    with pytest.raises(MirrorBindingMismatch) as account_error:
        _open(make_settings, sim.base_url, db, CSM_USERNAME="bob")
    assert "account" in str(account_error.value)


def test_a_fresh_database_is_bound_on_first_open(
    sim: Any, make_settings: Callable[..., Any], tmp_path: Path
) -> None:
    db = tmp_path / "fresh.db"
    service = _open(make_settings, sim.base_url, db)
    try:
        binding = service.store.binding()
        assert binding["roots"] == [2000]
        assert binding["permission_mode"] == "passthrough"
        assert binding["account"] == "admin"
        assert binding["identity"] is None
    finally:
        service.close()


def test_reopening_the_same_deployment_is_accepted(
    sim: Any, make_settings: Callable[..., Any], tmp_path: Path
) -> None:
    db = tmp_path / "reused.db"
    for _ in range(2):
        service = _open(make_settings, sim.base_url, db)
        service.close()


def test_the_host_name_case_does_not_count_as_a_different_server(
    sim: Any, make_settings: Callable[..., Any], tmp_path: Path
) -> None:
    db = tmp_path / "cased.db"
    first = _open(make_settings, sim.base_url, db)
    first.close()
    upper = sim.base_url.replace("http://", "HTTP://")
    service = _open(make_settings, upper, db)
    service.close()
