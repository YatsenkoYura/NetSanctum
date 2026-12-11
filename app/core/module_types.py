"""Stable declarative types available to module manifests."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

MODULE_API_VERSION = 1
MODULE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
INTEGRATION_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]*\.v[1-9][0-9]*$")
UI_EXTENSION_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]*$")
HOST_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")
MIGRATION_REVISION_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
TABLE_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]*$")
SHARE_PATH_PARAMETER_PATTERN = re.compile(r"^\{([a-z][a-z0-9_]*)\}$")


def _validate_object_path(path: str, label: str) -> None:
    module_path, separator, attribute = path.partition(":")
    if not separator or not module_path or not attribute:
        raise ValueError(f"{label} must use 'module:attribute' syntax: {path!r}")


class IntegrationEffect(StrEnum):
    """Semantic effect of an integration invocation."""

    READ = "read"
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    EXECUTE = "execute"


@dataclass(frozen=True, slots=True)
class IntegrationEffects:
    """Machine-readable safety metadata asserted by an integration provider.

    ``reversible`` tells the caller the change can be undone and ``undo_integration``
    names the integration that performs the undo. Reversibility never blocks a call:
    the agent may act on its own, and the application offers the undo afterwards.
    """

    effect: IntegrationEffect = IntegrationEffect.EXECUTE
    external_io: bool = False
    idempotent: bool = False
    reversible: bool = False
    undo_integration: str | None = None


@dataclass(frozen=True, slots=True)
class IntegrationSpec:
    """A versioned operation implemented by a module."""

    id: str
    handler: str
    request_model: str
    result_model: str
    description: str = ""
    contract: str | None = None
    resource_handler: str | None = None
    resource_request_model: str | None = None
    effects: IntegrationEffects = IntegrationEffects()
    # Tables of the provider this answer is built from. A consumer that keeps a
    # copy (the search index) refreshes it when one of them changes, and learns
    # the names from here instead of knowing another module's schema.
    source_tables: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not INTEGRATION_ID_PATTERN.fullmatch(self.id):
            raise ValueError(f"Invalid versioned integration id: {self.id!r}")
        if len(self.description) > 500:
            raise ValueError("Integration description must not exceed 500 characters")
        _validate_object_path(self.handler, "Integration handler")
        _validate_object_path(self.request_model, "Integration request model")
        _validate_object_path(self.result_model, "Integration result model")
        if self.contract and not INTEGRATION_ID_PATTERN.fullmatch(self.contract):
            raise ValueError(f"Invalid versioned integration contract: {self.contract!r}")
        if bool(self.resource_handler) != bool(self.resource_request_model):
            raise ValueError("Integration resource handler and request model must be declared together")
        if self.resource_handler:
            assert self.resource_request_model is not None
            _validate_object_path(self.resource_handler, "Integration resource handler")
            _validate_object_path(self.resource_request_model, "Integration resource request model")


@dataclass(frozen=True, slots=True)
class UiActionSpec:
    """Structured UI contribution that invokes an integration."""

    id: str
    slot: str
    integration: str
    label_en: str
    label_ru: str
    entity_types: tuple[str, ...] = ()
    order: int = 100

    def __post_init__(self) -> None:
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.id):
            raise ValueError(f"Invalid UI action id: {self.id!r}")
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.slot):
            raise ValueError(f"Invalid UI action slot: {self.slot!r}")
        if not INTEGRATION_ID_PATTERN.fullmatch(self.integration):
            raise ValueError(f"Invalid UI action integration id: {self.integration!r}")
        if not self.label_en.strip() or not self.label_ru.strip():
            raise ValueError(f"UI action {self.id!r} must declare English and Russian labels")


@dataclass(frozen=True, slots=True)
class UiPanelSpec:
    """A template a module puts on another module's page.

    The page offers a named slot and knows nothing of who fills it: the panel's
    module depends on the page, never the other way round. A missing module is an
    empty slot.
    """

    slot: str
    template: str
    order: int = 100

    def __post_init__(self) -> None:
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.slot):
            raise ValueError(f"Invalid UI panel slot: {self.slot!r}")
        if not self.template.endswith(".html") or ".." in self.template or self.template.startswith("/"):
            raise ValueError(f"UI panel template must be package-relative: {self.template!r}")


HTTP_PATH_PATTERN = re.compile(r"/[A-Za-z0-9_./{}-]*\*?(?:/[A-Za-z0-9_./{}-]*)?")


@lru_cache(maxsize=256)
def _compiled_http_path(path: str) -> re.Pattern[str]:
    parts = re.split(r"(\{[a-z_]+\}|\*)", path)
    return re.compile(
        "".join(
            ".*" if part == "*" else "[A-Za-z0-9_-]+" if part.startswith("{") else re.escape(part)
            for part in parts
        ),
        re.DOTALL,
    )


@dataclass(frozen=True, slots=True)
class HttpPathSpec:
    """How the core's HTTP guard treats one of the module's own addresses.

    The guard knows no module address itself. ``{name}`` stands for one path
    segment and ``*`` for any run of characters. Every flag but ``private_page``
    and ``nonce_page`` loosens a check, so each belongs only on a route that
    authenticates on something a foreign page cannot send by itself.
    """

    path: str
    # A mutation from another site is let in: the request carries its own token.
    cross_site: bool = False
    # A packaged browser extension's origin is let in.
    extension: bool = False
    # ... but only with a bearer header, because the route also accepts a cookie.
    extension_needs_bearer: bool = False
    # Opened by whoever holds the link: not cached, not indexed, strict policy.
    private_page: bool = False
    # Served with the per-response script nonce policy.
    nonce_page: bool = False

    def __post_init__(self) -> None:
        if not HTTP_PATH_PATTERN.fullmatch(self.path) or self.path.strip("/*") == "":
            raise ValueError(f"Invalid HTTP path: {self.path!r}")
        if self.extension_needs_bearer and not self.extension:
            raise ValueError(f"HTTP path {self.path!r} asks extensions for a bearer but accepts none")

    def matches(self, path: str) -> bool:
        return _compiled_http_path(self.path).fullmatch(path) is not None


@dataclass(frozen=True, slots=True)
class BrowserPolicySpec:
    """Module-owned permissions for an isolated core browser session."""

    id: str
    start_url: str
    allowed_hosts: tuple[str, ...]
    persist_snapshot: bool = False
    credential_scope: str | None = None
    required_cookie_names: tuple[str, ...] = ()
    persisted_cookie_names: tuple[str, ...] = ()
    persisted_origins: tuple[str, ...] = ()
    allowed_modes: tuple[str, ...] = ("interactive", "headless")
    idle_timeout_seconds: int = 600

    def __post_init__(self) -> None:
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.id):
            raise ValueError(f"Invalid browser policy id: {self.id!r}")
        parsed = urlparse(self.start_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError(f"Browser policy start URL must be public HTTPS: {self.start_url!r}")
        if not self.allowed_hosts:
            raise ValueError(f"Browser policy {self.id!r} must declare allowed hosts")
        normalized_hosts = tuple(host.lower().rstrip(".") for host in self.allowed_hosts)
        if len(normalized_hosts) != len(set(normalized_hosts)):
            raise ValueError(f"Browser policy {self.id!r} declares duplicate hosts")
        if any(not HOST_PATTERN.fullmatch(host) for host in normalized_hosts):
            raise ValueError(f"Browser policy {self.id!r} declares an invalid host")
        if self.credential_scope and not UI_EXTENSION_ID_PATTERN.fullmatch(self.credential_scope):
            raise ValueError(f"Browser policy {self.id!r} declares an invalid credential scope")
        if self.required_cookie_names and not self.persist_snapshot:
            raise ValueError("Required browser cookies need snapshot persistence")
        if self.persist_snapshot and not (self.persisted_cookie_names or self.persisted_origins):
            raise ValueError("Persistent browser policies must explicitly select cookies or origins")
        if any(not name or len(name) > 128 for name in self.required_cookie_names):
            raise ValueError(f"Browser policy {self.id!r} declares an invalid cookie name")
        if any(not name or len(name) > 128 for name in self.persisted_cookie_names):
            raise ValueError(f"Browser policy {self.id!r} declares an invalid persisted cookie name")
        if set(self.required_cookie_names) - set(self.persisted_cookie_names):
            raise ValueError("Required browser cookies must also be persisted")
        for origin in self.persisted_origins:
            origin_host = (urlparse(origin).hostname or "").lower().rstrip(".")
            if not origin.startswith("https://") or not any(
                origin_host == host or origin_host.endswith(f".{host}") for host in normalized_hosts
            ):
                raise ValueError(f"Browser policy {self.id!r} declares an invalid persisted origin")
        if not self.allowed_modes or not set(self.allowed_modes) <= {"interactive", "headless"}:
            raise ValueError(f"Browser policy {self.id!r} declares invalid browser modes")
        if len(self.allowed_modes) != len(set(self.allowed_modes)):
            raise ValueError(f"Browser policy {self.id!r} declares duplicate browser modes")
        start_host = parsed.hostname.lower().rstrip(".")
        if not any(start_host == host or start_host.endswith(f".{host}") for host in normalized_hosts):
            raise ValueError(f"Browser policy {self.id!r} does not allow its start host")
        if not 60 <= self.idle_timeout_seconds <= 3600:
            raise ValueError("Browser policy idle timeout must be between 60 and 3600 seconds")
        object.__setattr__(self, "allowed_hosts", normalized_hosts)


def browser_policy_fingerprint(policy: BrowserPolicySpec) -> str:
    payload = json.dumps(asdict(policy), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class IntegrationContext:
    """Request-scoped infrastructure passed to an integration handler."""

    session: Any
    user: Any
    registry: Any
    consumer_id: str | None = None
    # Opaque identifier of what the turn is about, set by the runtime from the
    # request rather than by the model, so a tool can scope its work to one
    # conversation without the model being able to choose or forge it.
    scope_id: str | None = None


@dataclass(frozen=True, slots=True)
class IntegrationResource:
    """Internal resource resolved by a provider without exposing its storage path over JSON."""

    kind: str
    title: str
    storage_path: str | None = None
    text: str | None = None
    subtitle: str | None = None
    duration: float = 0
    page: int | None = None
    pages_count: int | None = None

    def __post_init__(self) -> None:
        if self.kind not in {"audio", "video", "image", "text"}:
            raise ValueError(f"Unsupported integration resource kind: {self.kind!r}")
        if self.kind == "text" and self.text is None:
            raise ValueError("Text integration resource must provide text")
        if self.kind != "text" and not self.storage_path:
            raise ValueError("Media integration resource must provide a storage path")
        if self.duration < 0:
            raise ValueError("Integration resource duration cannot be negative")


class IntegrationUnavailableError(LookupError):
    """Raised when no active module provides an integration."""


class IntegrationRejectedError(ValueError):
    """Raised when an integration cannot handle the supplied context."""


class IntegrationNotFoundError(LookupError):
    """Raised when an integration target does not exist."""


class IntegrationServiceError(RuntimeError):
    """Raised when an integration's upstream service is temporarily unavailable."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code if status_code in {429, 502, 503} else 502


