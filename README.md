# NetSanctum

NetSanctum is a single-user, self-hosted platform for independent web modules.

It is a modular monolith today and is gradually evolving into a small application framework: the core provides shared infrastructure, while modules own their routes, data, background jobs, dependencies, templates, and user experience.

The goal is not to build one application with an endless list of features. The goal is to provide one private runtime where focused applications can be installed and developed without turning the core into a collection of feature-specific code.

> NetSanctum is under active development. Interfaces and module contracts may still change.

## Core Idea

```text
NetSanctum core
├── authentication
├── scoped module sharing
├── database sessions and migrations
├── background task runtime
├── local and S3 storage
├── encrypted file storage
├── templates and localization
└── module discovery
    ├── Music
    ├── Vault
    ├── Planner
    ├── Search
    └── future independent modules
```

The core discovers packages under `app/modules/` at startup. A module can expose metadata and a FastAPI router without being registered manually in the main application.

Modules should communicate through small core contracts instead of depending on each other's internal implementation. A module should remain removable without breaking unrelated modules.

## Module Contract

A module lives in `app/modules/<module_name>/`:

```text
app/modules/example/
├── __init__.py       # exports the module manifest
├── module.py         # declarative ModuleSpec manifest
├── router.py         # FastAPI router
├── models.py         # optional SQLAlchemy models
├── schemas.py        # optional request/response schemas
├── tasks.py          # optional Celery jobs
├── i18n.py           # optional translations
└── templates/        # optional UI
```

Minimal module manifest:

```python
from app.core.module_types import ModuleSpec

MODULE = ModuleSpec(
    id="example",
    version="0.1.0",
    title_en="Example",
    title_ru="Пример",
    dashboard_url="/example/dashboard",
    order=50,
    router="app.modules.example.router:router",
    dependency_extra="example",
    system_packages=("ffmpeg",),
)
```

Minimal router:

```python
from fastapi import APIRouter

router = APIRouter(prefix="/example", tags=["example"])


@router.get("/health")
async def health():
    return {"status": "ok"}
```

The core automatically mounts the exported `router`. Python dependencies live in a matching `pyproject.toml` optional extra and are resolved once in the committed `uv.lock`. System dependencies are declared by `system_packages`.

`NETSANCTUM_MODULES` selects which module dependencies are installed into an image. `ENABLED_MODULES` is an optional runtime allowlist and must be a subset of that installed set. `auth` and `settings` are required and remain enabled. Disabled modules are not mounted or started, but their database schema is retained.

Authenticated module diagnostics are available from `GET /api/modules`.

## Control Center

The owner-only `/dashboard` is the runtime control plane:

- PostgreSQL, Redis, Celery worker, module, and process readiness
- installed, active, disabled, unavailable, and failed module states
- persisted desired module state, applied after web and worker restart
- Redis task trackers with per-task cancellation
- bounded, redacted web and worker logs retained in Redis
- global, module, and user-scoped settings with typed and secret values

The application does not mount the Docker socket. The Restart button ends the worker, after the tasks it is running, and the web process; Compose's restart policy brings both back. Host-level operations remain explicit deployment actions.

### Modules from git

A module can live in its own repository, whose root is the module folder: `module.py` and `__init__.py`, written exactly like one in `app/modules/`, optionally `requirements.txt` for Python libraries and `static/` for files its pages load. Name such repositories in `NETSANCTUM_EXTERNAL_MODULES`, separated by commas:

```
NETSANCTUM_EXTERNAL_MODULES=https://github.com/YatsenkoYura/netsanctum-youtube.git
```

The image build puts each into `app/modules/<id>`, installs its requirements, adds the system packages its manifest names, copies its static files and rebuilds the stylesheet with its templates. Append `#<tag or commit>` to pin a version; the Modules tab shows the commit each one was built from.

The build fails, and nothing is replaced, when one of them:

- does not load: every object its manifest names is imported, not only the manifest (the bundled modules are checked this way too);
- imports another module or spells its address or table instead of using a contract;
- needs another version of a library than the one `uv.lock` holds for NetSanctum.

#### From the Control Center

With `FEATURE_BUILDER=1` in `.env`, `./start.sh up` also starts the `builder` service, and the Modules tab can add or remove a repository and rebuild with the newest commits. Adding asks for the access token, because a module runs with everything the application can read. Removing a module keeps its tables.

