"""
Settings module — HTTP router.

Endpoints:
    GET    /settings/              — list settings (filtered, paginated)
    POST   /settings/              — create or upsert a setting
    POST   /settings/bulk          — bulk upsert multiple settings
    GET    /settings/resolve       — resolve a key via scope hierarchy
    GET    /settings/{setting_id}  — get a single setting by ID
    PATCH  /settings/{setting_id}  — update a setting
    DELETE /settings/{setting_id}  — delete a setting
    DELETE /settings/module/{name} — delete all module settings
    GET    /settings/ui/panel      — HTMX fragment: settings panel
    POST   /settings/ui/add        — HTMX: add a setting from dashboard
    DELETE /settings/ui/{id}       — HTMX: delete a setting from dashboard
    GET    /settings/ui/database   — read-only database viewer (System menu)

All endpoints are JWT-protected. Superuser required for global/module writes.
"""

import asyncio
import logging

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import builder
from app.core.control_center import (
    PROCESS_ID,
    cancel_tracked_task,
    clear_logs,
    format_timestamp,
    module_control_state,
    read_logs,
    restart_application,
    restart_available,
    runtime_overview,
    tasks_blocking_module_change,
    tracked_tasks,
)
from app.core.database import async_engine, get_db
from app.core.module_config import (
    load_enabled_module_ids,
    reset_enabled_module_ids,
    save_enabled_module_ids,
)
from app.core.modules import module_registry
from app.core.secret_values import decrypt_secret_value, encrypt_secret_value
from app.core.security import get_current_user, verify_access_token
from app.core.templates import templates
from app.modules.system.settings import database_view, schemas, service
from app.modules.system.settings.schemas import (
    SettingBulkCreate,
    SettingCreate,
    SettingListResponse,
    SettingResolvedResponse,
    SettingResponse,
    SettingUpdate,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/settings", tags=["Settings"])


def _mask(resp: SettingResponse) -> SettingResponse:
    if resp.is_secret:
        resp.value = "••••••••"
    return resp


@router.get("/", response_model=SettingListResponse)
async def list_settings(
    scope: str | None = Query(None),
    module_name: str | None = Query(None),
    key_prefix: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    uid = None if current_user.is_superuser else current_user.id
    items, total = await service.list_settings(
        db,
        scope=scope,
        module_name=module_name,
        user_id=uid,
        key_prefix=key_prefix,
        page=page,
        page_size=page_size,
    )
    return SettingListResponse(
        items=[_mask(SettingResponse.model_validate(s)) for s in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/", response_model=SettingResponse, status_code=201)
async def create_setting(
    body: SettingCreate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if body.scope in (schemas.SettingScope.GLOBAL, schemas.SettingScope.MODULE):
        if not current_user.is_superuser:
            raise HTTPException(403, "Only superusers can modify global/module settings")
    uid = current_user.id if body.scope == schemas.SettingScope.USER else None
    setting = await service.upsert_setting(
        db,
        key=body.key,
        value=body.value,
        scope=body.scope.value,
        module_name=body.module_name,
        user_id=uid,
        description=body.description,
        value_type=body.value_type.value,
        is_secret=body.is_secret,
    )
    return _mask(SettingResponse.model_validate(setting))


@router.post("/bulk", response_model=list[SettingResponse], status_code=201)
async def bulk_create(
    body: SettingBulkCreate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    for s in body.settings:
        if s.scope in (schemas.SettingScope.GLOBAL, schemas.SettingScope.MODULE):
            if not current_user.is_superuser:
                raise HTTPException(403, "Only superusers can modify global/module settings")
    data = [
        {
            "key": s.key,
            "value": s.value,
            "scope": s.scope.value,
            "module_name": s.module_name,
            "description": s.description,
            "value_type": s.value_type.value,
            "is_secret": s.is_secret,
        }
        for s in body.settings
    ]
    results = await service.bulk_upsert(db, data, user_id=current_user.id)
    return [_mask(SettingResponse.model_validate(s)) for s in results]


@router.get("/resolve", response_model=SettingResolvedResponse)
async def resolve_setting(
    key: str = Query(...),
    module_name: str | None = Query(None),
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    setting = await service.resolve_setting(
        db,
        key=key,
        module_name=module_name,
        user_id=current_user.id,
    )
    if not setting:
        raise HTTPException(404, f"Setting '{key}' not found at any scope")
    val = setting.value if not setting.is_secret else "••••••••"
    return SettingResolvedResponse(
        key=setting.key,
        value=val,
        value_type=setting.value_type,
        resolved_scope=setting.scope,
        source_id=setting.id,
    )


@router.get("/{setting_id}", response_model=SettingResponse)
async def get_setting(
    setting_id: int,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    setting = await service.get_setting_by_id(db, setting_id)
    if not setting:
        raise HTTPException(404, "Setting not found")
    if not current_user.is_superuser:
        if setting.scope == "user" and setting.user_id != current_user.id:
            raise HTTPException(403, "Access denied")
    return _mask(SettingResponse.model_validate(setting))


@router.patch("/{setting_id}", response_model=SettingResponse)
async def update_setting(
    setting_id: int,
    body: SettingUpdate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    setting = await service.get_setting_by_id(db, setting_id)
    if not setting:
        raise HTTPException(404, "Setting not found")
    if setting.scope in ("global", "module") and not current_user.is_superuser:
        raise HTTPException(403, "Only superusers can modify global/module settings")
    if setting.scope == "user" and setting.user_id != current_user.id:
        raise HTTPException(403, "Cannot modify another user's settings")
    resulting_secret = body.is_secret if body.is_secret is not None else setting.is_secret
    if body.value is not None:
        setting.value = encrypt_secret_value(body.value) if resulting_secret else body.value
    elif body.is_secret is True and not setting.is_secret:
        setting.value = encrypt_secret_value(setting.value)
    elif body.is_secret is False and setting.is_secret:
        setting.value = decrypt_secret_value(setting.value)
    if body.description is not None:
        setting.description = body.description
    if body.value_type is not None:
        setting.value_type = body.value_type.value
    if body.is_secret is not None:
        setting.is_secret = body.is_secret
    await db.flush()
    await db.refresh(setting)
    return _mask(SettingResponse.model_validate(setting))


@router.delete("/{setting_id}", status_code=204)
async def delete_setting(
    setting_id: int,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    setting = await service.get_setting_by_id(db, setting_id)
    if not setting:
        raise HTTPException(404, "Setting not found")
    if setting.scope in ("global", "module") and not current_user.is_superuser:
        raise HTTPException(403, "Only superusers can delete global/module settings")
    if setting.scope == "user" and setting.user_id != current_user.id:
        raise HTTPException(403, "Cannot delete another user's settings")
    await service.delete_setting(db, setting_id)


@router.delete("/module/{module_name}", status_code=200)
async def delete_module_settings(
    module_name: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not current_user.is_superuser:
        raise HTTPException(403, "Only superusers can delete module settings")
    count = await service.delete_module_settings(db, module_name)
    return {"deleted": count, "module": module_name}


# ── HTMX UI Endpoints ────────────────────────────────────
async def _settings_context(db: AsyncSession, user) -> dict:
    uid = None if user.is_superuser else user.id
    items, _ = await service.list_settings(db, user_id=uid, page=1, page_size=200)
    return {"settings": items, "module_options": module_registry.records}


@router.get("/ui/control-center", include_in_schema=False)
async def control_center(request: Request, user=Depends(get_current_user)):
    return templates.TemplateResponse(
        request,
        "control_center.html",
        {"user": user, "module_state": module_control_state()},
    )


@router.get("/ui/database", include_in_schema=False)
async def ui_database(
    request: Request,
    table_name: str | None = Query(None, alias="table", max_length=128),
    page: int = Query(1, ge=1, le=1_000_000),
    order: str = Query("desc", pattern="^(asc|desc)$"),
    filter_text: str = Query("", alias="q", max_length=64),
    user=Depends(get_current_user),
):
    """Look at the database: tables, their columns and rows. Nothing here writes."""
    lang = request.cookies.get("lang") or "en"
    tables: list[database_view.TableSummary] = []
    current: database_view.TablePage | None = None
    error: str | None = None
    status_code = 200

    def load(connection):
        database_view.prepare_read_only(connection)
        found = database_view.list_tables(connection)
        if not table_name:
            return found, None, None
        try:
            return (
                found,
                database_view.read_table(connection, table_name, page=page, descending=order == "desc"),
                None,
            )
        except database_view.UnknownTableError:
            return found, None, "unknown_table"

    try:
        # A connection of its own, rolled back on close: the viewer never commits.
        async with async_engine.connect() as connection:
            tables, current, error = await connection.run_sync(load)
    except SQLAlchemyError:
        logger.exception("Database viewer query failed")
        error = "query_failed"
    if error == "unknown_table":
        status_code = 404

    needle = filter_text.strip().lower()
    visible = [item for item in tables if needle in item.name.lower()] if needle else tables
    response = templates.TemplateResponse(
        request,
        "database_viewer.html",
        {
            "user": user,
            "lang": lang,
            "tables": visible,
            "table_count": len(tables),
            "current": current,
            "selected": table_name or "",
            "filter_text": filter_text,
            "error": error,
        },
        status_code=status_code,
    )
    # It renders whatever the database holds; no cache may keep a copy.
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/ui/overview", include_in_schema=False)
async def ui_overview(request: Request, user=Depends(get_current_user)):
    return templates.TemplateResponse(
        request,
        "control_overview.html",
        {"overview": await runtime_overview()},
    )


@router.get("/ui/tasks", include_in_schema=False)
async def ui_tasks(request: Request, user=Depends(get_current_user)):
    return templates.TemplateResponse(request, "control_tasks.html", {"tasks": await tracked_tasks()})


@router.delete("/ui/tasks/{task_id}", include_in_schema=False)
async def ui_cancel_task(task_id: str, request: Request, user=Depends(get_current_user)):
    try:
        await cancel_tracked_task(task_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return templates.TemplateResponse(request, "control_tasks.html", {"tasks": await tracked_tasks()})


@router.get("/ui/logs", include_in_schema=False)
async def ui_logs(
    request: Request,
    level: str | None = Query(None),
    role: str | None = Query(None),
    query: str | None = Query(None, max_length=100),
    user=Depends(get_current_user),
):
    logs = await read_logs(limit=250, level=level, role=role, query=query)
    return templates.TemplateResponse(
        request,
        "control_logs.html",
        {
            "logs": logs,
            "selected_level": level or "",
            "selected_role": role or "",
            "query": query or "",
            "format_timestamp": format_timestamp,
        },
    )


@router.delete("/ui/logs", include_in_schema=False)
async def ui_clear_logs(request: Request, user=Depends(get_current_user)):
    await clear_logs()
    return templates.TemplateResponse(
        request,
        "control_logs.html",
        {
            "logs": [],
            "selected_level": "",
            "selected_role": "",
            "query": "",
            "format_timestamp": format_timestamp,
        },
    )


def _modules_page(request: Request, **context):
    return templates.TemplateResponse(
        request,
        "control_modules.html",
        {
            "module_state": module_control_state(),
            "restart_available": restart_available(),
            "builder_available": builder.available(),
            "build": builder.status(),
            "building": builder.busy(),
            **context,
        },
    )


@router.get("/ui/modules", include_in_schema=False)
async def ui_modules(request: Request, user=Depends(get_current_user)):
    return _modules_page(request)


@router.post("/ui/modules", include_in_schema=False)
async def ui_save_modules(
    request: Request,
    enabled_modules: list[str] = Form(default=[]),
    user=Depends(get_current_user),
):
    selectable = {
        record.id
        for record in module_registry.records
        if record.spec and not record.spec.required and module_registry.is_installed(record.id)
    }
    selected = set(enabled_modules)
    if not selected <= selectable:
        raise HTTPException(400, "Requested module is not installed or cannot be configured")
    blocked_modules = tasks_blocking_module_change(selected, await tracked_tasks())
    if blocked_modules:
        return _modules_page(
            request,
            save_error="Stop active tasks before disabling: " + ", ".join(sorted(blocked_modules)),
        )
    try:
        save_enabled_module_ids(selected)
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return _modules_page(request, saved=True)


@router.delete("/ui/modules", include_in_schema=False)
async def ui_reset_modules(request: Request, user=Depends(get_current_user)):
    try:
        reset_enabled_module_ids()
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
    return _modules_page(request, saved=True)


def _rebuild(request: Request, repositories: list[str], **context):
    try:
        builder.request(repositories)
    except builder.BuilderError as exc:
        return _modules_page(request, build_error=exc, **context)
    return _modules_page(request)


@router.post("/ui/modules/git", include_in_schema=False)
async def ui_add_module_repository(
    request: Request,
    url: str = Form(..., max_length=500),
    ref: str = Form("", max_length=100),
    access_token: str = Form("", max_length=500),
    user=Depends(get_current_user),
):
    form = {"url": url, "ref": ref}
    # The code runs with everything the application can read, so a session alone,
    # which a script on one of our pages could borrow, is not enough.
    if not verify_access_token(access_token.strip()):
        return _modules_page(request, build_error=builder.BuilderError("token"), git_form=form)
    try:
        added = builder.repository(url, ref)
    except builder.BuilderError as exc:
        return _modules_page(request, build_error=exc, git_form=form)
    address = added.partition("#")[0]
    kept = [item for item in builder.current() if item.partition("#")[0] != address]
    # A module of the dashboard's explicit list that is new here has no id yet, so
    # that list is dropped: a module just asked for must come up switched on.
    if load_enabled_module_ids()[1] == "file":
        reset_enabled_module_ids()
    return _rebuild(request, [*kept, added], git_form=form)


@router.post("/ui/modules/git/rebuild", include_in_schema=False)
async def ui_rebuild(request: Request, user=Depends(get_current_user)):
    """Build again with the same repositories, taking their newest commits."""
    return _rebuild(request, builder.current())


@router.post("/ui/modules/git/check", include_in_schema=False)
async def ui_check_module_updates(request: Request, user=Depends(get_current_user)):
    """Ask each module's repository which commit a rebuild would take now."""
    updates = await asyncio.to_thread(builder.check_updates)
    return _modules_page(request, updates=updates)


@router.delete("/ui/modules/git/{module_id}", include_in_schema=False)
async def ui_remove_module_repository(module_id: str, request: Request, user=Depends(get_current_user)):
    kept = [
        builder.repository(module["url"], module["ref"])
        for module in builder.installed()
        if module["id"] != module_id
    ]
    return _rebuild(request, kept)


@router.get("/control/build", include_in_schema=False)
async def control_build(user=Depends(get_current_user)):
    return {**builder.status(), "busy": builder.busy()}


@router.post("/ui/restart", include_in_schema=False)
async def ui_restart(request: Request, user=Depends(get_current_user)):
    if not restart_available():
        raise HTTPException(409, "Restart works only under Docker Compose")
    await restart_application()
    return _modules_page(request, restarting=PROCESS_ID)


@router.get("/control/process", include_in_schema=False)
async def control_process(user=Depends(get_current_user)):
    return {"id": PROCESS_ID}


@router.get("/control/snapshot")
async def control_snapshot(user=Depends(get_current_user)):
    return {
        "overview": await runtime_overview(),
        "modules": module_control_state(),
        "tasks": await tracked_tasks(),
    }


@router.get("/ui/panel", include_in_schema=False)
async def ui_panel(
    request: Request,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return templates.TemplateResponse(request, "control_settings.html", await _settings_context(db, user))


@router.post("/ui/add", include_in_schema=False)
async def ui_add_setting(
    request: Request,
    key: str = Form(...),
    value: str = Form(...),
    scope: str = Form("user"),
    module_name: str | None = Form(None),
    description: str | None = Form(None),
    value_type: str = Form("string"),
    is_secret: bool = Form(False),
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if scope not in {item.value for item in schemas.SettingScope}:
        raise HTTPException(400, "Invalid setting scope")
    if value_type not in {item.value for item in schemas.ValueType}:
        raise HTTPException(400, "Invalid value type")
    if scope in ("global", "module") and not user.is_superuser:
        raise HTTPException(403, "Superuser required")
    if scope == "module" and (not module_name or not module_registry.is_installed(module_name)):
        raise HTTPException(400, "Module scope requires an installed module")

    uid = user.id if scope == "user" else None
    await service.upsert_setting(
        db,
        key=key,
        value=value,
        scope=scope,
        module_name=module_name if scope == "module" else None,
        user_id=uid,
        description=description,
        value_type=value_type,
        is_secret=is_secret,
    )
    return templates.TemplateResponse(request, "control_settings.html", await _settings_context(db, user))


@router.delete("/ui/settings/{setting_id}", include_in_schema=False)
async def ui_delete_setting(
    setting_id: int,
    request: Request,
    user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    setting = await service.get_setting_by_id(db, setting_id)
    if setting:
        if setting.scope in ("global", "module") and not user.is_superuser:
            raise HTTPException(403, "Permission denied")
        if setting.scope == "user" and setting.user_id != user.id:
            raise HTTPException(403, "Permission denied")
        await service.delete_setting(db, setting_id)

    return templates.TemplateResponse(request, "control_settings.html", await _settings_context(db, user))
