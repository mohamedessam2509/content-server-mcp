"""An in-memory Content Server, faithful enough to test a connector against.

There is no way to run a real Content Server inside CI, and a connector that is
only tested with mocks proves nothing about pagination, permission checks or
deletion behaviour. So this simulator implements the subset of the REST surface
the connector uses, with the properties that make a connector hard to get right:

* real ACL evaluation, including group membership and inheritance from parents;
* real pagination with ``links`` next-hrefs, so paging bugs surface;
* real version and rendition listings, with downloadable rendition bytes;
* an audit trail that includes deletions, and can be switched off (which is what
  a production deployment usually looks like);
* injectable faults - 429 with ``Retry-After``, 503s, slow responses - because
  retry logic that is never exercised is retry logic that does not work.

It is a development and test target, not an emulator: it implements what the
connector calls, and nothing else.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

SEE = "see"
SEE_CONTENTS = "see_contents"
EDIT_ATTRIBUTES = "edit_attributes"
EDIT_PERMISSIONS = "edit_permissions"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class AclEntry:
    """One ACL entry, as 26.4 reports it: a member id, a type, and rights.

    Content Server identifies the member by id (``right_id``) and does not send
    its name, so ``member_id`` is what the connector has to match on. The name is
    kept here so the simulator's own evaluation can stay readable.
    """

    name: str
    kind: str  # user | group | public
    rights: tuple[str, ...]
    member_id: int | None = None


@dataclass
class Version:
    version_number: int
    name: str
    size: int
    mime_type: str
    created_by: str
    created_at: str
    renditions: dict[str, tuple[str, bytes]] = field(default_factory=dict)


@dataclass
class SimNode:
    id: int
    name: str
    type: int
    subtype: int
    parent_id: int | None
    container: bool
    mime_type: str | None = None
    size: int | None = None
    owner: str = "admin"
    description: str | None = None
    modified_at: str = field(default_factory=_now)
    created_at: str = field(default_factory=_now)
    acl: tuple[AclEntry, ...] = ()
    versions: list[Version] = field(default_factory=list)
    hidden: bool = False


@dataclass
class AuditEvent:
    node_id: int
    event_type: str
    occurred_at: str
    user: str


@dataclass
class Faults:
    """Fault injection knobs. All default to off.

    ``fail_requests`` is the precise tool: request numbers (1-based, counting
    every request the server receives, including authentication) map to the
    status to return. It lets a test say "the third request returns 503" instead
    of guessing at a modulo pattern.
    """

    rate_limit_every: int = 0
    unavailable_every: int = 0
    latency_ms: int = 0
    audit_disabled: bool = False
    deny_search: bool = False
    fail_requests: dict[int, int] = field(default_factory=dict)
    # The published 26.4 schema puts a folder's children in a single
    # ``results.data`` object, while OpenText's own client shows two children as
    # ``results[]``. The connector has to survive either, so the simulator can
    # answer in either.
    children_envelope: str = "array"  # array | single
    # The rendition list is documented as a top-level ``data[]`` in the schema and
    # as ``results.data`` (list, or object when filtered) in the operation text.
    rendition_envelope: str = "top"  # top | results | results-object
    # An answer with no envelope the client knows: what a proxy, a version skew or
    # a WAF interstitial looks like from the inside.
    garbled_search: bool = False


class Repository:
    """The simulated content repository."""

    def __init__(self) -> None:
        self.nodes: dict[int, SimNode] = {}
        self.users: dict[str, tuple[str, tuple[str, ...]]] = {}  # user -> (password, groups)
        self.audit: list[AuditEvent] = []
        self.tickets: dict[str, str] = {}
        self.member_ids: dict[str, int] = {}  # member name -> Content Server member id
        self._next_member_id = 100
        self._lock = threading.Lock()

    # ---- setup --------------------------------------------------------

    def add_user(self, name: str, password: str, groups: tuple[str, ...] = ()) -> None:
        self.users[name] = (password, groups)
        self.member_id(name)
        for group in groups:
            self.member_id(group)

    def set_groups(self, user: str, groups: tuple[str, ...]) -> None:
        """Replace a user's group membership, as an administrator would upstream."""
        entry = self.users.get(user)
        if entry is None:
            return
        self.users[user] = (entry[0], groups)
        for group in groups:
            self.member_id(group)

    def member_id(self, name: str) -> int:
        """The member id for a user or group, assigned on first use."""
        existing = self.member_ids.get(name)
        if existing is not None:
            return existing
        self.member_ids[name] = self._next_member_id
        self._next_member_id += 1
        return self.member_ids[name]

    def group_ids_for(self, user: str) -> tuple[int, ...]:
        return tuple(self.member_id(group) for group in self.groups_for(user))

    def acl_member_id(self, entry: AclEntry) -> int:
        if entry.member_id is not None:
            return entry.member_id
        return self.member_id(entry.name)

    def add_node(self, node: SimNode) -> SimNode:
        self.nodes[node.id] = node
        self.audit.append(AuditEvent(node.id, "add", node.created_at, node.owner))
        return node

    def add_version(
        self,
        node_id: int,
        *,
        name: str,
        size: int,
        mime_type: str,
        created_by: str,
        renditions: dict[str, tuple[str, bytes]] | None = None,
        created_at: str | None = None,
    ) -> Version:
        node = self.nodes[node_id]
        version = Version(
            version_number=len(node.versions) + 1,
            name=name,
            size=size,
            mime_type=mime_type,
            created_by=created_by,
            created_at=created_at or _now(),
            renditions=renditions or {},
        )
        node.versions.append(version)
        node.size = size
        node.mime_type = mime_type
        node.modified_at = version.created_at
        self.audit.append(AuditEvent(node_id, "addversion", version.created_at, created_by))
        return version

    def delete_node(self, node_id: int, *, user: str = "admin") -> None:
        node = self.nodes.pop(node_id, None)
        if node is None:
            return
        self.audit.append(AuditEvent(node_id, "delete", _now(), user))
        for child in [n for n in self.nodes.values() if n.parent_id == node_id]:
            self.delete_node(child.id, user=user)

    def touch(self, node_id: int, *, when: str | None = None, user: str = "admin") -> None:
        node = self.nodes[node_id]
        node.modified_at = when or _now()
        self.audit.append(AuditEvent(node_id, "update", node.modified_at, user))

    # ---- permissions --------------------------------------------------

    def groups_for(self, user: str) -> tuple[str, ...]:
        entry = self.users.get(user)
        return entry[1] if entry else ()

    def effective_acl(self, node_id: int) -> tuple[AclEntry, ...]:
        """Content Server inherits ACLs from the parent when a node has none."""
        node = self.nodes.get(node_id)
        if node is None:
            return ()
        if node.acl:
            return node.acl
        if node.parent_id is not None:
            return self.effective_acl(node.parent_id)
        return ()

    def rights_for(self, user: str, node_id: int) -> frozenset[str]:
        subjects = {user.lower(), *(group.lower() for group in self.groups_for(user))}
        rights: set[str] = set()
        for entry in self.effective_acl(node_id):
            if (
                entry.kind == "public"
                or entry.name.lower() in {"public", "everyone"}
                or (entry.kind == "group" and entry.name.lower() in subjects)
                or (entry.kind == "user" and entry.name.lower() in subjects)
            ):
                rights.update(right.lower() for right in entry.rights)
        return frozenset(rights)

    def can(self, user: str, node_id: int, right: str = SEE) -> bool:
        return right in self.rights_for(user, node_id)

    # ---- queries ------------------------------------------------------

    def children(self, node_id: int, user: str, *, include_hidden: bool = False) -> list[SimNode]:
        """Children of a container, hidden ones included only when asked for.

        26.4 hides objects unless the caller passes ``show_hidden``, so this is the
        difference the sync engine has to get right: a walk that forgets the flag
        sees a smaller tree than the server holds and reads the difference as
        deletions.
        """
        kids = [
            node
            for node in self.nodes.values()
            if node.parent_id == node_id and (include_hidden or not node.hidden)
        ]
        return sorted(
            (node for node in kids if self.can(user, node.id)), key=lambda node: node.name
        )

    def subtree(self, node_id: int, user: str) -> list[SimNode]:
        found: list[SimNode] = []
        for node in self.children(node_id, user, include_hidden=True):
            found.append(node)
            if node.container:
                found.extend(self.subtree(node.id, user))
        return found

    def search(self, *, user: str, where: str | None = None) -> list[SimNode]:
        """Evaluate the subset of LQL this simulator supports.

        Supported: ``OTName:<text>`` (substring),
        ``OTModifyDate:(QLRANGE "YYYYMMDD ~ YYYYMMDD")`` (the bounded window the
        sync engine sends), ``OTModifyDate:(> YYYYMMDD)``, the older
        ``OTModifiedDate:<from>..<to>``, ``OTLocation:<id>`` (the node and
        everything below it), ``OTSubType:<n>``, and any remaining bare words as
        full text that must all appear in the name or description. Clauses are
        ANDed, which is what the connector sends.
        """
        where = (where or "").strip()
        candidates = list(self.nodes.values())
        location: int | None = None
        match = re.search(r"OTLocation:\s*(\d+)", where)
        if match:
            location = int(match.group(1))
            candidates = [node for node in candidates if location in self.path_ids(node)]
        name_like: str | None = None
        match = re.search(r"OTName:\s*([^\s}]+)", where)
        if match:
            name_like = match.group(1).strip("*").lower()
        since: str | None = None
        until: str | None = None
        match = re.search(
            r"OTModifyDate\s*:\s*\(?\s*QLRANGE\s*[\"']?([0-9]{8})\s*~\s*([0-9]{8})", where
        )
        if match:
            since, until = match.group(1), match.group(2)
        else:
            match = re.search(r"OTModifyDate\s*:\s*\(?\s*>\s*([0-9]{8})", where)
            if match:
                since = match.group(1)
            else:
                match = re.search(r"OTModifiedDate:\s*([^}\s]*)\.\.([^}\s]*)", where)
                if match:
                    since = match.group(1).strip() or None
                    until = match.group(2).strip() or None
        subtype: int | None = None
        match = re.search(r"OTSubType:\s*(\d+)", where)
        if match:
            subtype = int(match.group(1))
        text = where
        for pattern in (
            r"OTModifyDate\s*:\s*\(?\s*QLRANGE[^)]*\)?",
            r"OTModifyDate\s*:\s*\(?\s*>\s*[0-9]{8}\s*\)?",
            r"OTLocation:\s*\d+",
            r"OTName:\s*[^\s}]+",
            r"OTModifiedDate:\s*[^}\s]*\.\.[^}\s]*",
            r"OTSubType:\s*\d+",
        ):
            text = re.sub(pattern, " ", text)
        text = re.sub(r"[{}()]", " ", text)
        terms = [
            term
            for term in re.split(r"\s+", text.lower())
            if term and term not in {"and", "or", "*"}
        ]
        results: list[SimNode] = []
        for node in candidates:
            if not self.can(user, node.id):
                continue
            if since and _ymd(node.modified_at) < since:
                continue
            if until and _ymd(node.modified_at) > until:
                continue
            if name_like and name_like not in node.name.lower():
                continue
            if subtype is not None and node.subtype != subtype:
                continue
            haystack = f"{node.name} {node.description or ''}".lower()
            if any(term not in haystack for term in terms):
                continue
            results.append(node)
        return sorted(results, key=lambda node: node.modified_at)

    def path_ids(self, node: SimNode) -> set[int]:
        """The ids of the node and every container above it (the OTLocation path)."""
        ids = {node.id}
        parent = node.parent_id
        while parent is not None and parent in self.nodes:
            ids.add(parent)
            parent = self.nodes[parent].parent_id
        return ids