The old version keeps serving while the new one is built. Then the worker finishes its tasks, the application stops, and the builder copies the database inside PostgreSQL, migrates it and starts the new version. If it does not migrate or come up healthy, the builder brings back both the previous image and the database as it was; an interrupted update is undone when the builder starts again. The copy needs as much free disk space as the database and is dropped after a successful update, so it is not a backup. Files in `storage/` are not copied. `./start.sh` does none of this: it builds and starts, without a way back.

The application itself has no access to Docker: it only leaves the list of repositories for the builder, which checks it and runs fixed commands. The builder holds the Docker socket, which is root on the host unless Docker is rootless.

External Python packages can register a trusted server-side module through an entry point:

```toml
[project.entry-points."netsanctum.modules"]
example = "example_netsanctum.module:MODULE"
```

Add a pure-Python package to a `pyproject.toml` optional extra whose name matches the module ID, update `uv.lock`, and build with `NETSANCTUM_EXTERNAL_MODULES=example`. The build installs that extra and records the ID in the image marker. Entry points absent from the marker are not imported, including when the marker itself is missing.

External modules that require operating-system packages must provide a derived Dockerfile that installs them explicitly. NetSanctum intentionally does not install arbitrary system packages from third-party metadata, and never runs `pip`, `uv`, or `apt` dynamically at application startup.

## Shared Infrastructure

Modules can use:

- FastAPI and shared single-user authentication
- asynchronous SQLAlchemy sessions for HTTP handlers
- synchronous SQLAlchemy sessions for Celery workers
- Redis-backed sessions and task progress
- Celery background jobs
- local or S3-compatible object storage
- optional AES-GCM file encryption
- Jinja and HTMX-based server-rendered interfaces
- shared settings and localization
- ranged media responses for audio and video
- versioned offline packages governed by the
  [offline package manifest standard](OFFLINE_PACKAGE_MANIFEST_STANDARD.md)

The intended boundary is simple: the core owns infrastructure; modules own product behavior.

### Residual risk: plaintext in the staging directory

A file has to exist in the clear for a moment before it becomes an encrypted one.
Downloads are written by `yt-dlp` as ordinary files, and chunk envelopes are
assembled before they are sealed. That moment lives in the staging directory
(`STAGING_DIR`, `/tmp/netsanctum-staging` by default), which the compose
deployment mounts as a tmpfs and where `STAGING_REQUIRE_TMPFS=1` makes the
application refuse to write if the directory is not memory-backed.

Outside that deployment — a bare VM, a systemd unit, a Kubernetes pod without an
`emptyDir` — the staging directory is an ordinary directory on an ordinary disk,
and for the duration of a download the video exists there unencrypted. It is
created `0700` and the spooled bytes are removed as soon as the write finishes,
but `0700` is not encryption: anyone who can read the disk, a swap file, or a
backup taken during the window can read it. Two things narrow it further:
`save_file_encrypted_seekable` takes the plaintext size when the caller knows it,
so a download or a screenshot is sealed straight from its stream with no
intermediate copy at all, and `collect_orphans()` removes what a crash leaves
behind.

Treat this as a known residual risk rather than a solved problem: on any host
where `/tmp` is a disk, mount a tmpfs at `STAGING_DIR` and set
`STAGING_REQUIRE_TMPFS=1`.

### Residual risk: media sealed under the application key

Vault media is encrypted with a per-collection file key derived from the
collection's inbox key, so a file key never exists in the database and a
collection's media cannot be read by anything holding only the shared
application key.

Files that predate that arrangement — every video and thumbnail downloaded by an
earlier version — are still encrypted under the application key. For those the
old property holds: anybody who reads `APP_ENCRYPTION_KEY` from the environment
can decrypt them, without a passphrase and without a vault key. Nothing in the
application reads that key for a sealed collection's media any more, so the
exposure is historical rather than ongoing, but it is not zero while the files
exist.

Both file formats coexist and are distinguished by the envelope itself, not by a
database column: the application-key envelope is version 1, the file-key envelope
is version 2. `python -m scripts.vault_media_migrate` rewrites the old ones
against the same collection, in place, resumable, and verifies each file's digest
before deleting the original; run it with `--dry-run` first and keep the report.
There is no deadline attached to it. Deleting an old file's ciphertext and
re-downloading it is always an alternative to migrating it.

### Unlock state lives in its own Redis

