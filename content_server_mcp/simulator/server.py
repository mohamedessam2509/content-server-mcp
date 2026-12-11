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
    name: str
    kind: str  # user | group | public
    rights: tuple[str, ...]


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


class Repository:
    """The simulated content repository."""

    def __init__(self) -> None:
        self.nodes: dict[int, SimNode] = {}
        self.users: dict[str, tuple[str, tuple[str, ...]]] = {}  # user -> (password, groups)
        self.audit: list[AuditEvent] = []
        self.tickets: dict[str, str] = {}
        self._lock = threading.Lock()

    # ---- setup --------------------------------------------------------

    def add_user(self, name: str, password: str, groups: tuple[str, ...] = ()) -> None:
        self.users[name] = (password, groups)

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

    def children(self, node_id: int, user: str) -> list[SimNode]:
        kids = [node for node in self.nodes.values() if node.parent_id == node_id]
        return sorted(
            (node for node in kids if self.can(user, node.id)), key=lambda node: node.name
        )

    def subtree(self, node_id: int, user: str) -> list[SimNode]:
        found: list[SimNode] = []
        for node in self.children(node_id, user):
            found.append(node)
            if node.container:
                found.extend(self.subtree(node.id, user))
        return found

    def search(
        self,
        *,
        user: str,
        query: str | None = None,
        where: str | None = None,
        region: int | None = None,
    ) -> list[SimNode]:
        candidates = list(self.nodes.values()) if region is None else self.subtree(region, user)
        if region is not None:
            candidates = [self.nodes[region], *candidates] if region in self.nodes else candidates
        results: list[SimNode] = []
        since: str | None = None
        name_like: str | None = None
        if where:
            match = re.search(r"\{OTModifiedDate:([^}]*)\}", where)
            if match:
                since = match.group(1).split("..")[0].strip() or None
            name_match = re.search(r"\{OTName:([^}]*)\}", where)
            if name_match:
                name_like = name_match.group(1).strip().strip("*").lower()
        for node in candidates:
            if not self.can(user, node.id):
                continue
            if since and node.modified_at < since:
                continue
            if name_like and name_like not in node.name.lower():
                continue
            if query:
                haystack = f"{node.name} {node.description or ''}".lower()
                if query.lower() not in haystack:
                    continue
            results.append(node)
        return sorted(results, key=lambda node: node.modified_at)


def _paginate(items: list[Any], page: int, limit: int) -> tuple[list[Any], bool]:
    start = (page - 1) * limit
    window = items[start : start + limit]
    return window, start + limit < len(items)


