"""Configuration for the connector.

Everything is read from the environment with a ``CSM_`` prefix, so the same
process can run under an MCP client's config block without a config file. A
``.toml`` file is supported for the CLI paths (``--config``), but the file only
ever *adds* to the environment; environment wins, because that is what a
container orchestrator and an MCP client both set.

Nothing in this module logs a secret. ``Settings.redacted()`` is the only
representation that is allowed near a log line or a tool result.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .errors import ConfigError

AuthMode = Literal["ticket", "basic", "bearer", "otds_ticket"]
PermissionMode = Literal["passthrough", "mirror"]
SyncStrategy = Literal["search", "full"]

ENV_PREFIX = "CSM_"

DEFAULT_USER_AGENT = "content-server-mcp/0.1.0"


def _bool(raw: str, *, field_name: str) -> bool:
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{field_name} must be a boolean, got {raw!r}")


def _int(
    raw: str, *, field_name: str, minimum: int | None = None, maximum: int | None = None
) -> int:
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{field_name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{field_name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{field_name} must be <= {maximum}, got {value}")
    return value


def _float(raw: str, *, field_name: str, minimum: float | None = None) -> float:
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{field_name} must be a number, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{field_name} must be >= {minimum}, got {value}")
    return value


def _csv(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def normalize_base_url(raw: str) -> str:
    """Validate a Content Server base URL and strip trailing slashes.

    The base URL is the part *before* ``/api``, and the context path in it is site
    specific, which is why it is configuration rather than a constant: the default
    IIS alias gives ``https://host/OTCS/cs.exe``, the Linux/Tomcat example in the
    installation guide gives ``https://host/otcs/cs``, and the Linux installer's
    default CGI alias is ``livelink``. REST is served by the site's HTTP(S)
    listener (80/443 or its configured port - 2099 is the Content Server service
    port, not the API port). Getting this wrong is the single most common setup
    mistake, so the error says it.
    """
    candidate = raw.strip().rstrip("/")
    if not candidate:
        raise ConfigError("CSM_BASE_URL is empty")
    parts = urlsplit(candidate)
    if parts.scheme not in {"http", "https"}:
        raise ConfigError(
            f"CSM_BASE_URL must start with http:// or https://, got {raw!r}",
            hint="Example: https://cs.example.com/otcs/cs.exe",
        )
    if not parts.netloc:
        raise ConfigError(f"CSM_BASE_URL has no host: {raw!r}")
    if parts.path.rstrip("/").endswith("/api"):
        raise ConfigError(
            "CSM_BASE_URL must not include the /api suffix",
            hint="Use https://cs.example.com/otcs/cs.exe, not .../cs.exe/api.",
        )
    return candidate


# The modified-date clause the incremental pass sends. The 26.4 REST
# specification documents no date-range region at all, so this follows the region
# name and calendar-date form OpenText's own LQL material uses (``OTModifyDate``,
# ``YYYYMMDD``, the ``QLRANGE`` operator) and remains an assumption until a live
# instance confirms it. Override it with CSM_SYNC_DELTA_WHERE once you know what
# your server accepts; ``{from_date}`` and ``{to_date}`` are substituted.
DEFAULT_DELTA_WHERE = '{OTModifyDate:(QLRANGE "{from_date} ~ {to_date}")}'


def _delta_where(raw: str) -> str:
    """Validate a delta where-clause template."""
    template = raw.strip() or DEFAULT_DELTA_WHERE
    for placeholder in ("{from_date}", "{to_date}"):
        if placeholder not in template:
            raise ConfigError(
                f"CSM_SYNC_DELTA_WHERE must contain {placeholder}",
                hint=f"Example: {DEFAULT_DELTA_WHERE}",
            )
    # The template carries LQL braces (``{OTModifyDate:...}``), so it is filled in
    # by substitution rather than str.format: a format call would try to read the
    # region name as a field.
    return template


@dataclass(frozen=True)
class Identity:
    """Whose permissions the connector acts with.

    ``user`` is required for mirror mode: the connector refuses to evaluate an
    ACL for an unknown identity. ``groups`` are the Content Server group names
    the identity belongs to; when empty and mirror mode is on, the connector
    resolves them upstream once at startup.

    ``user_id`` and ``group_ids`` exist because Content Server 26.4 identifies an
    ACL member by id, not by name: ``GET /v2/nodes/{id}/permissions`` returns
    ``right_id`` and no name at all. Matching on the id is exact; matching on a
    name is only possible when something upstream expanded the entry. Both are
    optional, and an identity with neither id still works in passthrough mode.

    ``groups_complete`` says whether the group list is known to be the whole list.
    ``GET /v2/members/memberof`` is paged and publishes no paging block, so a read
    that stops early is indistinguishable from a short list unless it is recorded:
    a mirror matching a partial group list denies access the identity really has,
    and reporting that denial as a fact would be the quiet wrongness this whole
    module exists to avoid.
    """

    user: str | None = None
    groups: tuple[str, ...] = ()
    display_name: str | None = None
    user_id: int | None = None
    group_ids: tuple[int, ...] = ()
    groups_complete: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "user": self.user,
            "groups": list(self.groups),
            "display_name": self.display_name,
            "user_id": self.user_id,
            "group_ids": list(self.group_ids),
            "groups_complete": self.groups_complete,
        }


@dataclass(frozen=True)
class Settings:
    base_url: str
    auth_mode: AuthMode = "ticket"
    permission_mode: PermissionMode = "passthrough"
    identity: Identity = field(default_factory=Identity)

    username: str | None = None
    password: str | None = None
    bearer_token: str | None = None
    otds_url: str | None = None
    otds_client_id: str | None = None
    otds_client_secret: str | None = None
    ticket_header: str = "OTCSTicket"

    per_caller_identity: bool = False

    # Raw ACLs are operator material: they name every member and every right on a
    # node. The default answer to "what may I do here" is the acting identity's own
    # entries plus its effective rights, which is what a See-only caller needs and
    # all it may have.
    expose_raw_acl: bool = False

    verify_tls: bool = True
    ca_bundle: str | None = None
    timeout_seconds: float = 30.0
    # One budget for a whole tool call, across retries, page walks and ACL refreshes.
    # 0 disables it, which is what an operator running a long sync by hand wants.
    operation_deadline_seconds: float = 60.0
    max_retries: int = 4
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 20.0
    user_agent: str = DEFAULT_USER_AGENT

    db_path: str = "content-server-mcp.db"
    sync_strategy: SyncStrategy = "search"
    sync_roots: tuple[int, ...] = (2000,)
    sync_page_size: int = 100
    sync_max_pages_per_pass: int = 500
    sync_interval_seconds: int = 900
    sync_lag_warn_seconds: int = 1800
    sync_lag_fail_seconds: int = 21600
    full_resync_interval_seconds: int = 86400
    sync_delta_where: str = DEFAULT_DELTA_WHERE
    sync_delta_overlap_seconds: int = 300
    sync_writer_lock_seconds: int = 30
    root_failure_threshold: int = 3
    acl_refresh_cooldown_seconds: int = 5
    acl_refresh_budget_per_minute: int = 60

    rendition_cache_dir: str = ""
    rendition_max_bytes: int = 32 * 1024 * 1024
    rendition_mime_allowlist: tuple[str, ...] = (
        "application/pdf",
        "image/png",
        "image/jpeg",
        "text/plain",
        "text/html",
    )
    max_search_limit: int = 100

    log_level: str = "INFO"

    # ---- construction -------------------------------------------------

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        source: Mapping[str, str] = os.environ if env is None else env

        def get(name: str, default: str | None = None) -> str | None:
            return source.get(ENV_PREFIX + name, default)

        base_url = get("BASE_URL")
        if not base_url:
            raise ConfigError(
                "CSM_BASE_URL is required",
                hint="Set it to the Content Server URL before /api, e.g. "
                "https://cs.example.com/otcs/cs.exe",
            )

        auth_mode = (get("AUTH_MODE", "ticket") or "ticket").strip().lower()
        if auth_mode not in {"ticket", "basic", "bearer", "otds_ticket"}:
            raise ConfigError(
                f"CSM_AUTH_MODE must be one of ticket, basic, bearer, otds_ticket, got {auth_mode!r}"
            )

        permission_mode = (get("PERMISSION_MODE", "passthrough") or "passthrough").strip().lower()
        if permission_mode not in {"passthrough", "mirror"}:
            raise ConfigError(
                f"CSM_PERMISSION_MODE must be passthrough or mirror, got {permission_mode!r}"
            )

        strategy = (get("SYNC_STRATEGY", "search") or "search").strip().lower()
        if strategy not in {"search", "full"}:
            raise ConfigError(f"CSM_SYNC_STRATEGY must be search or full, got {strategy!r}")

        roots_raw = get("SYNC_ROOTS", "2000") or "2000"
        roots: list[int] = []
        for chunk in _csv(roots_raw):
            try:
                roots.append(int(chunk))
            except ValueError as exc:
                raise ConfigError(
                    f"CSM_SYNC_ROOTS must be comma separated node ids, got {chunk!r}"
                ) from exc
        if not roots:
            raise ConfigError("CSM_SYNC_ROOTS must contain at least one container node id")

        groups_raw = get("IDENTITY_GROUPS", "") or ""
        user_id_raw = (get("IDENTITY_ID") or "").strip()
        user_id: int | None = None
        if user_id_raw:
            try:
                user_id = int(user_id_raw)
            except ValueError as exc:
                raise ConfigError(
                    f"CSM_IDENTITY_ID must be a Content Server member id, got {user_id_raw!r}"
                ) from exc
        group_ids_raw = get("IDENTITY_GROUP_IDS", "") or ""
        group_ids: list[int] = []
        for chunk in _csv(group_ids_raw):
            try:
                group_ids.append(int(chunk))
            except ValueError as exc:
                raise ConfigError(
                    f"CSM_IDENTITY_GROUP_IDS must be comma separated member ids, got {chunk!r}"
                ) from exc
        identity = Identity(
            user=(get("IDENTITY_USER") or None),
            groups=_csv(groups_raw),
            display_name=(get("IDENTITY_DISPLAY_NAME") or None),
            user_id=user_id,
            group_ids=tuple(group_ids),
        )

        mime_raw = get("RENDITION_MIME_ALLOWLIST")
        allowlist = (
            _csv(mime_raw)
            if mime_raw
            else (
                "application/pdf",
                "image/png",
                "image/jpeg",
                "text/plain",
                "text/html",
            )
        )

        cache_dir = get("RENDITION_CACHE_DIR")
        if not cache_dir:
            cache_dir = str(Path("~").expanduser() / ".cache" / "content-server-mcp" / "renditions")

        settings = cls(
            base_url=normalize_base_url(base_url),
            auth_mode=auth_mode,  # type: ignore[arg-type]
            permission_mode=permission_mode,  # type: ignore[arg-type]
            identity=identity,
            username=get("USERNAME") or None,
            password=get("PASSWORD") or None,
            bearer_token=get("BEARER_TOKEN") or None,
            otds_url=(get("OTDS_URL") or None),
            otds_client_id=(get("OTDS_CLIENT_ID") or None),
            otds_client_secret=(get("OTDS_CLIENT_SECRET") or None),
            ticket_header=get("TICKET_HEADER", "OTCSTicket") or "OTCSTicket",
            per_caller_identity=_bool(
                get("PER_CALLER_IDENTITY", "false") or "false",
                field_name="CSM_PER_CALLER_IDENTITY",
            ),
            expose_raw_acl=_bool(
                get("EXPOSE_RAW_ACL", "false") or "false", field_name="CSM_EXPOSE_RAW_ACL"
            ),
            verify_tls=_bool(get("VERIFY_TLS", "true") or "true", field_name="CSM_VERIFY_TLS"),
            ca_bundle=(get("CA_BUNDLE") or None),
            timeout_seconds=_float(
                get("TIMEOUT_SECONDS", "30") or "30", field_name="CSM_TIMEOUT_SECONDS", minimum=1.0
            ),
            operation_deadline_seconds=_float(
                get("OPERATION_DEADLINE_SECONDS", "60") or "60",
                field_name="CSM_OPERATION_DEADLINE_SECONDS",
                minimum=0.0,
            ),
            max_retries=_int(
                get("MAX_RETRIES", "4") or "4", field_name="CSM_MAX_RETRIES", minimum=0, maximum=10
            ),
            backoff_base_seconds=_float(
                get("BACKOFF_BASE_SECONDS", "0.5") or "0.5",
                field_name="CSM_BACKOFF_BASE_SECONDS",
                minimum=0.0,
            ),
            backoff_max_seconds=_float(
                get("BACKOFF_MAX_SECONDS", "20") or "20",
                field_name="CSM_BACKOFF_MAX_SECONDS",
                minimum=0.0,
            ),
            user_agent=get("USER_AGENT", DEFAULT_USER_AGENT) or DEFAULT_USER_AGENT,
            db_path=get("DB_PATH", "content-server-mcp.db") or "content-server-mcp.db",
            sync_strategy=strategy,  # type: ignore[arg-type]
            sync_roots=tuple(roots),
            sync_page_size=_int(
                get("SYNC_PAGE_SIZE", "100") or "100",
                field_name="CSM_SYNC_PAGE_SIZE",
                minimum=1,
                maximum=1000,
            ),
            sync_max_pages_per_pass=_int(
                get("SYNC_MAX_PAGES_PER_PASS", "500") or "500",
                field_name="CSM_SYNC_MAX_PAGES_PER_PASS",
                minimum=1,
            ),
            sync_interval_seconds=_int(
                get("SYNC_INTERVAL_SECONDS", "900") or "900",
                field_name="CSM_SYNC_INTERVAL_SECONDS",
                minimum=0,
            ),
            sync_lag_warn_seconds=_int(
                get("SYNC_LAG_WARN_SECONDS", "1800") or "1800",
                field_name="CSM_SYNC_LAG_WARN_SECONDS",
                minimum=0,
            ),
            sync_lag_fail_seconds=_int(
                get("SYNC_LAG_FAIL_SECONDS", "21600") or "21600",
                field_name="CSM_SYNC_LAG_FAIL_SECONDS",
                minimum=0,
            ),
            sync_delta_where=_delta_where(
                get("SYNC_DELTA_WHERE", DEFAULT_DELTA_WHERE) or DEFAULT_DELTA_WHERE
            ),
            sync_delta_overlap_seconds=_int(
                get("SYNC_DELTA_OVERLAP_SECONDS", "300") or "300",
                field_name="CSM_SYNC_DELTA_OVERLAP_SECONDS",
                minimum=0,
            ),
            acl_refresh_cooldown_seconds=_int(
                get("ACL_REFRESH_COOLDOWN_SECONDS", "5") or "5",
                field_name="CSM_ACL_REFRESH_COOLDOWN_SECONDS",
                minimum=0,
            ),
            acl_refresh_budget_per_minute=_int(
                get("ACL_REFRESH_BUDGET_PER_MINUTE", "60") or "60",
                field_name="CSM_ACL_REFRESH_BUDGET_PER_MINUTE",
                minimum=1,
            ),
            root_failure_threshold=_int(
                get("ROOT_FAILURE_THRESHOLD", "3") or "3",
                field_name="CSM_ROOT_FAILURE_THRESHOLD",
                minimum=1,
            ),
            sync_writer_lock_seconds=_int(
                get("SYNC_WRITER_LOCK_SECONDS", "30") or "30",
                field_name="CSM_SYNC_WRITER_LOCK_SECONDS",
                minimum=0,
            ),
            full_resync_interval_seconds=_int(
                get("FULL_RESYNC_INTERVAL_SECONDS", "86400") or "86400",
                field_name="CSM_FULL_RESYNC_INTERVAL_SECONDS",
                minimum=0,
            ),
            rendition_cache_dir=cache_dir,
            rendition_max_bytes=_int(
                get("RENDITION_MAX_BYTES", str(32 * 1024 * 1024)) or "33554432",
                field_name="CSM_RENDITION_MAX_BYTES",
                minimum=1024,
            ),
            rendition_mime_allowlist=allowlist,
            max_search_limit=_int(
                get("MAX_SEARCH_LIMIT", "100") or "100",
                field_name="CSM_MAX_SEARCH_LIMIT",
                minimum=1,
                maximum=1000,
            ),
            log_level=(get("LOG_LEVEL", "INFO") or "INFO").upper(),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        """Fail fast on combinations that would silently misbehave."""
        if (
            self.auth_mode in {"ticket", "basic"}
            and not self.per_caller_identity
            and not (self.username and self.password)
        ):
            raise ConfigError(
                f"CSM_AUTH_MODE={self.auth_mode} needs CSM_USERNAME and CSM_PASSWORD",
                hint="For a service-to-service setup use CSM_AUTH_MODE=bearer with an OTDS token.",
            )
        if self.auth_mode == "bearer" and not (
            self.bearer_token or (self.otds_client_id and self.otds_client_secret)
        ):
            raise ConfigError(
                "CSM_AUTH_MODE=bearer needs CSM_BEARER_TOKEN, or CSM_OTDS_CLIENT_ID + CSM_OTDS_CLIENT_SECRET",
            )
        if self.auth_mode == "otds_ticket" and not (
            self.otds_url and self.username and self.password
        ):
            raise ConfigError(
                "CSM_AUTH_MODE=otds_ticket needs CSM_OTDS_URL, CSM_USERNAME and CSM_PASSWORD"
            )
        if self.permission_mode == "mirror" and not self.identity.user:
            raise ConfigError(
                "CSM_PERMISSION_MODE=mirror needs CSM_IDENTITY_USER",
                hint="Mirroring evaluates ACLs locally, so it must know whose permissions to "
                "evaluate. Set CSM_IDENTITY_USER or switch to passthrough.",
            )
        if self.expose_raw_acl and self.permission_mode == "mirror":
            raise ConfigError(
                "CSM_EXPOSE_RAW_ACL=true is not available in mirror mode",
                hint="A mirror serves callers who are not the operator, and a raw ACL names "
                "every member and right on the node. The permission read reports the acting "
                "identity's own entries instead. Raw ACLs are for a single-identity "
                "passthrough deployment whose operator is the caller.",
            )
        if self.per_caller_identity and self.permission_mode == "mirror":
            raise ConfigError(
                "CSM_PER_CALLER_IDENTITY cannot be combined with CSM_PERMISSION_MODE=mirror",
                hint="Per-caller identity authorizes each request as the caller, so Content "
                "Server enforces access. Mirror mode instead evaluates one named identity's "
                "ACLs locally; combining them would gate on one identity while the upstream "
                "call acted as another. Use passthrough for per-caller identity.",
            )
        if self.per_caller_identity and self.auth_mode != "ticket":
            raise ConfigError(
                "CSM_PER_CALLER_IDENTITY needs CSM_AUTH_MODE=ticket",
                hint="The caller supplies a Content Server ticket in the "
                "OTCSTicket header; a username/password, bearer token or OTDS login "
                "belongs to the process, not to the caller.",
            )
        if self.sync_lag_fail_seconds <= self.sync_lag_warn_seconds:
            raise ConfigError(
                "CSM_SYNC_LAG_FAIL_SECONDS must be greater than CSM_SYNC_LAG_WARN_SECONDS"
            )

    # ---- presentation -------------------------------------------------

    def redacted(self) -> dict[str, Any]:
        """The only safe shape to log or return. Secrets become booleans."""

        def present(value: str | None) -> str | None:
            return "<set>" if value else None

        return {
            "base_url": self.base_url,
            "auth_mode": self.auth_mode,
            "permission_mode": self.permission_mode,
            "identity": self.identity.to_dict(),
            "username": present(self.username),
            "password": present(self.password),
            "bearer_token": present(self.bearer_token),
            "otds_url": self.otds_url,
            "otds_client_id": present(self.otds_client_id),
            "otds_client_secret": present(self.otds_client_secret),
            "ticket_header": self.ticket_header,
            "per_caller_identity": self.per_caller_identity,
            "expose_raw_acl": self.expose_raw_acl,
            "verify_tls": self.verify_tls,
            "ca_bundle": self.ca_bundle,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "db_path": self.db_path,
            "sync_strategy": self.sync_strategy,
            "sync_roots": list(self.sync_roots),
            "sync_page_size": self.sync_page_size,
            "sync_interval_seconds": self.sync_interval_seconds,
            "sync_delta_where": self.sync_delta_where,
            "sync_delta_overlap_seconds": self.sync_delta_overlap_seconds,
            "sync_writer_lock_seconds": self.sync_writer_lock_seconds,
            "root_failure_threshold": self.root_failure_threshold,
            "acl_refresh_cooldown_seconds": self.acl_refresh_cooldown_seconds,
            "acl_refresh_budget_per_minute": self.acl_refresh_budget_per_minute,
            "rendition_cache_dir": self.rendition_cache_dir,
            "rendition_max_bytes": self.rendition_max_bytes,
            "rendition_mime_allowlist": list(self.rendition_mime_allowlist),
            "max_search_limit": self.max_search_limit,
            "log_level": self.log_level,
        }

    def with_overrides(self, **kwargs: Any) -> Settings:
        return replace(self, **kwargs)


def load_settings(env: Mapping[str, str] | None = None, config_file: str | None = None) -> Settings:
    """Build settings from a TOML file (optional) and the environment.

    The file is a convenience for CLI use; it is read with ``tomllib`` on 3.11+
    and ``tomli``-free on 3.10 by falling back to a tiny parser for the flat
    ``key = "value"`` shape this project needs. Env always wins.
    """
    merged: dict[str, str] = {}
    if config_file:
        merged.update(_read_toml_flat(Path(config_file)))
    if env is None:
        merged.update(os.environ)
    else:
        merged.update(env)
    return Settings.from_env(merged)


def _read_toml_flat(path: Path) -> dict[str, str]:
    try:
        import tomllib  # type: ignore[import-not-found]
    except ModuleNotFoundError:  # Python 3.10
        return _read_flat_config(path)
    with path.open("rb") as handle:
        data = tomllib.load(handle)
    flat: dict[str, str] = {}
    for key, value in data.items():
        if isinstance(value, bool):
            flat[ENV_PREFIX + key.upper()] = "true" if value else "false"
        elif isinstance(value, (int, float, str)):
            flat[ENV_PREFIX + key.upper()] = str(value)
        elif isinstance(value, list):
            flat[ENV_PREFIX + key.upper()] = ",".join(str(item) for item in value)
    return flat


def _read_flat_config(path: Path) -> dict[str, str]:
    """Minimal ``KEY = value`` reader for Python 3.10, where tomllib is absent."""
    flat: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        cleaned = value.strip()
        if cleaned.startswith("[") and cleaned.endswith("]"):
            # Inline lists ("SYNC_ROOTS = [2000, 2001]") become the comma
            # separated form the environment uses.
            items = [item.strip().strip('"').strip("'") for item in cleaned[1:-1].split(",")]
            cleaned = ",".join(item for item in items if item)
        else:
            cleaned = cleaned.strip('"').strip("'")
        flat[ENV_PREFIX + key.strip().upper()] = cleaned
    return flat
