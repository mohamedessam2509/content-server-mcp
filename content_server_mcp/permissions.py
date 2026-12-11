"""Permission mirroring.

The problem this solves: an MCP client holds **one** credential, but Content
Server holds per-object ACLs for **many** identities. Two honest answers exist,
and the connector supports both instead of pretending there is one:

``passthrough`` (default)
    The connector acts as the user whose credentials it holds. Content Server
    enforces every ACL on every call - including the permissions it applies to
    search rows before returning them, for that same identity. The connector adds
    no policy of its own - it cannot leak what the upstream identity cannot read -
    and it never caches content beyond metadata the same identity could fetch
    again.

``mirror``
    The connector acts with one service credential and enforces the ACLs of a
    *named* identity locally, so a single MCP server can serve an agent that must
    see what "alice" sees. This is the mode that makes a shared connector usable,
    and it is the mode that can be wrong: the local mirror is only as fresh as
    the last sync, so this module is fail-closed and re-verifies before it lets
    content through. It is also the mode where the server cannot help: search is
    filtered for the service account, so this gate is the protection.

Rules this module enforces, in order:

1. No identity, no mirror. ``Settings.validate`` refuses to start mirror mode
   without ``CSM_IDENTITY_USER``; this module raises ``IdentityUnresolved`` if it
   is somehow bypassed.
2. Absence of an ACL entry is a **deny**, never an allow.
3. ``see`` is required to know a node exists; ``see_contents`` is required to
   list or download a rendition, because See Contents is the right that opens or
   downloads an item. Those are Content Server's own two-level visibility rule.
4. When an ACL is stale (older than the configured freshness bound) the entry is
   treated as unknown and denied. A stale mirror must fail closed, not open.
5. The freshness bound is a *metadata* bound, not a content one. ``see`` may be
   decided from a mirrored ACL inside the bound, because knowing an item exists is
   the weaker right and the bound is the operator's stated tolerance. Anything that
   hands back bytes - a rendition list, a rendition download - is decided on a live
   ACL read every time (``CSM_ACL_MAX_AGE_SECONDS`` does not apply to it): a revoked
   grant must not be able to hand out a document for the rest of a window, and the
   cost of the extra read is one upstream call per content request, not per row.
6. An entry is matched by ``right_id`` when it carries one. A name beside a foreign
   id is decoration, not a grant: letting a name override the id would let one entry
   grant a member it does not name. Public access is decided by the entry's ``kind``,
   never by a member's name: a group called "public" or "everyone" is a name.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .config import Identity, Settings
from .errors import IdentityUnresolved, PermissionDenied
from .models import Node, PermissionEntry

logger = logging.getLogger(__name__)

SEE = "see"
SEE_CONTENTS = "see_contents"
EDIT_ATTRIBUTES = "edit_attributes"
EDIT_PERMISSIONS = "edit_permissions"

# Content Server grants "public" access to anonymous users; a mirror must treat
# it as a real entry rather than ignoring it, or public folders disappear. These are
# *kinds*, which is the only thing that says "this entry is the public grant".
PUBLIC_KINDS = {"public", "everyone", "anonymous", "public_access"}

# The four values the 26.4 permission-entry schema enumerates. An entry is matched by
# ``right_id`` (and by name when something upstream expanded it). The kind decides one
# thing on its own - whether the entry is the public grant - and nothing else: in
# particular a ``custom`` grant is a grant to one member, not to everyone, whatever
# that member happens to be called.
ACL_KINDS = {"owner", "group", "public", "custom"}


@dataclass(frozen=True)
class Decision:
    """One identity's answer for one node.

    ``known`` says whether the answer was established or is a fail-closed default.
    A denial made from a fresh ACL is a fact (``known=True``); a denial made because
    the ACL could not be read, could not be dated, or was not mirrored at all is the
    connector saying "I do not know" (``known=False``). Single-node reads treat both
    as closed - that is what fail-closed means - while a result set must not: a
    partial list presented as a complete one is a false negative.
    """

    allowed: bool
    reason: str
    matched: tuple[str, ...] = ()
    known: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "matched": list(self.matched),
            "known": self.known,
        }


class PermissionMirror:
    """Evaluates mirrored ACLs for one identity.

    ``identity_source`` says where the group membership came from. ``configured``
    means the operator set it (``CSM_IDENTITY_GROUPS`` / ``CSM_IDENTITY_GROUP_IDS``)
    and owns its freshness. ``upstream`` means it was read from
    ``GET /api/v2/members/memberof`` at startup, which is a snapshot: a membership
    removed after that read keeps its grant until the snapshot is refreshed, so an
    ``upstream`` identity is only trusted for ``group_max_age_seconds`` and the
    service refreshes it (and fails closed when it cannot) once that has passed.
    """

    def __init__(
        self,
        settings: Settings,
        identity: Identity,
        *,
        acl_max_age_seconds: int = 3600,
        extra_public_rights: Sequence[str] = (SEE,),
        identity_source: str = "configured",
        group_max_age_seconds: int | None = None,
    ) -> None:
        self.settings = settings
        self.identity = identity
        self.acl_max_age_seconds = acl_max_age_seconds
        self.extra_public_rights = tuple(extra_public_rights)
        self.identity_source = identity_source
        self.group_max_age_seconds = (
            acl_max_age_seconds if group_max_age_seconds is None else group_max_age_seconds
        )
        self._identity_resolved_at = datetime.now(timezone.utc)
        if settings.permission_mode == "mirror" and not identity.user:
            raise IdentityUnresolved(
                "mirror mode needs a resolved identity; set CSM_IDENTITY_USER before starting"
            )

    # ---- identity -----------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.settings.permission_mode == "mirror"

    def subjects(self) -> tuple[str, ...]:
        """The names an ACL entry can match for this identity."""
        return subjects_of(self.identity)

    def subject_ids(self) -> frozenset[int]:
        """The member ids an ACL entry can match for this identity.

        This is the primary key in 26.4: ``right_id`` is what the permissions
        call returns, and there is no name beside it.
        """
        return subject_ids_of(self.identity)

    # ---- identity freshness -------------------------------------------

    def identity_age_seconds(self, *, now: datetime | None = None) -> float:
        moment = now or datetime.now(timezone.utc)
        return max(0.0, (moment - self._identity_resolved_at).total_seconds())

    def identity_stale(self) -> bool:
        """Whether the group snapshot is old enough to stop trusting on its own."""
        if self.identity_source != "upstream":
            return False
        return self.identity_age_seconds() > self.group_max_age_seconds

    def update_identity(self, identity: Identity) -> None:
        """Adopt a freshly read identity snapshot."""
        self.identity = identity
        self.identity_source = "upstream"
        self._identity_resolved_at = datetime.now(timezone.utc)

    # ---- evaluation ---------------------------------------------------

    def rights_for(self, entries: Iterable[PermissionEntry]) -> frozenset[str]:
        """Union of every right granted to this identity, its groups, or public.

        An entry matches when its ``right_id`` is one of the identity's member
        ids, or - for a response that carried names - when its name matches the
        identity or one of its groups. Both checks are needed: 26.4 answers with
        ids only, while an expanded entry or an operator-supplied ACL may carry
        names.
        """
        subjects = set(self.subjects())
        subject_ids = self.subject_ids()
        rights: set[str] = set()
        for entry in entries:
            if _entry_applies(entry, subjects, subject_ids):
                rights.update(right.lower() for right in entry.rights)
        return frozenset(rights)

    def entries_for(self, entries: Iterable[PermissionEntry]) -> tuple[PermissionEntry, ...]:
        """The entries that apply to this identity: its own grants and public ones.

        This is the safe answer to "why can I see this": it says what the identity
        was granted without listing every other member of the node. A See-only
        caller has no business reading the node's whole access list, and an ACL
        entry names a member - a person or a group - which is information about
        them, not about the node.
        """
        return entries_for_identity(entries, self.identity)

    def decide(
        self,
        entries: Iterable[PermissionEntry],
        *,
        require: str = SEE,
        acl_age_seconds: float | None = None,
        freshness_required: bool = False,
    ) -> Decision:
        """Decide whether this identity may exercise ``require`` on a node.

        ``freshness_required`` turns an unknown ACL age into a deny. Callers that
        guard real reads pass it: an ACL whose age cannot be computed is not a
        fresh ACL, and treating "no timestamp" as "just synced" is how a revoked
        grant outlives its revocation.

        A decision that came from a stale, undated or missing ACL is returned as a
        closed *unknown* (``known=False``) rather than a closed fact, so a result set
        can tell "not allowed" from "not established".
        """
        if not self.enabled:
            return Decision(allowed=True, reason="passthrough mode: upstream enforces access")
        if not self.identity.user:
            raise IdentityUnresolved("mirror mode has no identity")

        if acl_age_seconds is None:
            if freshness_required:
                return Decision(
                    allowed=False,
                    reason=(
                        "the mirrored ACL's age is unknown, so its freshness cannot be "
                        "established; failing closed"
                    ),
                    known=False,
                )
        elif acl_age_seconds > self.acl_max_age_seconds:
            return Decision(
                allowed=False,
                reason=(
                    f"mirrored ACL is {int(acl_age_seconds)}s old, above the "
                    f"{self.acl_max_age_seconds}s freshness bound; failing closed"
                ),
                known=False,
            )

        entries = tuple(entries)
        if not entries:
            return Decision(
                allowed=False,
                reason="no ACL entries are mirrored for this node; treating as deny",
                known=False,
            )
        rights = self.rights_for(entries)
        if require not in rights:
            reason = f"identity {self.identity.user} does not hold '{require}'"
            if not self.identity.groups_complete:
                # The group list came back short, so a deny may be a missing
                # group rather than a missing grant. Saying so keeps the mirror
                # from presenting an under-grant as an authoritative answer.
                reason += (
                    " (its group list is incomplete: "
                    "GET /api/v2/members/memberof did not return every page)"
                )
            return Decision(
                allowed=False,
                reason=reason,
                matched=tuple(sorted(rights)),
            )
        return Decision(
            allowed=True, reason=f"identity holds '{require}'", matched=tuple(sorted(rights))
        )

    def require(
        self,
        entries: Iterable[PermissionEntry],
        *,
        require: str = SEE,
        acl_age_seconds: float | None = None,
        node_id: int | None = None,
        freshness_required: bool = False,
    ) -> None:
        """Raise :class:`PermissionDenied` unless the identity may proceed."""
        decision = self.decide(
            entries,
            require=require,
            acl_age_seconds=acl_age_seconds,
            freshness_required=freshness_required,
        )
        if not decision.allowed:
            raise PermissionDenied(
                f"connector policy denied {require}: {decision.reason}", node_id=node_id
            )

    def filter_nodes(
        self,
        nodes: Iterable[tuple[Node, Sequence[PermissionEntry], float | None]],
        *,
        require: str = SEE,
    ) -> tuple[Node, ...]:
        """Drop nodes this identity may not see.

        Used on mirror-mode search results. Content Server filters search rows by
        the permissions of the identity it is authenticating - here, the service
        account - so the result set arrives as everything that account can see and
        must be filtered locally *before* an agent sees it. This method is that
        filter, and in mirror mode it is the only thing between the service
        account's visibility and the caller.
        """
        if not self.enabled:
            return tuple(node for node, _, _ in nodes)
        kept: list[Node] = []
        for node, entries, age in nodes:
            decision = self.decide(entries, require=require, acl_age_seconds=age)
            if decision.allowed:
                kept.append(node)
            else:
                logger.debug("filtered node %s: %s", node.id, decision.reason)
        return tuple(kept)


def subjects_of(identity: Identity) -> tuple[str, ...]:
    """The names an ACL entry can match for one identity."""
    if not identity.user:
        return ()
    names = [identity.user.lower()]
    names.extend(group.lower() for group in identity.groups)
    return tuple(dict.fromkeys(names))


def subject_ids_of(identity: Identity) -> frozenset[int]:
    """The member ids an ACL entry can match for one identity."""
    ids: set[int] = set()
    if identity.user_id is not None:
        ids.add(identity.user_id)
    ids.update(identity.group_ids)
    return frozenset(ids)


def entries_for_identity(
    entries: Iterable[PermissionEntry], identity: Identity
) -> tuple[PermissionEntry, ...]:
    """The entries that apply to one identity: its own grants and public ones.

    This is the safe answer to "why can I see this": it says what the identity was
    granted without listing every other member of the node. An ACL entry names a
    member - a person or a group - which is information about them, not about the
    node.

    It takes the identity as an argument because the identity that answers "what may
    this caller do" is not always the process's configured one: with per-caller
    identity the caller is whoever the request's ticket belongs to, and evaluating
    the configured identity's entries instead would answer a question about somebody
    else.
    """
    if not identity.user:
        return ()
    subjects = set(subjects_of(identity))
    subject_ids = subject_ids_of(identity)
    return tuple(entry for entry in entries if _entry_applies(entry, subjects, subject_ids))


def _entry_applies(entry: PermissionEntry, subjects: set[str], subject_ids: frozenset[int]) -> bool:
    """Whether one ACL entry grants something to this identity (or to everyone).

    The id decides when there is one. 26.4 answers with ``right_id`` and no name, so
    the id is the member; a name that arrives beside a *different* id belongs to some
    other member and must not be read as a grant for this identity. A name is only
    consulted for an entry that carries no id at all, which is what an expanded or
    operator-supplied ACL looks like.

    Public access is decided by the entry's kind, never by a member's name. A person or
    a group can be called "public" or "everyone"; that is a name, and reading it as the
    public grant handed every reader a node whose only grant was to that one member.
    """
    kind = entry.kind.lower()
    if kind in PUBLIC_KINDS:
        return True
    if entry.right_id is not None:
        return entry.right_id in subject_ids
    return entry.name.lower() in subjects


def acl_age_seconds(synced_at: str | None, *, now: datetime | None = None) -> float | None:
    """Seconds since an ACL was mirrored, or ``None`` when unknown."""
    if not synced_at:
        return None
    moment = now or datetime.now(timezone.utc)
    try:
        stamp = datetime.fromisoformat(synced_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    delta: timedelta = moment - stamp
    return max(0.0, delta.total_seconds())