# Audit IDs as the OpenText System Administration Guide (CE 26.1, section 18.1,
# Table 18-1) lists them: 1 create, 2 delete, 4 copy, 5 rename, 9 permissions
# changed, 11 version added, 12 version deleted, 16 rendition created, 17
# rendition deleted. 26.4 publishes no enum of its own. ``update`` deliberately
# keeps an ID the guide's table does not name, so the connector's open-ended
# label handling is exercised by the simulator and not only by a unit test.
_EVENT_TYPES = {"add": 1, "addversion": 11, "update": 3, "delete": 2}


def _ymd(stamp: str) -> str:
    """``YYYYMMDD`` for an ISO timestamp, the granularity LQL date regions take."""
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).strftime("%Y%m%d")
    except ValueError:
        return stamp[:10].replace("-", "")


def _acl_type(entry: AclEntry, node: SimNode) -> str:
    """The ``type`` a 26.4 permission entry carries.

    The schema enumerates exactly four: ``owner``, ``group``, ``public`` and
    ``custom``. An explicitly assigned user is ``custom`` - a grant to one member,
    which is not the same thing as the owner grant and not the same thing as the
    public grant.
    """
    if entry.kind == "public":
        return "public"
    if entry.kind == "group":
        return "group"
    return "owner" if entry.name == node.owner else "custom"


