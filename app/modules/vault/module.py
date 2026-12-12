from app.core.module_types import (
    HttpPathSpec,
    IntegrationEffect,
    IntegrationEffects,
    IntegrationSpec,
    MigrationSpec,
    ModuleSpec,
    ShareAsset,
    ShareRoute,
    ShareSpec,
)
from app.modules.vault.node_types import publish_view_map

# Published while this file is imported, which is what module discovery does
# before any route runs — so both the dashboard route and the sharing module's
# read-only render find the card-type view table in their context. Importing
# `app.core.templates` here instead would deadlock discovery: it imports the
# registry that is in the middle of importing this module.
publish_view_map()

MODULE = ModuleSpec(
    id="vault",
    version="0.1.0",
    title_en="Vault",
    title_ru="Хранилище / Заметки",
    package_headers=("x-vault-unlock",),
    dashboard_url="/vault/dashboard",
    icon="≡",
    http_paths=(
        HttpPathSpec("/vault/dashboard*", nonce_page=True),
        # The browser extension's intake. Capture reads no cookie; the uploads do,
        # for the dashboard, so an extension must show a bearer token there.
        HttpPathSpec("/api/vault/capture", extension=True),
        HttpPathSpec("/api/vault/upload", extension=True, extension_needs_bearer=True),
        HttpPathSpec("/api/vault/upload/{upload_id}", extension=True, extension_needs_bearer=True),
        HttpPathSpec("/api/vault/upload/{upload_id}/finish", extension=True, extension_needs_bearer=True),
    ),
    order=30,
    router="app.modules.vault.router:router",
    models="app.modules.vault.models",
    migrations=MigrationSpec(
        path="migrations",
        baseline_revision="vault_0001",
        tables=("vault_collections", "vault_items", "vault_media_upgrades"),
        legacy_tables=("vault_collections", "vault_items"),
    ),
    templates="templates",
    share=ShareSpec(
        provider="app.modules.vault.share:PROVIDER",
        selector_key="item_ids",
        dashboard_template="vault_dashboard.html",
        api_prefix="/api/vault",
        routes=(
            ShareRoute(name="items", path="items"),
            ShareRoute(name="item_detail", path="items/{item_id}"),
            ShareRoute(name="stats", path="stats"),
            ShareRoute(name="collections", path="collections", source="relations"),
        ),
        assets=(ShareAsset(name="item_image", path="items/{item_id}/image"),),
    ),
    module_cleanup="app.modules.vault.cleanup:cleanup_module",
    tasks="app.modules.vault.tasks",
    progress_key_patterns=("vault_media:*",),
    storage_namespaces=("vault",),
    package_prefixes=("vault_all", "vault_space", "vault_sealed"),
    package_resolver="app.modules.vault.capabilities:resolve_package_resources",
    integrations=(
        IntegrationSpec(
            id="vault.capture.v1",
            handler="app.modules.vault.integrations:capture_item",
            request_model="app.contracts.vault_capture_v1:VaultCaptureRequest",
            result_model="app.contracts.vault_capture_v1:VaultCaptureResult",
            description="Create a note or bookmark in Vault.",
            effects=IntegrationEffects(
                effect=IntegrationEffect.CREATE,
                reversible=True,
                undo_integration="vault.undo.v1",
            ),
        ),
        IntegrationSpec(
            id="vault.undo.v1",
            handler="app.modules.vault.integrations:undo_capture",
            request_model="app.contracts.undo_v1:UndoRequest",
            result_model="app.contracts.undo_v1:UndoResult",
            description="Remove a Vault entry that a previous capture created.",
            contract="undo.v1",
            effects=IntegrationEffects(
                effect=IntegrationEffect.DELETE,
                idempotent=True,
            ),
        ),
        IntegrationSpec(
            id="vault.spaces.v1",
            handler="app.modules.vault.spaces:list_spaces",
            request_model="app.contracts.vault_spaces_v1:VaultSpacesRequest",
            result_model="app.contracts.vault_spaces_v1:VaultSpacesResult",
            description="List Vault collections and folder nodes as plannable spaces.",
            contract="vault.spaces.v1",
            effects=IntegrationEffects(effect=IntegrationEffect.READ, idempotent=True),
        ),
        IntegrationSpec(
            id="vault.search.documents.v1",
            contract="search.documents.v1",
            handler="app.modules.vault.search:search_documents",
            request_model="app.contracts.search_documents_v1:SearchDocumentsRequest",
            result_model="app.contracts.search_documents_v1:SearchDocumentsResult",
            description="Publish non-archived Vault items to the private search index.",
            source_tables=("vault_items",),
            effects=IntegrationEffects(effect=IntegrationEffect.READ, idempotent=True),
        ),
    ),
    # Videos are captured with yt-dlp: ffmpeg joins their streams, deno runs the
    # player code of YouTube.
    dependency_extra="vault",
    system_packages=("deno", "ffmpeg"),
)
