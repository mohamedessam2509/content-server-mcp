"""Connector health.

An agent that cannot tell "the repository is empty" from "the connector is
broken" will confidently tell a user there is nothing there. That is the failure
mode this module exists to prevent, so health is a first-class MCP tool and
resource rather than a log line.

The report is deliberately about *the connector's* ability to answer, with each
check named and independently judged:

======================  ==========================================================
``upstream``            can we reach Content Server and read one node right now
``auth``                is the acting credential accepted
``sync_lag``            how stale is the mirror compared to the configured bounds
``mirror``              does the mirror have content, and did the last pass finish
``upstream_errors``     is the recent error rate normal or degrading
======================  ==========================================================

``status`` is ``ok``, ``degraded`` or ``down``. ``down`` means "do not trust a
negative answer from this connector"; ``degraded`` means "answers may be stale".
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import __version__
from .caller import caller_cache_namespace
from .client import ContentServerClient
from .config import Settings
from .errors import ConnectorError
from .permissions import PermissionMirror
from .store import Store
from .sync import SyncEngine
from .transport import Metrics

logger = logging.getLogger(__name__)

OK = "ok"
DEGRADED = "degraded"
DOWN = "down"
UNKNOWN = "unknown"

EXIT_CODES = {OK: 0, DEGRADED: 1, DOWN: 2, UNKNOWN: 2}

# How long a readiness verdict is reused. A readiness probe is usually polled every
# few seconds by an orchestrator, and each check costs an upstream round trip, so
# the answer is cached for a moment rather than recomputed per probe.
READINESS_CACHE_SECONDS = 5.0

# How many callers' verdicts are held at once in per-caller mode. The cache is keyed
# by caller, and callers arrive from outside, so it is bounded rather than left to
# grow with the number of tickets the listener has ever seen.
READINESS_CACHE_MAX_CALLERS = 64


@dataclass
class Check:
    name: str
    status: str
    detail: str
    latency_ms: float | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"name": self.name, "status": self.status, "detail": self.detail}
        if self.latency_ms is not None:
            payload["latency_ms"] = round(self.latency_ms, 1)
        if self.data:
            payload["data"] = self.data
        return payload


class HealthService:
    def __init__(
        self,
        settings: Settings,
        client: ContentServerClient,
        store: Store,
        sync: SyncEngine,
        *,
        mirror: PermissionMirror | None = None,
        metrics: Metrics | None = None,
    ) -> None:
        self.settings = settings
        self.client = client
        self.store = store
        self.sync = sync
        self.mirror = mirror
        self.metrics = metrics or client.transport.metrics
        # One verdict per caller: a verdict computed with one caller's credential says
        # nothing about another's, so the key is the caller's cache namespace (``None``
        # for a single-identity deployment, which has exactly one).
        self._readiness: dict[str | None, tuple[float, dict[str, Any]]] = {}

    def check(self, *, deep: bool = False) -> dict[str, Any]:
        checks: list[Check] = []
        upstream_status = OK

        probe: dict[str, Any] = {}
        latency_ms: float | None = None
        try:
            probe = self.client.ping()
            latency_ms = self.client.transport.metrics.snapshot()["latency_ms"].get("last")
            checks.append(
                Check(
                    name="upstream",
                    status=OK,
                    detail=f"read node {probe['probe_node_id']} ({probe['probe_node_name']})",
                    latency_ms=latency_ms,
                    data={"base_url": self.settings.base_url},
                )
            )
            checks.append(
                Check(
                    name="auth",
                    status=OK,
                    detail=f"{self.settings.auth_mode} authentication accepted",
                )
            )
        except ConnectorError as exc:
            upstream_status = DOWN
            checks.append(
                Check(
                    name="upstream",
                    status=DOWN,
                    detail=f"{exc.code}: {exc.message}",
                    data={"base_url": self.settings.base_url, "hint": exc.hint or ""},
                )
            )
            auth_related = exc.code in {
                "upstream_auth_failed",
                "identity_unresolved",
                "config_error",
            }
            checks.append(
                Check(
                    name="auth",
                    status=DOWN if auth_related else UNKNOWN,
                    detail=(
                        f"{exc.code}: {exc.message}"
                        if auth_related
                        else "not determined: upstream is unreachable"
                    ),
                )
            )

        if self.settings.per_caller_identity:
            # There is no mirror in per-caller mode: the process holds no credential,
            # so nothing syncs and every read is live. Judging mirror freshness here
            # would report a working connector as permanently degraded.
            checks.append(
                Check(
                    name="mirror",
                    status=OK,
                    detail="not used in per-caller mode: every read is live and authorized "
                    "as the caller",
                    data={"per_caller_identity": True},
                )
            )
        else:
            checks.append(self._sync_lag_check())
            checks.append(self._sync_roots_check())
            checks.append(self._mirror_check())
        checks.append(self._error_rate_check())

        if deep and upstream_status == OK:
            checks.append(self._deep_check())
        # The overall status is computed last, after every check that will be in
        # the report. Computing it before the deep check meant a deep read that
        # failed could still leave the report saying "ok": the one check whose
        # whole purpose is to catch a server that answers a probe and refuses real
        # work was appended after the verdict had already been taken.
        status = _overall(checks)

        report: dict[str, Any] = {
            "status": status,
            "exit_code": EXIT_CODES[status],
            "connector_version": __version__,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "checks": [check.to_dict() for check in checks],
            "connector": {
                "base_url": self.settings.base_url,
                "auth_mode": self.settings.auth_mode,
                "permission_mode": self.settings.permission_mode,
                "identity": self.settings.identity.to_dict(),
                "read_only": True,
            },
            "sync": self.sync.status(),
            "transport": self.metrics.snapshot(),
        }
        return report

    def caller_report(self, *, deep: bool = False) -> dict[str, Any]:
        """The same verdict, stripped of what describes the deployment.

        A caller needs to know whether to trust a negative answer, so it gets the
        overall status and one line per check. It does not need - and in a shared
        deployment must not receive - the probe node's id and name, the mirror's node
        counts, cursors and pass records, or the transport's request and failure
        totals: those describe the operator's installation, not the caller's access,
        and they were handed to any caller that asked. The operator's own report
        (``check``) is reachable from the CLI, on the operator's host.
        """
        return _caller_view(self.check(deep=deep))

    def readiness(self) -> dict[str, Any]:
        """Whether this connector can serve trustworthy answers right now.

        Liveness and readiness are different questions and a probe that conflates
        them is worse than no probe: a process that answers HTTP is alive whether or
        not its mirror is current, and reporting "healthy" for a connector whose
        answers are stale is how an agent ends up telling someone the repository has
        nothing on a topic. So readiness is its own verdict, computed from the same
        checks as :meth:`check` and true only when the overall status is ``ok``.

        It is cached briefly: an orchestrator polls it every few seconds and every
        computation is an upstream round trip.

        The cache is per caller, not per process. Readiness is computed with the
        credential of the request that asked, so a single process-wide entry let one
        caller's probe answer another's: with per-caller identity on, caller B was
        handed a verdict computed from caller A's ticket - a readiness claim about
        somebody else's access. A keyed cache keeps the saving and removes the leak.
        """
        now = time.monotonic()
        key = caller_cache_namespace() if self.settings.per_caller_identity else None
        cached = self._readiness.get(key)
        if cached is not None and now - cached[0] < READINESS_CACHE_SECONDS:
            return cached[1]
        report = self.check(deep=False)
        failing = [check for check in report["checks"] if check["status"] != OK]
        verdict: dict[str, Any] = {
            "ready": report["status"] == OK,
            "status": report["status"],
            "checked_at": report["checked_at"],
            # The reason is built from the caller-facing line for each failing check,
            # not from the operator's detail: a probe anyone can call was handing out
            # the probe node's id, the base URL and upstream error text.
            "reason": (
                "; ".join(f"{check['name']}: {_caller_detail(check)}" for check in failing)
                or "every check passed"
            ),
        }
        self._remember_readiness(key, now, verdict)
        return verdict

    def invalidate_readiness(self) -> None:
        """Drop every cached readiness verdict after something changed them."""
        self._readiness.clear()

    def _remember_readiness(self, key: str | None, now: float, verdict: dict[str, Any]) -> None:
        self._readiness[key] = (now, verdict)
        while len(self._readiness) > READINESS_CACHE_MAX_CALLERS:
            oldest = min(self._readiness, key=lambda item: self._readiness[item][0])
            if oldest == key:
                break
            self._readiness.pop(oldest, None)

    # ---- individual checks --------------------------------------------

    def _sync_lag_check(self) -> Check:
        status = self.sync.status()
        lag = status.get("lag_seconds")
        data = {
            "lag_seconds": lag,
            "warn_after": self.settings.sync_lag_warn_seconds,
            "fail_after": self.settings.sync_lag_fail_seconds,
            "last_ok_at": status.get("last_ok_at"),
        }
        if lag is None:
            return Check(
                name="sync_lag",
                status=DEGRADED,
                detail="no completed sync pass yet; the mirror is empty and answers will be missing",
                data=data,
            )
        lag_value = float(lag)
        if lag_value > self.settings.sync_lag_fail_seconds:
            return Check(
                name="sync_lag",
                status=DOWN,
                detail=f"mirror is {int(lag_value)}s stale, past the {self.settings.sync_lag_fail_seconds}s limit",
                data=data,
            )
        if lag_value > self.settings.sync_lag_warn_seconds:
            return Check(
                name="sync_lag",
                status=DEGRADED,
                detail=f"mirror is {int(lag_value)}s stale, past the {self.settings.sync_lag_warn_seconds}s warning",
                data=data,
            )
        return Check(
            name="sync_lag", status=OK, detail=f"mirror is {int(lag_value)}s stale", data=data
        )

    def _sync_roots_check(self) -> Check:
        """Are the configured roots being read at all?

        A root that keeps failing stalls the delta (the cursor does not advance) and
        used to do so silently: health said "degraded" about lag without saying
        which root to fix. This names them and the command that reconciles them.
        """
        stalled = self.sync.stalled_roots()
        reconcile = self.sync.status().get("reconcile_requested_at")
        data: dict[str, Any] = {"stalled_roots": stalled, "reconcile_requested_at": reconcile}
        if stalled:
            roots = ", ".join(str(item["root"]) for item in stalled)
            return Check(
                name="sync_roots",
                status=DEGRADED,
                detail=(
                    f"sync root(s) {roots} keep failing, so the mirror is stale for them; "
                    "run `content-server-mcp sync --reconcile` once they are reachable"
                ),
                data=data,
            )
        return Check(
            name="sync_roots",
            status=OK,
            detail=f"{len(self.settings.sync_roots)} configured root(s) reading normally",
            data=data,
        )

    def _mirror_check(self) -> Check:
        status = self.sync.status()
        counts = status["mirror"]
        last_pass = status.get("last_pass") or {}
        data = {
            "nodes": counts["nodes"],
            "live": counts["live"],
            "deleted": counts["deleted"],
            "last_pass_complete": last_pass.get("complete"),
            "failed_passes": status.get("failed_passes", 0),
        }
        if counts["live"] == 0:
            return Check(
                name="mirror",
                status=DEGRADED,
                detail="mirror holds no live nodes; cs_local_search will return nothing",
                data=data,
            )
        if last_pass and not last_pass.get("complete"):
            return Check(
                name="mirror",
                status=DEGRADED,
                detail="the last sync pass did not complete; deletions may not have propagated",
                data=data,
            )
        return Check(
            name="mirror",
            status=OK,
            detail=f"mirror holds {counts['live']} live nodes ({counts['deleted']} tombstones)",
            data=data,
        )

    def _error_rate_check(self) -> Check:
        snapshot = self.metrics.snapshot()
        requests = snapshot["requests"]
        failures = snapshot["failures"]
        rate = (failures / requests) if requests else 0.0
        data = {
            "requests": requests,
            "failures": failures,
            "failure_rate": round(rate, 3),
            "retries": snapshot["retries"],
            "last_error": snapshot["last_error"],
        }
        if requests >= 5 and rate >= 0.5:
            return Check(
                name="upstream_errors",
                status=DEGRADED,
                detail=f"{failures} of {requests} upstream requests failed",
                data=data,
            )
        return Check(
            name="upstream_errors",
            status=OK,
            detail=f"{failures} failures in {requests} upstream requests",
            data=data,
        )

    def _deep_check(self) -> Check:
        """One extra round trip: versions of the probe node.

        ``deep`` exists because a reachable server that refuses every real
        operation (licence expired, module disabled) still answers a node read.
        """
        try:
            history = self.client.list_versions(self.settings.sync_roots[0])
        except ConnectorError as exc:
            return Check(
                name="deep_read",
                status=DEGRADED,
                detail=f"version listing failed: {exc.code}: {exc.message}",
            )
        versions = history.versions
        if not history.complete:
            # The deep read exists to prove the server does real work. A listing that
            # cannot see the end of the history is a partial answer - the newest version
            # is not established - so the probe did not get what it came for and must not
            # report the connector healthy on the strength of it.
            return Check(
                name="deep_read",
                status=DEGRADED,
                detail=(
                    f"version listing returned {len(versions)} entries but the history is "
                    "incomplete" + (f": {history.reason}" if history.reason else "")
                ),
                data={"version_count": len(versions), "complete": False},
            )
        return Check(
            name="deep_read",
            status=OK,
            detail=f"version listing returned {len(versions)} entries",
            data={"version_count": len(versions), "complete": True},
        )


CALLER_DIAGNOSTICS_NOTE = (
    "operator diagnostics (probe node, mirror counts and cursor, pass records, "
    "transport metrics) are not part of this report; the operator reads them with "
    "`content-server-mcp health`"
)


def _caller_view(report: dict[str, Any]) -> dict[str, Any]:
    """What a caller may see of a health report: the verdict and one line per check."""
    return {
        "status": report["status"],
        "exit_code": report["exit_code"],
        "connector_version": report["connector_version"],
        "checked_at": report["checked_at"],
        "checks": [
            {
                "name": check["name"],
                "status": check["status"],
                "detail": _caller_detail(check),
            }
            for check in report["checks"]
        ],
        "connector": {
            "permission_mode": report["connector"]["permission_mode"],
            "read_only": report["connector"]["read_only"],
            "per_caller_identity": bool(report["connector"].get("per_caller_identity", False)),
        },
        "diagnostics": CALLER_DIAGNOSTICS_NOTE,
    }


def _caller_detail(check: dict[str, Any]) -> str:
    """One check, described without naming the deployment's internals."""
    name = check["name"]
    status = check["status"]
    data = check.get("data") or {}
    if name == "upstream":
        if status == OK:
            return "upstream reachable"
        return f"upstream unreachable ({check['detail'].split(':')[0].strip()})"
    if name == "auth":
        if status == OK:
            return "authentication accepted"
        if status == UNKNOWN:
            return "not determined: upstream is unreachable"
        return f"authentication not accepted ({check['detail'].split(':')[0].strip()})"
    if name == "sync_lag":
        lag = data.get("lag_seconds")
        if lag is None:
            return "no completed sync pass yet; the mirror is empty and answers will be missing"
        if status == DOWN:
            return f"mirror is {int(float(lag))}s stale, past the freshness limit"
        if status == DEGRADED:
            return f"mirror is {int(float(lag))}s stale, past the freshness warning"
        return f"mirror is {int(float(lag))}s stale"
    if name == "sync_roots":
        if status == OK:
            return "every configured sync root is reading normally"
        return (
            "some configured sync roots keep failing, so the mirror is stale for them; "
            "the operator needs to reconcile them"
        )
    if name == "mirror":
        if data.get("per_caller_identity"):
            return "not used in per-caller mode: every read is live and authorized as the caller"
        if status == OK:
            return "the mirror has content and the last pass completed"
        if check.get("detail", "").startswith("the last sync pass did not complete"):
            return "the last sync pass did not complete; deletions may not have propagated"
        return "mirror holds no live nodes; cs_local_search will return nothing"
    if name == "upstream_errors":
        if status == OK:
            return "upstream error rate is normal"
        return "upstream requests are failing; answers may be missing"
    if name == "deep_read":
        if data.get("complete") is False:
            return (
                "a version listing succeeded but the version history is incomplete, so the "
                "newest version is not established"
            )
        if status == OK:
            return "a version listing succeeded"
        return f"version listing failed ({check['detail'].split(':')[0].strip()})"
    return str(check["detail"])


def _overall(checks: list[Check]) -> str:
    statuses = {check.status for check in checks}
    if DOWN in statuses:
        return DOWN
    if DEGRADED in statuses or UNKNOWN in statuses:
        return DEGRADED
    return OK