@dataclass(frozen=True, slots=True)
class MigrationSpec:
    """Module-owned Alembic history and its immutable legacy boundary."""

    path: str
    baseline_revision: str
    tables: tuple[str, ...]
    legacy_tables: tuple[str, ...] = ()
    historical_tables: tuple[str, ...] = ()

    @property
    def owned_tables(self) -> tuple[str, ...]:
        return (*self.tables, *self.historical_tables)

    def __post_init__(self) -> None:
        migration_path = PurePosixPath(self.path)
        if (
            self.path != self.path.strip()
            or not self.path
            or migration_path.is_absolute()
            or ".." in migration_path.parts
            or "\\" in self.path
        ):
            raise ValueError(f"Migration path must be package-relative: {self.path!r}")
        if not MIGRATION_REVISION_PATTERN.fullmatch(self.baseline_revision):
            raise ValueError(f"Invalid migration baseline revision: {self.baseline_revision!r}")
        if not self.tables:
            raise ValueError("Module migrations must declare owned tables")
        if len(self.owned_tables) != len(set(self.owned_tables)):
            raise ValueError("Module migrations declare duplicate tables")
        for table in self.owned_tables:
            if not TABLE_NAME_PATTERN.fullmatch(table):
                raise ValueError(f"Invalid owned table name: {table!r}")
            if table == "alembic_version" or table.startswith("alembic_version_"):
                raise ValueError(f"Migration table name is reserved: {table!r}")
            if table == "netsanctum_migration_ownership":
                raise ValueError(f"Migration table name is reserved: {table!r}")
        if len(self.legacy_tables) != len(set(self.legacy_tables)):
            raise ValueError("Module migrations declare duplicate legacy tables")
        unknown_legacy_tables = set(self.legacy_tables) - set(self.owned_tables)
        if unknown_legacy_tables:
            raise ValueError(
                "Legacy tables must be owned by the module: " + ", ".join(sorted(unknown_legacy_tables))
            )


