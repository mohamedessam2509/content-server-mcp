"""Shared fixtures: a live simulator, settings factories and services."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from content_server_mcp.config import Settings
from content_server_mcp.service import ConnectorService
from content_server_mcp.simulator import (
    PASSWORD,
    Faults,
    Repository,
    SimulatorServer,
    build_repository,
)


@pytest.fixture
def repository() -> Repository:
    return build_repository()


@pytest.fixture
def sim(repository: Repository) -> SimulatorServer:
    server = SimulatorServer(repository, port=0).start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def sim_factory() -> Callable[..., SimulatorServer]:
    """Build extra simulators with custom faults inside one test."""
    started: list[SimulatorServer] = []

    def make(repository: Repository | None = None, **kwargs: Any) -> SimulatorServer:
        server = SimulatorServer(repository or build_repository(), port=0, **kwargs).start()
        started.append(server)
        return server

    yield make
    for server in started:
        server.stop()


@pytest.fixture
def make_settings(tmp_path: Any) -> Callable[..., Settings]:
    def make(base_url: str, **overrides: str) -> Settings:
        env = {
            "CSM_BASE_URL": base_url,
            "CSM_AUTH_MODE": "ticket",
            "CSM_USERNAME": "admin",
            "CSM_PASSWORD": PASSWORD,
            "CSM_DB_PATH": str(tmp_path / "mirror.db"),
            "CSM_RENDITION_CACHE_DIR": str(tmp_path / "renditions"),
            "CSM_SYNC_ROOTS": "2000",
            "CSM_BACKOFF_BASE_SECONDS": "0",
            "CSM_MAX_RETRIES": "2",
            "CSM_LOG_LEVEL": "WARNING",
        }
        env.update(overrides)
        return Settings.from_env(env)

    return make


@pytest.fixture
def settings(sim: SimulatorServer, make_settings: Callable[..., Settings]) -> Settings:
    return make_settings(sim.base_url)


@pytest.fixture
def service(settings: Settings) -> ConnectorService:
    instance = ConnectorService.from_settings(settings)
    try:
        yield instance
    finally:
        instance.close()


@pytest.fixture
def mirrored_service(
    sim: SimulatorServer,
    repository: Repository,
    make_settings: Callable[..., Settings],
) -> Callable[..., ConnectorService]:
    """Services that authenticate as admin but mirror another identity's ACLs."""
    created: list[ConnectorService] = []

    def make(user: str, groups: str = "", **overrides: str) -> ConnectorService:
        # 26.4 ACL entries identify a member by id, not by name, so a mirrored
        # identity needs its member id (and its groups' ids) configured - exactly
        # what an operator has to supply against a real server.
        group_ids = ",".join(
            str(repository.member_id(group)) for group in groups.split(",") if group.strip()
        )
        settings = make_settings(
            sim.base_url,
            CSM_PERMISSION_MODE="mirror",
            CSM_IDENTITY_USER=user,
            CSM_IDENTITY_GROUPS=groups,
            CSM_IDENTITY_ID=str(repository.member_id(user)),
            CSM_IDENTITY_GROUP_IDS=group_ids,
            **overrides,
        )
        instance = ConnectorService.from_settings(settings)
        created.append(instance)
        return instance

    yield make
    for instance in created:
        instance.close()


@pytest.fixture
def faults() -> Faults:
    return Faults()


@pytest.fixture(autouse=True)
def _quiet_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CSM_LOG_LEVEL", "WARNING")
    yield


def env_for(base_url: str, db_path: str, **overrides: str) -> dict[str, str]:
    """Environment block for a CLI test, with its own mirror file."""
    env = {
        "CSM_BASE_URL": base_url,
        "CSM_USERNAME": "admin",
        "CSM_PASSWORD": PASSWORD,
        "CSM_DB_PATH": db_path,
        "CSM_RENDITION_CACHE_DIR": f"{db_path}.renditions",
        "CSM_SYNC_ROOTS": "2000",
        "CSM_BACKOFF_BASE_SECONDS": "0",
        "CSM_MAX_RETRIES": "1",
    }
    env.update(overrides)
    return env