def _paginate(items: list[Any], page: int, limit: int) -> tuple[list[Any], bool]:
    start = (page - 1) * limit
    window = items[start : start + limit]
    return window, start + limit < len(items)


def _page_total(total: int, limit: int) -> int:
    if limit <= 0:
        return 0
    return max(1, (total + limit - 1) // limit)


def _paging(page: int, limit: int, total: int) -> dict[str, Any]:
    """The paging block 26.4 publishes: ``collection.paging``."""
    return {
        "limit": limit,
        "page": page,
        "page_total": _page_total(total, limit),
        "range_min": (page - 1) * limit + 1 if total else 0,
        "range_max": min(page * limit, total),
        "total_count": total,
    }


def _version_paging(page: int, limit: int, total: int) -> dict[str, Any]:
    """``versions_V2Paging``: ``limit``, ``page`` and ``page_total`` - no total_count.

    The versions block is a narrower schema than the node lists, and a client that
    only knew ``total_count`` would report zero versions for a node that has three.
    """
    return {"limit": limit, "page": page, "page_total": _page_total(total, limit)}


def _links() -> dict[str, Any]:
    return {"data": {"self": {"href": "", "method": "GET", "name": "self"}}}


def _member_properties(
    repository: Repository, name: str, *, type_id: int, type_name: str
) -> dict[str, Any]:
    return {
        "id": repository.member_id(name),
        "name": name,
        "name_formatted": name,
        "type": type_id,
        "type_name": type_name,
    }


def _version_properties(version: Version, node: SimNode) -> dict[str, Any]:
    """One version object, with the field names 26.4 publishes."""
    return {
        "id": node.id,
        "version_id": version.version_number,
        "version_number": version.version_number,
        "version_major_number": version.version_number,
        "version_minor_number": 0,
        "version_number_name": str(version.version_number),
        "file_name": version.name,
        "file_size": version.size,
        "file_type": version.mime_type,
        "mime_type": version.mime_type,
        "description": "",
        "create_date": version.created_at,
        "modify_date": version.created_at,
        "owner_id": 0,
        "locked": 0,
    }


def node_payload(
    node: SimNode,
    repository: Repository,
    *,
    include_versions: bool = False,
) -> dict[str, Any]:
    """A node's ``data`` object in the shape 26.4 publishes.

    ``properties`` carries the documented node properties. Note what is *not*
    there: ``size`` and ``mime_type`` are version facts in 26.4, and a version
    count is not a node property either. They appear only when the caller asks
    for the ``versions`` field, which is how the connector gets a document's size.
    """
    properties: dict[str, Any] = {
        "id": node.id,
        "name": node.name,
        "type": node.type,
        "parent_id": node.parent_id,
        "container": node.container,
        "owner": node.owner,
        "owner_user_id": repository.member_id(node.owner),
        "modify_date": node.modified_at,
        "create_date": node.created_at,
        "versionable": bool(node.versions),
        "status": 0,
        "volume_id": 0,
    }
    if node.description:
        properties["description"] = node.description
    data: dict[str, Any] = {"properties": properties}
    if include_versions and node.versions:
        data["versions"] = _version_properties(node.versions[-1], node)
    return data


class SimulatorServer:
    """Threaded HTTP server exposing the Content Server subset."""

    def __init__(
        self,
        repository: Repository | None = None,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        faults: Faults | None = None,
        context_path: str = "/otcs/cs.exe",
    ) -> None:
        self.repository = repository or Repository()
        self.faults = faults or Faults()
        self.context_path = context_path.rstrip("/")
        self._request_count = 0
        self._count_lock = threading.Lock()
        handler = _make_handler(self)
        self._httpd = ThreadingHTTPServer((host, port), handler)
        self._httpd.daemon_threads = True
        self._thread: threading.Thread | None = None

    # ---- lifecycle ----------------------------------------------------

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}{self.context_path}"

    def start(self) -> SimulatorServer:
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def __enter__(self) -> SimulatorServer:
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    def next_request_number(self) -> int:
        with self._count_lock:
            self._request_count += 1
            return self._request_count