def _validate_share_path(path: str, label: str) -> None:
    parsed = PurePosixPath(path)
    if (
        not path
        or path != path.strip("/")
        or parsed.is_absolute()
        or ".." in parsed.parts
        or "?" in path
        or "#" in path
        or "\\" in path
    ):
        raise ValueError(f"{label} must be a relative URL path: {path!r}")
    for part in parsed.parts:
        if "{" in part or "}" in part:
            if not SHARE_PATH_PARAMETER_PATTERN.fullmatch(part):
                raise ValueError(f"{label} has an invalid path parameter: {path!r}")


@dataclass(frozen=True, slots=True)
class ShareRoute:
    """Read-only API route exposed inside a scoped share."""

    name: str
    path: str
    source: str = "entities"

    def __post_init__(self) -> None:
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.name):
            raise ValueError(f"Invalid share route name: {self.name!r}")
        _validate_share_path(self.path, "Share route")
        if self.source not in {"entities", "relations"}:
            raise ValueError(f"Invalid share route source: {self.source!r}")


@dataclass(frozen=True, slots=True)
class ShareAsset:
    """Binary or text asset exposed inside a scoped share."""

    name: str
    path: str

    def __post_init__(self) -> None:
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.name):
            raise ValueError(f"Invalid share asset name: {self.name!r}")
        _validate_share_path(self.path, "Share asset")