def node_payload(
    node: SimNode,
    *,
    include_permissions: bool = False,
    acl: tuple[AclEntry, ...] | None = None,
) -> dict[str, Any]:
    properties: dict[str, Any] = {
        "id": node.id,
        "name": node.name,
        "type": node.type,
        "subtype": node.subtype,
        "parent_id": node.parent_id,
        "container": node.container,
        "owner": node.owner,
        "modify_date": node.modified_at,
        "create_date": node.created_at,
        "version_count": len(node.versions),
    }
    if node.mime_type:
        properties["mime_type"] = node.mime_type
    if node.size is not None:
        properties["size"] = node.size
    if node.description:
        properties["description"] = node.description
    payload: dict[str, Any] = {"properties": properties}
    if include_permissions:
        # Content Server reports the *effective* ACL on the node, including what
        # it inherited from its parent; mirroring that is what makes local
        # evaluation match upstream.
        entries = node.acl if acl is None else acl
        payload["permissions"] = [
            {"name": entry.name, "type": entry.kind, "permissions": list(entry.rights)}
            for entry in entries
        ]
    return payload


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
            if path == "/api/v2/me":
                self._handle_me()
                return
            if path.startswith("/api/"):
                user = self._user()
                if user is None:
                    self._error(401, "not authenticated")
                    return
                if self._handle_node_route(path, query, user):
                    return
                self._error(404, f"no such endpoint: {path}")
                return
            self._error(404, f"no such endpoint: {path}")

        # ---- handlers ---------------------------------------------

        def _handle_auth(self) -> None:
            form = self._read_form()
            username = (form.get("username") or [""])[0]
            password = (form.get("password") or [""])[0]
            entry = server.repository.users.get(username)
            if entry is None or entry[0] != password:
                self._error(401, "invalid credentials")
                return
            ticket = f"tkt-{username}-{int(time.time() * 1000)}"
            server.repository.tickets[ticket] = username
            self._json({"ticket": ticket})

        def _handle_me(self) -> None:
            user = self._user()
            if user is None:
                self._error(401, "not authenticated")
                return
            groups = list(server.repository.groups_for(user))
            self._json(
                {
                    "results": {
                        "data": {
                            "properties": {
                                "id": 1,
                                "name": user,
                                "display_name": user.title(),
                                "groups": groups,
                            }
                        }
                    }
                }
            )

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
            page = int((params.get("page") or ["1"])[0])
            limit = int((params.get("limit") or ["25"])[0])
            text = (params.get("query") or [""])[0] or None
            where = (params.get("where") or [""])[0] or None
            region_raw = (params.get("regions") or [""])[0] or None
            region = None
            if region_raw:
                match = re.search(r"\{OTDataID:(\d+)\}", region_raw)
                if match:
                    region = int(match.group(1))
            if region is not None and region not in server.repository.nodes:
                self._error(404, f"region {region} not found")
                return
            results = server.repository.search(user=user, query=text, where=where, region=region)
            window, has_more = _paginate(results, page, limit)
            links = [{"rel": "next", "href": f"?page={page + 1}&limit={limit}"}] if has_more else []
            self._json(
                {
                    "results": {
                        "collection": [node_payload(node) for node in window],
                        "total": len(results),
                        "links": links,
                    }
                }
            )

        def _handle_node_route(self, path: str, query: dict[str, list[str]], user: str) -> bool:
            repository = server.repository
            fields = query.get("fields") or []
            include_permissions = "permissions" in fields

            match = re.fullmatch(r"/api/v2/nodes/(\d+)", path)
            if match:
                node_id = int(match.group(1))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                self._json(
                    {
                        "results": {
                            "data": node_payload(
                                node,
                                include_permissions=include_permissions,
                                acl=repository.effective_acl(node_id),
                            )
                        }
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/nodes", path)
            if match:
                node_id = int(match.group(1))
                if node_id not in repository.nodes:
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                page = int((query.get("page") or ["1"])[0])
                limit = int((query.get("limit") or ["100"])[0])
                kids = repository.children(node_id, user)
                window, has_more = _paginate(kids, page, limit)
                links = (
                    [{"rel": "next", "href": f"?page={page + 1}&limit={limit}"}] if has_more else []
                )
                self._json(
                    {
                        "results": {
                            "collection": [node_payload(node) for node in window],
                            "total": len(kids),
                            "links": links,
                        }
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/versions", path)
            if match:
                node_id = int(match.group(1))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                self._json(
                    {
                        "results": {
                            "collection": [
                                {
                                    "properties": {
                                        "version_number": version.version_number,
                                        "name": version.name,
                                        "size": version.size,
                                        "mime_type": version.mime_type,
                                        "created_by": version.created_by,
                                        "modify_date": version.created_at,
                                    },
                                    "renditions": {
                                        "collection": [
                                            {"type": kind, "mime_type": mime, "size": len(payload)}
                                            for kind, (mime, payload) in version.renditions.items()
                                        ]
                                    },
                                }
                                for version in node.versions
                            ],
                            "total": len(node.versions),
                        }
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/versions/(\d+)/renditions", path)
            if match:
                node_id, version_number = int(match.group(1)), int(match.group(2))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id, SEE_CONTENTS):
                    self._error(403, "access denied")
                    return True
                version = next(
                    (item for item in node.versions if item.version_number == version_number), None
                )
                if version is None:
                    self._error(404, "version not found")
                    return True
                self._json(
                    {
                        "results": {
                            "collection": [
                                {"type": kind, "mime_type": mime, "size": len(payload)}
                                for kind, (mime, payload) in version.renditions.items()
                            ]
                        }
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/versions/(\d+)/renditions/content", path)
            if match:
                node_id, version_number = int(match.group(1)), int(match.group(2))
                node = repository.nodes.get(node_id)
                if node is None:
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id, SEE_CONTENTS):
                    self._error(403, "access denied")
                    return True
                version = next(
                    (item for item in node.versions if item.version_number == version_number), None
                )
                if version is None:
                    self._error(404, "version not found")
                    return True
                kind = (query.get("rendition_type") or [""])[0]
                if kind not in version.renditions:
                    self._error(404, f"rendition {kind!r} not found")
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
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                since = (query.get("where_audit_date_start") or [""])[0]
                events = [
                    event
                    for event in repository.audit
                    if event.node_id == node_id and (not since or event.occurred_at >= since)
                ]
                self._json(
                    {
                        "results": {
                            "collection": [
                                {
                                    "type": event.event_type,
                                    "audit_date": event.occurred_at,
                                    "user_name": event.user,
                                }
                                for event in events
                            ]
                        }
                    }
                )
                return True

            match = re.fullmatch(r"/api/v2/nodes/(\d+)/permissions", path)
            if match:
                node_id = int(match.group(1))
                if node_id not in repository.nodes:
                    self._error(404, "node not found")
                    return True
                if not repository.can(user, node_id):
                    self._error(403, "access denied")
                    return True
                self._json(
                    {
                        "results": {
                            "collection": [
                                {
                                    "name": entry.name,
                                    "type": entry.kind,
                                    "permissions": list(entry.rights),
                                }
                                for entry in repository.effective_acl(node_id)
                            ]
                        }
                    }
                )
                return True

            return False

    return Handler
