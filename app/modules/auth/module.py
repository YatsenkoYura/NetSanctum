from app.core.module_types import (
    HttpPathSpec,
    ModuleSpec,
)

MODULE = ModuleSpec(
    id="auth",
    version="0.1.0",
    title_en="Authentication",
    title_ru="Авторизация",
    router="app.modules.auth.router:router",
    templates="templates",
    i18n="app.modules.auth.i18n",
    http_paths=(
        # Exchanges the bootstrap token for a bearer session. No cookie is read or
        # written for an extension, so it carries no ambient authority to abuse.
        HttpPathSpec("/auth/login", extension=True),
    ),
    required=True,
)