Unlock sessions, download handoffs and unlock throttle counters are session
state, not queue state, and they move to their own Redis instance — `VAULT_STATE_
REDIS_URL`, `--save "" --appendonly no`, no volume. An unlock session record
contains a vault's data key in the clear; the append-only log that makes the
Celery queue survive a restart was keeping that key surviving one too. Restarting
the instance locks every vault, which is the correct outcome: the session was
never meant to outlive the process.

On startup the application reads that instance's own configuration.
`VAULT_STATE_REQUIRE_EPHEMERAL=1` turns append-only into a refusal to start; a
non-empty `save` only warns, because snapshotting is a stock Redis default and an
operator who has not read this paragraph should not have to learn the vocabulary
to get past it. An unreachable server is not a persistence answer and does not
stop the application. `VAULT_STATE_REDIS_URL` defaults to `REDIS_URL`, so a
deployment that changes nothing keeps a single instance and this paragraph is only
a description of what it has always been doing.

## Current Modules

- **Music** archives audio, organizes playlists, and serves a local player.
- **Vault** stores notes, bookmarks, collections, ratings, and media progress.
- **Storage Manager** displays storage usage and performs module-aware cleanup.
- **Search** maintains a private cross-module metadata index for ranked local search, with a quick
  palette on every page (Ctrl+K or the header button) and a full results page at `/search`.
- **Auth and Settings** provide internal platform services used by the other modules.
- **Sharing** publishes an isolated, read-only module view with optional content selection, password, and expiry.

The MIKU assistant (with its agent runtime and server-side voice) is frozen and no longer part of
`main`. Its code is kept on branch `archive/miku` (tag `miku-archive-2026-12-03`).

These live in their own repositories and are built in with `NETSANCTUM_EXTERNAL_MODULES`:

