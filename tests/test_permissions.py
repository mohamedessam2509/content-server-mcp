"""Permission mirroring: the rules that decide what an identity may see."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from content_server_mcp.config import Identity, Settings
from content_server_mcp.errors import IdentityUnresolved, PermissionDenied
from content_server_mcp.models import Node, PermissionEntry
from content_server_mcp.permissions import SEE, SEE_CONTENTS, PermissionMirror, acl_age_seconds

BASE_ENV = {
    "CSM_BASE_URL": "https://cs.example.com/otcs/cs.exe",
    "CSM_USERNAME": "svc",
    "CSM_PASSWORD": "secret",
}


def make_mirror(
    *, mode: str = "mirror", user: str | None = "alice", groups: tuple[str, ...] = ("Legal",)
) -> PermissionMirror:
    settings = Settings.from_env(
        {**BASE_ENV, "CSM_PERMISSION_MODE": mode, **({"CSM_IDENTITY_USER": user} if user else {})}
    )
    return PermissionMirror(settings, Identity(user=user, groups=groups))


LEGAL_GROUP = PermissionEntry(name="Legal", kind="group", rights=(SEE, SEE_CONTENTS))
ENGINEERING = PermissionEntry(name="Engineering", kind="group", rights=(SEE,))
ALICE = PermissionEntry(name="alice", kind="user", rights=(SEE, "edit_attributes"))
PUBLIC = PermissionEntry(name="public", kind="public", rights=(SEE,))
SOMEONE_ELSE = PermissionEntry(name="bob", kind="user", rights=(SEE, SEE_CONTENTS))


def test_passthrough_allows_everything() -> None:
    mirror = make_mirror(mode="passthrough")
    assert mirror.enabled is False
    assert mirror.decide([]).allowed is True
    assert mirror.decide([]).reason.startswith("passthrough")


def test_group_grant_is_honoured() -> None:
    mirror = make_mirror()
    assert mirror.decide([LEGAL_GROUP], require=SEE).allowed is True
    assert mirror.decide([LEGAL_GROUP], require=SEE_CONTENTS).allowed is True


def test_group_you_are_not_in_grants_nothing() -> None:
    mirror = make_mirror()
    decision = mirror.decide([ENGINEERING], require=SEE)
    assert decision.allowed is False
    assert "does not hold" in decision.reason


def test_user_entry_matches_the_identity() -> None:
    mirror = make_mirror()
    assert mirror.decide([ALICE], require=SEE).allowed is True
    assert mirror.decide([ALICE], require=SEE_CONTENTS).allowed is False


def test_public_entry_grants_to_anyone() -> None:
    mirror = make_mirror(user="carol", groups=())
    assert mirror.decide([PUBLIC], require=SEE).allowed is True


def test_union_of_entries_is_used() -> None:
    mirror = make_mirror()
    decision = mirror.decide([ENGINEERING, LEGAL_GROUP], require=SEE_CONTENTS)
    assert decision.allowed is True
    assert decision.matched == (SEE, SEE_CONTENTS)


def test_empty_acl_is_a_deny() -> None:
    mirror = make_mirror()
    decision = mirror.decide([], require=SEE)
    assert decision.allowed is False
    assert "no ACL entries" in decision.reason


def test_stale_acl_fails_closed() -> None:
    mirror = make_mirror()
    mirror.acl_max_age_seconds = 60
    decision = mirror.decide([LEGAL_GROUP], require=SEE, acl_age_seconds=3600)
    assert decision.allowed is False
    assert "failing closed" in decision.reason


def test_fresh_acl_is_evaluated() -> None:
    mirror = make_mirror()
    mirror.acl_max_age_seconds = 3600
    assert mirror.decide([LEGAL_GROUP], require=SEE, acl_age_seconds=10).allowed is True


def test_require_raises_permission_denied_with_node_id() -> None:
    mirror = make_mirror()
    with pytest.raises(PermissionDenied) as excinfo:
        mirror.require([SOMEONE_ELSE], require=SEE, node_id=3007)
    assert excinfo.value.details["node_id"] == 3007
    assert excinfo.value.code == "permission_denied"


def test_filter_nodes_drops_what_the_identity_cannot_see() -> None:
    mirror = make_mirror()
    nodes = [
        (Node(id=1, name="visible"), [LEGAL_GROUP], 0.0),
        (Node(id=2, name="hidden"), [ENGINEERING], 0.0),
    ]
    kept = mirror.filter_nodes(nodes)
    assert [node.id for node in kept] == [1]


def test_mirror_without_identity_is_refused() -> None:
    settings = Settings.from_env(
        {**BASE_ENV, "CSM_PERMISSION_MODE": "mirror", "CSM_IDENTITY_USER": "alice"}
    )
    with pytest.raises(IdentityUnresolved):
        PermissionMirror(settings, Identity(user=None))


def test_acl_age_seconds_parses_timestamps() -> None:
    now = datetime(2026, 5, 1, 12, 0, tzinfo=timezone.utc)
    stamp = (now - timedelta(seconds=120)).isoformat()
    assert acl_age_seconds(stamp, now=now) == pytest.approx(120, abs=1)
    assert acl_age_seconds(None, now=now) is None
    assert acl_age_seconds("not a date", now=now) is None
