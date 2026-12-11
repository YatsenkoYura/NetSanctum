from app.core.module_types import (
    HttpPathSpec,
    MigrationSpec,
    ModuleSpec,
)

MODULE = ModuleSpec(
    id="sharing",
    version="0.1.0",
    title_en="Sharing",
    title_ru="Общий доступ",
    dashboard_url="/shares/dashboard",
    in_place_paths=("/shares/dashboard",),
    http_paths=(
        HttpPathSpec("/s/*", private_page=True),
        # A guest has only the link; the password travels in the body.
        HttpPathSpec("/s/*/access", cross_site=True),
        HttpPathSpec("/s/*/unlock", cross_site=True),
    ),
    order=90,
    router="app.modules.system.sharing.router:router",
    models="app.modules.system.sharing.models",
    migrations=MigrationSpec(
        path="migrations",
        baseline_revision="sharing_0001",
        tables=("share_links",),
    ),
    templates="templates",
    required=True,
)