- [AllLib](https://github.com/YatsenkoYura/netsanctum-alllib) downloads and reads novels, manga, and anime from supported Lib-network sources.
- [Video Archiver](https://github.com/YatsenkoYura/netsanctum-video-archiver) downloads and streams videos, subtitles, metadata, and comments.
- [YouTube](https://github.com/YatsenkoYura/netsanctum-youtube) provides keyless server-side browsing, optional isolated account login, streaming, and Video Archiver actions.
- [Tabletop Games](https://github.com/YatsenkoYura/netsanctum-tabletop-games) hosts token-scoped live game rooms with QR invites and game-specific GM tools.
- [Mail](https://github.com/YatsenkoYura/netsanctum-mail) is an IMAP/SMTP client.
- [ComputerCraft](https://github.com/YatsenkoYura/netsanctum-computercraft) runs the NetSanctumOS controller, monitor viewers, and speaker playback.

Cross-module behavior uses explicit capabilities registered through the module manifest.

### Core browser runtime

Modules that need a real JavaScript browser declare a `BrowserPolicySpec` in their manifest. The
policy fixes the HTTPS start URL, host allowlist, permitted modes, idle timeout, and whether an
encrypted snapshot may survive restarts. Core exposes the shared `/api/browser-runtime` boundary
plus the `<netsanctum-browser>` control window. Chromium/Xvfb run in an isolated sidecar with no
database environment, encryption key, storage mount, or published port. The sidecar has no direct
Internet route: HTTPS tunnels pass through a separate domain-restricted egress proxy, while the
per-session policy applies a narrower request/WebSocket allowlist inside Playwright.

- `interactive` starts Xvfb and Chromium for owner-controlled login flows.
- `headless` starts Chromium without a display for module DOM extraction.
- live sessions exist only in memory and are terminated after their policy's idle timeout;
- persisted Playwright storage state is AES-GCM encrypted under
  `storage/config/browser-snapshots/` and contains cookies plus origin local storage;
- restored state is rebound to the current module and policy and filtered through the current host
  allowlist;
- modules can navigate within policy, query bounded DOM fragments, or use the generic frame/input
  endpoints without owning browser lifecycle code.

No Chromium or Xvfb process runs while there are no live browser sessions.
The browser sidecars are enabled by `start.sh` by default and can be omitted entirely with
`./start.sh --no-browser-runtime`; the rest of NetSanctum continues to run and browser APIs report
that the runtime is unavailable.

### Module sharing

Modules opt into isolated read-only sharing through a declarative manifest contract. Core owns link
authentication, expiry, dashboard rendering, URL scoping, route matching, and the deny-by-default
mutation policy. A provider implements only module-specific catalog, selection, entity, relation, and
asset handlers:

```python
from app.core.module_types import ShareAsset, ShareRoute, ShareSpec

MODULE = ModuleSpec(
    # ...regular module metadata...
    share=ShareSpec(
        provider="example.share:PROVIDER",
        selector_key="item_ids",
        dashboard_template="example_dashboard.html",
        api_prefix="/api/example",
        routes=(
            ShareRoute(name="items", path="items"),
            ShareRoute(name="item", path="items/{item_id}"),
        ),
        assets=(
            ShareAsset(name="file", path="items/{item_id}/file"),
        ),
    ),
)
```

Shared templates reuse the owner dashboard with `{% extends module_base|default("base.html") %}`.
Only declared GET/HEAD routes are dispatched; all unsafe methods and undeclared paths are rejected by
the framework before provider code runs.

### Module integrations

Modules expose versioned operations through the central registry instead of importing or calling one
another directly. A provider declares a typed handler and optional UI contribution:

```python
from app.core.module_types import IntegrationSpec, ModuleSpec, UiActionSpec

MUSIC_MODULE = ModuleSpec(
    # ...regular module metadata...
    integrations=(
        IntegrationSpec(
            id="media.audio.import.v1",
            handler="example.integrations:import_audio",
            request_model="example.integrations:ImportRequest",
            result_model="example.integrations:ImportResult",
        ),
    ),
    ui_actions=(
        UiActionSpec(
            id="example.import_audio",
            slot="entity.actions",
            integration="media.audio.import.v1",
            label_en="Import audio",
            label_ru="Импортировать аудио",
            entity_types=("video",),
        ),
    ),
)
```

The entity-owning module explicitly allows the action without importing its provider:

```python
VIDEO_MODULE = ModuleSpec(
    # ...regular module metadata and entity resolver...
    uses_integrations=("media.audio.import.v1",),
)
```

Handlers accept their declared Pydantic request model and an `IntegrationContext`, then return the
declared result model. `GET /api/integrations` exposes active contracts and JSON schemas;
`POST /api/integrations/{integration_id}` invokes them. UI pages provide generic
`<netsanctum-actions>` slots, and the framework renders only actions whose provider is active and whose
contract the entity-owning module declared in `uses_integrations`. UI contributions contain structured
metadata only, never arbitrary HTML or JavaScript.

Multiple modules can implement one interface by assigning the same versioned `contract` to unique
integration IDs. Contract providers must reference the same request and result models, consumers
declare `uses_integration_contracts`, and the registry exposes all active implementations through
`integration_providers(contract)`. Module-originated calls include `consumer_id` and are rejected
unless that exact integration or contract was declared. Optional `resource_handler` declarations
resolve internal `IntegrationResource` objects for binary or text adapters without serializing
storage paths through the public integration API. `GET /api/integrations/contracts` exposes grouped
provider and schema metadata for diagnostics and generic clients.

Integrations also declare machine-readable effect metadata: the semantic operation class, whether it
performs external I/O, and whether repeated invocation is expected to be safe. Unknown integrations
default to the conservative `execute` class. Automation consumers should request a catalog scoped to
their module ID and apply their own policy before invocation; provider metadata describes behavior but
does not grant permission or replace user confirmation.

## Quick Start

Requirements:

- Docker
- Docker Compose

```bash
./start.sh
```

The script opens an interactive menu: stack status, feature toggles (browser runtime), and a `.env` editor with secret rotation. Use `./start.sh up` to start immediately
without the menu.

Open `http://localhost:8000` by default.

The default Compose port is bound to `127.0.0.1`. For remote sharing, place NetSanctum behind an
HTTPS reverse proxy or VPN, set `TRUSTED_HOSTS` and `PUBLIC_BASE_URL`, and enable `SECURE_COOKIES`.

On the first start, NetSanctum creates `storage/config/access_token.txt`. Store the token safely and use it to sign in; the plaintext file is deleted after the first successful login. API clients exchange the owner token at `POST /auth/login` for a 24-hour bearer session. The owner token itself is not accepted as a bearer credential, and query-string credentials are rejected.

For production, treat host access as a security boundary:

- Run NetSanctum under a dedicated Unix account. Do not share that account or Docker access with developers.
- Keep `.env` mode `0600` and `storage/` mode `0700`; reading `.env` can expose service credentials, while decrypting current protected content additionally requires access to the separate key volume.
- Compose generates the primary encryption key once in the `encryption_key` Docker volume. `FILE_ENCRYPTION_KEY` in `.env` is accepted only to migrate legacy ciphertext and is not used for new encryption.
- Back up the `encryption_key` volume separately and restrict it to the service account. NetSanctum refuses to generate a replacement when the storage key fingerprint already exists; losing this volume makes encrypted files and secret settings unrecoverable.
- Legacy `.enc` objects migrate in the background to the authenticated `NSENC v2` envelope, one object every five seconds by default. Progress is available to the owner at `GET /api/encryption-migration`; unreadable objects are reported and never overwritten.
- Recovered historical keys can be added one per line to `legacy.keys` inside the `encryption_key` volume. The migrator detects the changed key set, retries unreadable objects, and never exposes those keys through `.env` or the diagnostics API.
- Deploy reviewed commits through CI or a controlled build. The containers run code from the built image, not from a mutable repository bind mount.
- Put the loopback-bound service behind HTTPS or a VPN. Set `PUBLIC_BASE_URL`, a strict `TRUSTED_HOSTS` list, and `SECURE_COOKIES=true`; terminate HSTS at the reverse proxy as well.
- Back up PostgreSQL and `storage/` separately, encrypt backups, and test restoration. Never commit `.env`, token files, storage, database dumps, or logs.

Management commands:

```bash
./start.sh up
./start.sh --logs
./start.sh --restart
./start.sh --down
```

Without arguments the script opens the interactive menu; the commands above run the same actions
non-interactively. Use `./start.sh 4000` or `./start.sh -p 4000` to select another host port.

## Development

Rebuild the committed Tailwind stylesheet after changing template classes:

```bash
npm ci
npm run build:css
```

NetSanctum serves precompiled CSS and does not run the Tailwind browser compiler. Bundled templates and Python-generated HTML are scanned by `tailwind.config.js`. External modules must ship their own compiled styles for classes outside the core stylesheet.

Install the repository hooks once per clone:

```bash
uv sync --locked --all-extras
uv run pre-commit install
```

The hooks apply Ruff fixes and formatting, validate locks and module metadata, run lightweight contract tests, and rebuild the committed Tailwind stylesheet when module templates change. Run the complete hook set manually with `uv run pre-commit run --all-files`.

Run static checks:

```bash
uv sync --locked --all-extras
uv run ruff format --check .
uv run ruff check .
```

Build and run regression tests in the runtime environment:

```bash
docker build -t netsanctum:test .
docker run --rm netsanctum:test python -m unittest discover -s tests -v
```

Build a smaller image with only selected modules:

```bash
docker build --build-arg NETSANCTUM_MODULES=core -t netsanctum:core .
docker build --build-arg NETSANCTUM_MODULES=storage,vault -t netsanctum:vault .
```

After changing module dependency metadata:

```bash
uv lock
python scripts/module_build.py catalog
python scripts/module_build.py check
```

Apply database migrations:

```bash
python -m app.core.migrations upgrade
```

Each database-backed module owns an independent Alembic history and version table under its package.
The runner upgrades installed modules, including disabled ones so their data remains compatible. Existing
databases using the legacy global history are upgraded and adopted automatically; no manual `stamp` is
required.

Database-backed module manifests declare their migration directory and table ownership:

```python
migrations=MigrationSpec(
    path="migrations",
    baseline_revision="example_0001",
    tables=("example_items",),
    legacy_tables=(),
)
```

`legacy_tables` is only for bundled schemas that existed in the former global migration history.
`tables` is the module's permanent ownership namespace; names of removed tables move to
`historical_tables` so another module cannot reuse them.

Create a migration for one module:

```bash
python -m app.core.migrations revision music -m "add album field"
python -m app.core.migrations upgrade music
python -m app.core.migrations check music
```

External module authors must point revision generation at their writable source tree instead of the
installed wheel:

```bash
python -m app.core.migrations revision example -m "add field" \
  --version-path ./example_netsanctum/migrations/versions
```

## Direction

The next framework-level milestones are:

- add isolated module tests and health checks
- document a stable module authoring API
- support external modules without modifying the core repository

NetSanctum should remain useful as a personal server while these contracts are extracted from real modules rather than designed only in theory.