@dataclass(frozen=True, slots=True)
class ShareSelectionType:
    """One entity type a module allows owners to include in a share."""

    selector_key: str
    entity_type: str
    title_en: str
    title_ru: str

    def __post_init__(self) -> None:
        if not TABLE_NAME_PATTERN.fullmatch(self.selector_key):
            raise ValueError(f"Invalid share selector key: {self.selector_key!r}")
        if not UI_EXTENSION_ID_PATTERN.fullmatch(self.entity_type):
            raise ValueError(f"Invalid shared entity type: {self.entity_type!r}")
        if not self.title_en.strip() or not self.title_ru.strip():
            raise ValueError("Shared entity type titles must not be empty")


@dataclass(frozen=True, slots=True)
class ShareSpec:
    """Declarative sharing contract implemented by a module."""

    provider: str
    selector_key: str
    dashboard_template: str
    api_prefix: str
    routes: tuple[ShareRoute, ...] = ()
    assets: tuple[ShareAsset, ...] = ()
    max_items: int = 500
    selection_types: tuple[ShareSelectionType, ...] = ()
    interactive_entry_path: str | None = None

    @property
    def declared_selection_types(self) -> tuple[ShareSelectionType, ...]:
        if self.selection_types:
            return self.selection_types
        return (
            ShareSelectionType(
                selector_key=self.selector_key,
                entity_type="item",
                title_en="Items",
                title_ru="Элементы",
            ),
        )

    def __post_init__(self) -> None:
        _validate_object_path(self.provider, "Share provider")
        if not TABLE_NAME_PATTERN.fullmatch(self.selector_key):
            raise ValueError(f"Invalid share selector key: {self.selector_key!r}")
        selector_keys = [item.selector_key for item in self.declared_selection_types]
        entity_types = [item.entity_type for item in self.declared_selection_types]
        if self.selector_key not in selector_keys:
            raise ValueError("Primary share selector key must be declared in selection_types")
        if len(selector_keys) != len(set(selector_keys)) or len(entity_types) != len(set(entity_types)):
            raise ValueError("Share selection types must have unique keys and entity types")
        template_path = PurePosixPath(self.dashboard_template)
        if (
            not self.dashboard_template.endswith(".html")
            or template_path.is_absolute()
            or ".." in template_path.parts
            or "\\" in self.dashboard_template
        ):
            raise ValueError(
                f"Share dashboard template must be package-relative: {self.dashboard_template!r}"
            )
        if not self.api_prefix.startswith("/api/") or self.api_prefix.endswith("/"):
            raise ValueError("Share API prefix must start with '/api/' and have no trailing slash")
        if self.interactive_entry_path and (
            not self.interactive_entry_path.startswith("/")
            or self.interactive_entry_path.startswith("//")
            or "?" in self.interactive_entry_path
            or "#" in self.interactive_entry_path
            or "\\" in self.interactive_entry_path
        ):
            raise ValueError("Interactive share entry path must be a local absolute URL path")
        if self.max_items < 1:
            raise ValueError("Share max_items must be positive")
        route_names = [route.name for route in self.routes]
        route_paths = [route.path for route in self.routes]
        asset_names = [asset.name for asset in self.assets]
        asset_paths = [asset.path for asset in self.assets]
        if len(route_names) != len(set(route_names)) or len(route_paths) != len(set(route_paths)):
            raise ValueError("Share routes must have unique names and paths")
        if len(asset_names) != len(set(asset_names)) or len(asset_paths) != len(set(asset_paths)):
            raise ValueError("Share assets must have unique names and paths")
        if set(route_paths) & set(asset_paths):
            raise ValueError("Share routes and assets must not use the same path")


