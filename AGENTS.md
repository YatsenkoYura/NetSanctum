# NetSanctum Agent Notes

## Repository Shape

- This is a Python 3.12 modular monolith. `app/main.py` is the web entrypoint; Celery starts from `app.core.scheduler:celery_app`.
- Core infrastructure belongs in `app/core/`. Product behavior belongs in `app/modules/<id>/`; cross-module behavior must use the typed contracts/integration registry, not imports from another module's internals.
- The core and other modules must not spell a module's address or table. Declare it in the manifest (`http_paths`, `cors_hosts`, `in_place_paths`, `ui_panels`, `source_tables`); `uv run python scripts/module_graph.py` lists violations and the tests fail on one. The Vault page's slot `vault.space` is how the planner's calendar gets there.
- The core does not know which modules exist (`tests/test_core_knows_no_module.py`). Code that several modules share but that knows an outside service goes to `app/lib/`, which the core never imports. A module or library reads its own configuration through a `ModuleSettings` subclass (`app/modules/vault/config.py`), not through `app.core.config.Settings`. Layout UI a module owns goes into the `layout.player` / `layout.header` slots; players mark videos with `data-persistent-module` and use `_pageBindings`, `_transportBindings` and `_stopStream`.
- AllLib, ComputerCraft, Mail, Tabletop Games, Video Archiver and YouTube live in `YatsenkoYura/netsanctum-<name>` repositories, not here. `NETSANCTUM_EXTERNAL_MODULES` fetches them into `app/modules/<id>` at image build (`scripts/module_build.py fetch`). A core test that needs one is marked `@requires_modules(...)` from `tests/module_requirements.py`; it runs only in an image built with that module.
- Module discovery imports `app.modules.<package>.module:MODULE`; there is no central router list. `auth`, `settings`, `sharing`, and `storage` are always required.
- System modules (`settings`, `storage`, `sharing`, ...) live one level deeper under `app/modules/system/` but keep flat module ids; the `system` container itself holds no `MODULE` and is skipped, not failed.
- The Control Center adds module repositories by rebuilding the image: `app/core/builder.py` only writes the wanted list to a volume, `scripts/builder.sh` (the `builder` compose profile, the only holder of the Docker socket) validates it and runs fixed commands. The web process must never get the socket, and the script must not run anything taken from a request beyond the validated URLs. `module_build.py verify` fails the build when anything a fetched module's manifest names does not load, or when the module crosses a boundary `scripts/module_graph.py` checks. An update that fails after the application stopped restores the image and the database copy together; a new step in `build()` after `$STATUS/rollback` is written must end in `fail`, not `state`.
- Image installation and runtime activation are separate: `NETSANCTUM_MODULES` selects build dependencies and the installed-module marker, while `ENABLED_MODULES` may only disable installed optional modules. A non-empty `ENABLED_MODULES` env value overrides the dashboard-persisted `enabled-modules.json`. Installed disabled modules are still migrated.

## Verification

- Install the exact development environment with `uv sync --locked --all-extras`; run Python tools through `uv run`.
- Tests use `unittest`, not pytest. Core tests live in `tests/` (run `uv run python -m unittest tests.test_module_contracts -v`); module tests live beside their module in `app/modules/<id>/tests/` (run `uv run python -m unittest discover -s app/modules -t . -p "test_*.py"` or `uv run python -m unittest app.modules.vault.tests.test_vault_file_keys -v`).
- Fast repository checks are `uv run ruff format --check .`, `uv run ruff check .`, and `uv run pre-commit run --all-files`.
- The authoritative full regression run includes image-only system dependencies: `docker build -t netsanctum:test .` then `docker run --rm netsanctum:test python -m unittest discover -s tests -v` and `docker run --rm netsanctum:test python -m unittest discover -s app/modules -t . -p "test_*.py" -v`.
- `tests.test_migrations.PostgresMigrationSmokeTests` only runs with `MIGRATION_TEST_DATABASE_URL`; it drops and recreates `public`, and the URL's database name must end in `_test`.

## Coupled Changes

- After changing a bundled module's manifest, dependency extra, or system packages, run `uv lock` when dependencies changed, then `uv run python scripts/module_build.py catalog` and `uv run python scripts/module_build.py check`. `module-build.json` is generated and committed.
- Template or Python-generated Tailwind class changes require `npm ci && npm run build:css`; commit the resulting `static/tailwind.css`. Tailwind scans `.html` and `.py` under `app/` except `*/tests/` directories (walked from disk, so removed/added module folders need no exception list), plus `static/browser-runtime.js`, `static/notifications.js` and `static/search-palette.js`. Themes are wired: see the Themes section.
- Database-backed modules own independent Alembic histories under their package. Use `uv run python -m app.core.migrations revision <module> -m "..."`, then `upgrade <module>` and `check <module>`; do not use the root Alembic CLI for new module migrations.
- A migration manifest's `tables` must exactly match that module's current model tables. Move removed table names to `historical_tables`; table ownership is permanent and cannot be reassigned to another module.