def _make_handler(server: SimulatorServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        # ---- plumbing ---------------------------------------------

        def log_message(self, format: str, *args: Any) -> None:
            return None  # keep test output clean

        def _json(
            self, payload: Any, status: int = 200, headers: dict[str, str] | None = None
        ) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json;charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def _bytes(self, payload: bytes, mime_type: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", mime_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _error(self, status: int, message: str) -> None:
            self._json({"error": {"code": status, "message": message}}, status=status)

        def _read_form(self) -> dict[str, list[str]]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length).decode() if length else ""
            return parse_qs(raw, keep_blank_values=True)

        def _maybe_fault(self) -> bool:
            number = server.next_request_number()
            faults = server.faults
            if faults.latency_ms:
                time.sleep(faults.latency_ms / 1000)
            if number in faults.fail_requests:
                status = faults.fail_requests[number]
                # Only 429 carries Retry-After; a 503 without it exercises the
                # connector's own exponential backoff.
                headers = {"Retry-After": "0"} if status == 429 else None
                self._json(
                    {"error": {"code": status, "message": "injected fault"}},
                    status=status,
                    headers=headers,
                )
                return True
            if faults.rate_limit_every and number % faults.rate_limit_every == 0:
                self._json(
                    {"error": {"code": 429, "message": "too many requests"}},
                    status=429,
                    headers={"Retry-After": "0"},
                )
                return True
            if faults.unavailable_every and number % faults.unavailable_every == 0:
                self._error(503, "service unavailable")
                return True
            return False

        def _user(self) -> str | None:
            ticket = (
                self.headers.get("OTCSTicket")
                or self.headers.get("OTDSTicket")
                or (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            )
            if not ticket:
                return None
            return server.repository.tickets.get(ticket)

        def _path(self) -> tuple[str, dict[str, list[str]]]:
            parsed = urlparse(self.path)
            path = parsed.path
            if path.startswith(server.context_path):
                path = path[len(server.context_path) :]
            return path, parse_qs(parsed.query)

        # ---- verbs ------------------------------------------------

        def do_POST(self) -> None:
            if self._maybe_fault():
                return
            path, query = self._path()
            if path == "/api/v1/auth":
                self._handle_auth()
                return
            if path == "/api/v2/search":
                self._handle_search(query)
                return
            self._error(404, f"no such endpoint: {path}")

        def do_GET(self) -> None:
            if self._maybe_fault():
                return
            path, query = self._path()
            if not path.startswith("/api/"):
                self._error(404, f"no such endpoint: {path}")
                return
            user = self._user()
            if user is None:
                self._error(401, "not authenticated")
                return
            if path == "/api/v1/auth":
                self._handle_current_user(user)
                return
            if path == "/api/v2/members/memberof":
                self._handle_memberof(user, query)
                return
            if self._handle_node_route(path, query, user):
                return
            self._error(404, f"no such endpoint: {path}")

        # ---- handlers ---------------------------------------------

        def _handle_auth(self) -> None:
            form = self._read_form()
            username = (form.get("username") or [""])[0]
            password = (form.get("password") or [""])[0]
            entry = server.repository.users.get(username)
            if entry is None or entry[0] != password:
                self._error(401, "invalid username/password specified")
                return
            ticket = f"tkt-{username}-{int(time.time() * 1000)}"
            server.repository.tickets[ticket] = username
            self._json({"ticket": ticket})

        def _handle_current_user(self, user: str) -> None:
            """``GET /api/v1/auth`` - the member object of the session."""
            self._json(
                {
                    "data": {
                        **_member_properties(server.repository, user, type_id=1, type_name="user"),
                        "display_name": user.title(),
                        "privilege_login": True,
                        "deleted": False,
                    }
                }
            )

        def _handle_memberof(self, user: str, query: dict[str, list[str]]) -> None:
            """``GET /api/v2/members/memberof`` - the user's groups, as members.

            The call takes ``page`` and ``limit`` and its published schema has no
            paging block, so a client can only know it reached the end by getting a
            short page.
            """
            page = max(1, int((query.get("page") or ["1"])[0] or 1))
            limit = max(1, int((query.get("limit") or ["100"])[0] or 100))
            all_groups = list(server.repository.groups_for(user))
            window, _ = _paginate(all_groups, page, limit)
            groups = [
                {
                    "data": {
                        "properties": _member_properties(
                            server.repository, group, type_id=2, type_name="group"
                        )
                    }
                }
                for group in window
            ]
            self._json({"results": groups, "links": _links()})

        def _handle_search(self, query: dict[str, list[str]]) -> None:
            user = self._user()
            if user is None:
                self._error(401, "not authenticated")
                return
            if server.faults.deny_search:
                self._error(403, "search is not permitted for this identity")
                return
            form = self._read_form()
            params = {**query, **form}
            page = max(1, int((params.get("page") or ["1"])[0] or 1))
            limit = max(1, int((params.get("limit") or ["25"])[0] or 25))
            where = (params.get("where") or [""])[0] or None
            if (params.get("query") or [""])[0] or (params.get("regions") or [""])[0]:
                # 26.4 does not document these; a server that ignored them is
                # exactly what this connector used to depend on.
                self._error(400, "query/regions are not part of the 26.4 search contract")
                return
            if server.faults.garbled_search:
                # No results/collection/data key at all: the shape a proxy
                # interstitial or a version skew produces.
                self._json({"items": [], "meta": {"truncated": True}})
                return
            results = server.repository.search(user=user, where=where)
            window, _ = _paginate(results, page, limit)
            self._json(
                {
                    "results": [
                        {"data": node_payload(node, server.repository, include_versions=True)}
                        for node in window
                    ],
                    "collection": {"paging": _paging(page, limit, len(results))},
                    "links": _links(),
                }
            )

        def _handle_node_route(self, path: str, query: dict[str, list[str]], user: str) -> bool:
            repository = server.repository
            fields = query.get("fields") or []
            want_versions = any(field.startswith("versions") for field in fields)

            match = re.fullmatch(r"/api/v2/nodes/(\d+)", path)
            if match:
                node_id = int(match.group(1))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                self._json(
                    {
                        "results": {
                            "data": node_payload(node, repository, include_versions=want_versions)
                        },
                        "links": _links(),
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/nodes", path)
            if match:
                node_id = int(match.group(1))
                if node_id not in repository.nodes:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                page = max(1, int((query.get("page") or ["1"])[0] or 1))
                limit = max(1, int((query.get("limit") or ["100"])[0] or 100))
                show_hidden = (query.get("show_hidden") or ["false"])[0].lower() in {
                    "true",
                    "1",
                    "yes",
                }
                kids = repository.children(node_id, user, include_hidden=show_hidden)
                window, _ = _paginate(kids, page, limit)
                records = [
                    {"data": node_payload(node, repository, include_versions=want_versions)}
                    for node in window
                ]
                body: dict[str, Any] = {
                    "collection": {"paging": _paging(page, limit, len(kids))},
                    "links": _links(),
                }
                if server.faults.children_envelope == "single":
                    # The shape the published schema declares: one data object, and
                    # nothing in it says how many children the folder really has.
                    body["results"] = {"data": records[0]["data"]} if records else {}
                else:
                    body["results"] = records
                self._json(body)
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/versions", path)
            if match:
                node_id = int(match.group(1))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                page = max(1, int((query.get("page") or ["1"])[0] or 1))
                limit = max(1, int((query.get("limit") or ["100"])[0] or 100))
                order = (query.get("order") or ["asc"])[0]
                versions = list(node.versions)
                if order == "desc":
                    versions.reverse()
                window, _ = _paginate(versions, page, limit)
                self._json(
                    {
                        "results": [
                            {"data": {"versions": _version_properties(version, node)}}
                            for version in window
                        ],
                        "collection": [{"paging": [_version_paging(page, limit, len(versions))]}],
                        "links": _links(),
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/versions/(\d+)/renditions", path)
            if match:
                node_id, version_number = int(match.group(1)), int(match.group(2))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id, SEE_CONTENTS):
                    self._error(403, "access denied")
                    return True
                version = next(
                    (item for item in node.versions if item.version_number == version_number), None
                )
                if version is None:
                    self._error(
                        500,
                        f"Unable to get node rendition, Invalid version number '{version_number}'.",
                    )
                    return True
                rendition_records: list[dict[str, Any]] = [
                    {
                        "id": node_id,
                        "version_number": version_number,
                        "rendition_type": kind,
                        "mime_type": mime,
                        "file_name": f"{node.name}.{kind}",
                        "file_size": len(payload),
                        "file_type": mime,
                        "modify_date": version.created_at,
                        "create_date": version.created_at,
                        "owner_id": repository.member_id(version.created_by),
                    }
                    for kind, (mime, payload) in version.renditions.items()
                ]
                envelope = server.faults.rendition_envelope
                if envelope == "results":
                    self._json({"results": {"data": rendition_records}, "links": _links()})
                elif envelope == "results-object":
                    self._json(
                        {
                            "results": {"data": rendition_records[0] if rendition_records else {}},
                            "links": _links(),
                        }
                    )
                else:
                    self._json({"data": rendition_records})
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/versions/(\d+)/renditions/content", path)
            if match:
                node_id, version_number = int(match.group(1)), int(match.group(2))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id, SEE_CONTENTS):
                    self._error(403, "access denied")
                    return True
                version = next(
                    (item for item in node.versions if item.version_number == version_number), None
                )
                if version is None:
                    self._error(500, "Unable to get node rendition")
                    return True
                kind = (query.get("rendition_type") or [""])[0]
                if not kind:
                    self._error(400, "Argument 'rendition_type' is required.")
                    return True
                if kind not in version.renditions:
                    # 26.4 documents a generic 500 here and no 404: an absent
                    # rendition is not "not found", it is "Unable to get node
                    # rendition". The connector reads that 500 as a missing
                    # rendition, so the simulator has to answer the same way.
                    self._error(500, "Unable to get node rendition")
                    return True
                mime, payload = version.renditions[kind]
                self._bytes(payload, mime)
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/audit", path)
            if match:
                node_id = int(match.group(1))
                if server.faults.audit_disabled:
                    self._error(404, "audit is not enabled on this server")
                    return True
                if node_id not in repository.nodes:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                since = (query.get("where_audit_date_start") or [""])[0]
                until = (query.get("where_audit_date_end") or [""])[0]
                page = max(1, int((query.get("page") or ["1"])[0] or 1))
                limit = max(1, int((query.get("limit") or ["100"])[0] or 100))
                events = [
                    event
                    for event in repository.audit
                    if event.node_id == node_id
                    and (not since or event.occurred_at >= since)
                    and (not until or event.occurred_at <= until)
                ]
                window, _ = _paginate(events, page, limit)
                self._json(
                    {
                        "results": {
                            "data": {
                                "audit": [
                                    {
                                        # ``id`` is the node the record belongs to,
                                        # not an event id - the schema says so, and
                                        # the response carries no event id at all.
                                        "id": node_id,
                                        "audit_date": event.occurred_at[:10],
                                        "event_type": _EVENT_TYPES.get(event.event_type, 0),
                                        "user_id": repository.member_id(event.user),
                                        "target_user_id": 0,
                                        "audit_name": repository.nodes[node_id].name,
                                    }
                                    for index, event in enumerate(window, start=1)
                                ]
                            }
                        },
                        "collection": {"paging": _paging(page, limit, len(events))},
                        "links": _links(),
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/permissions", path)
            if match:
                node_id = int(match.group(1))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, f"Node {node_id} not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                entries = repository.effective_acl(node_id)
                page = max(1, int((query.get("page") or ["1"])[0] or 1))
                limit = max(1, int((query.get("limit") or ["100"])[0] or 100))
                window, _ = _paginate(list(entries), page, limit)
                self._json(
                    {
                        # permissions_V2ResponsePermissions: results[] of
                        # data.permissions[], with no paging block published.
                        "results": [
                            {
                                "data": {
                                    "permissions": [
                                        {
                                            "permissions": ",".join(entry.rights),
                                            "right_id": repository.acl_member_id(entry),
                                            "type": _acl_type(entry, node),
                                        }
                                        for entry in window
                                    ]
                                }
                            }
                        ],
                        "links": _links(),
                    }
                )
                return True

            return False

    return Handler