@dataclass(frozen=True, slots=True)
class ModuleSpec:
    """Declarative contract exported by an installed NetSanctum module."""

    id: str
    version: str
    title_en: str
    title_ru: str
    dashboard_url: str | None = None
    order: int = 100
    router: str | None = None
    models: str | None = None
    tasks: str | None = None
    templates: str | None = None
    i18n: str | None = None
    startup: str | None = None
    shutdown: str | None = None
    file_cleanup: str | None = None
    module_cleanup: str | None = None
    storage_namespaces: tuple[str, ...] = ()
    package_prefixes: tuple[str, ...] = ()
    package_resolver: str | None = None
    share: ShareSpec | None = None
    entity_types: tuple[str, ...] = ()
    entity_resolver: str | None = None
    migrations: MigrationSpec | None = None
    integrations: tuple[IntegrationSpec, ...] = ()
    uses_integrations: tuple[str, ...] = ()
    uses_integration_contracts: tuple[str, ...] = ()
    ui_actions: tuple[UiActionSpec, ...] = ()
    ui_panels: tuple[UiPanelSpec, ...] = ()
    browser_policies: tuple[BrowserPolicySpec, ...] = ()
    http_paths: tuple[HttpPathSpec, ...] = ()
    # Sites whose pages may read this module's API (CORS), subdomains included.
    cors_hosts: tuple[str, ...] = ()
    # Pages the layout may swap in without a full load; ``{name}`` is one segment.
    in_place_paths: tuple[str, ...] = ()
    # One character shown next to the module's search results.
    icon: str | None = None
    # JSON list of tracks a player can queue, keyed by ``id``.
    player_catalog_url: str | None = None
    progress_key_patterns: tuple[str, ...] = ()
    # Request headers the package builder passes on when it fetches this module's
    # addresses on the owner's behalf.
    package_headers: tuple[str, ...] = ()
    # Whether the dashboard is listed in the module menu.
    menu: bool = True
    dependency_extra: str | None = None
    system_packages: tuple[str, ...] = ()
    bundled: bool = True
    default_enabled: bool = True
    required: bool = False
    api_version: int = MODULE_API_VERSION

    def __post_init__(self) -> None:
        if not MODULE_ID_PATTERN.fullmatch(self.id):
            raise ValueError(f"Invalid module id: {self.id!r}")
        if not self.version.strip():
            raise ValueError(f"Module {self.id!r} must declare a version")
        if self.dashboard_url and not self.dashboard_url.startswith("/"):
            raise ValueError(f"Module {self.id!r} dashboard_url must start with '/'")
        if any(not re.fullmatch(r"x-[a-z0-9-]+", header) for header in self.package_headers):
            raise ValueError(f"Module {self.id!r} package headers must be lowercase x- headers")
        if bool(self.package_prefixes) != bool(self.package_resolver):
            raise ValueError(
                f"Module {self.id!r} must declare package_prefixes and package_resolver together"
            )
        if self.share and not self.templates:
            raise ValueError(f"Module {self.id!r} sharing requires templates")
        if bool(self.entity_types) != bool(self.entity_resolver):
            raise ValueError(f"Module {self.id!r} must declare entity_types and entity_resolver together")
        if (self.file_cleanup or self.module_cleanup) and not self.storage_namespaces:
            raise ValueError(f"Module {self.id!r} cleanup hooks require storage_namespaces")
        if self.migrations and not self.models:
            raise ValueError(f"Module {self.id!r} migrations require a models module")
        if self.migrations and len(f"alembic_version_{self.id}") > 63:
            raise ValueError(f"Module {self.id!r} is too long for a PostgreSQL migration version table")
        integration_ids = [integration.id for integration in self.integrations]
        if len(integration_ids) != len(set(integration_ids)):
            raise ValueError(f"Module {self.id!r} declares duplicate integrations")
        for integration_id in self.uses_integrations:
            if not INTEGRATION_ID_PATTERN.fullmatch(integration_id):
                raise ValueError(f"Invalid used integration id: {integration_id!r}")
        if len(self.uses_integrations) != len(set(self.uses_integrations)):
            raise ValueError(f"Module {self.id!r} declares duplicate integration uses")
        for contract in self.uses_integration_contracts:
            if not INTEGRATION_ID_PATTERN.fullmatch(contract):
                raise ValueError(f"Invalid used integration contract: {contract!r}")
        if len(self.uses_integration_contracts) != len(set(self.uses_integration_contracts)):
            raise ValueError(f"Module {self.id!r} declares duplicate integration contract uses")
        known_tables = set(self.migrations.tables) if self.migrations else set()
        for integration in self.integrations:
            foreign = set(integration.source_tables) - known_tables
            if foreign:
                raise ValueError(
                    f"Integration {integration.id!r} names tables the module does not own: "
                    + ", ".join(sorted(foreign))
                )
        for host in self.cors_hosts:
            if not HOST_PATTERN.fullmatch(host):
                raise ValueError(f"Module {self.id!r} declares an invalid CORS host: {host!r}")
        for path in (*self.in_place_paths, *filter(None, (self.player_catalog_url,))):
            if not path.startswith("/") or path.startswith("//"):
                raise ValueError(f"Module {self.id!r} declares a non-local path: {path!r}")
        action_ids = [action.id for action in self.ui_actions]
        if len(action_ids) != len(set(action_ids)):
            raise ValueError(f"Module {self.id!r} declares duplicate UI actions")
        policy_ids = [policy.id for policy in self.browser_policies]
        if len(policy_ids) != len(set(policy_ids)):
            raise ValueError(f"Module {self.id!r} declares duplicate browser policies")