## Runtime Cautions

- Prefer Docker Compose for the real runtime: web, worker, PostgreSQL, Redis, migration, and browser processes have distinct environments and network access.
- `./start.sh` is not a read-only verification command: it creates/updates `.env`, generates secrets, may change `HOST_PORT`, and rebuilds/starts Compose services. Run without a tty it refuses; with one and no arguments it opens an interactive menu, so pass an action (`up`, `--down`, `--logs`, ...) when it must run unattended.
- Configuration loads `.env` at import time unless `NETSANCTUM_LOAD_DOTENV=0`, and `get_settings()` is process-cached. Set environment overrides before importing application modules in tests or scripts.

## Themes

- `zinc`, `teal`, `black` and `white` in `tailwind.config.js` read `--ns-*` CSS variables, as do `font-mono`, `uppercase`, `tracking-wide*`, `font-black`, `border-2`, `rounded-none` and the label sizes `text-ui-7`…`text-ui-11`. A theme is one `static/themes/<id>.css` block under `[data-theme="<id>"]`, imported by `static/tailwind.input.css` and listed in `THEMES` in `app/core/ui_theme.py`; it must assign every variable `brutal.css` does (`tests/test_ui_theme.py`). `brutal` is the default and also sits on `:root`; its values are Tailwind's own, so it must stay a pixel match for the pre-theme look.
- Write small labels as `text-ui-<n>`, not `text-[<n>px]`. In a page `<style>`, spell palette colours as `rgb(var(--ns-zinc-800))` and label type as `var(--ns-font-mono)` / `var(--ns-uppercase)` / `calc(.1em * var(--ns-tracking-scale))`. Canvas, SVG presentation attributes, `::cue`, and markup injected into other sites cannot read the variables: keep literal colours there.
- The choice is the owner's and global (`storage/config/ui-theme.json`, `POST /set-theme`), because shared pages render for guests with no cookie of their own. Every full HTML document must carry `data-theme="{{ ui_theme|default('brutal') }}"` on `<html>`; the value comes from a context processor, so it exists on every `TemplateResponse`.

## Vault media

- A sealed collection's file key is derived per collection from the session's inbox private key. Any endpoint that reads a sealed file must resolve that key itself and refuse (423) when it cannot — never let the reader fall through to the application key, which opens nothing and aborts the response mid-stream.
- `<video>` cannot send the `X-Vault-Unlock` header, so a signed media URL is accompanied by a key grant in Redis (`store_media_key_grant`/`load_media_key_grant`, keyed by the URL signature, same 15-minute TTL). A new endpoint that serves sealed bytes to a player needs the same pairing; `app/modules/vault/tests/test_vault_file_keys.py::PlayerStreamingTests` covers the path.
- A video captured into a sealed vault lands as a blind write (its own item key, wrapped under the collection's inbox public key) and is re-sealed by `finalize_blind_media_task`, queued automatically on the next unlock. Blind rows must stay unplayable and loudly refused, never weakly stored.

## Vault card types

- `node_type` is a free-form `String` and deliberately structural: it is not in `SEALED_FIELDS`, because a locked vault still has to lay out its grid. Its vocabulary, the view each type opens, and the capture kinds the extension may push all live in `app/modules/vault/node_types.py`; nothing else may spell a type as a bare string or `Literal`.
- The view table reaches the template through `app/core/template_globals.py`, not a route's context. The dashboard is rendered by two callers — its own route and the sharing module as a read-only page — so a context value exists on only one of them. A module must never import `app.core.templates` at import time: it imports the registry that discovery is in the middle of importing, and the module then drops out of the registry silently. Publish from a module that imports nothing, as `template_globals.py` does.
- `app/modules/vault/local_types/` is git-ignored: an owner's own card types live there as one `VIEWS` dict per file, so adding a type costs no committed change. Read through `node_types.local_views`, which treats an absent directory as no local types, and warns rather than fails. Local types are snapshotted at import, so a new file needs a process restart.

## Retired modules

- MIKU (assistant, agent runtime, voice) is frozen on branch `archive/miku`. Do not reintroduce it piecemeal. `RETIRED_MODULE_IDS` in `app/core/modules.py` and `RETIRED_MODULES` in `scripts/module_build.py` let old `.env` / `enabled-modules.json` values naming it start cleanly; its `miku_*` tables stay owned by `miku` in `netsanctum_migration_ownership` and must not be reused.
