from app.core.module_types import ModuleSpec

MODULE = ModuleSpec(
    id="storage",
    version="0.1.0",
    title_en="Storage Manager",
    title_ru="Хранилище",
    dashboard_url="/storage/dashboard",
    in_place_paths=("/storage/dashboard",),
    order=60,
    router="app.modules.system.storage.router:router",
    templates="templates",
    i18n="app.modules.system.storage.i18n",
    package_prefixes=("storage_manager",),
    package_resolver="app.modules.system.storage.capabilities:resolve_package_resources",
    required=True,
)
