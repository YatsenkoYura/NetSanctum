from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.contracts.search_query_v1 import GlobalSearchRequest
from app.core.database import get_db
from app.core.module_types import IntegrationContext, IntegrationServiceError
from app.core.modules import module_registry
from app.core.security import get_current_user
from app.core.templates import templates
from app.modules.search.integrations import DOCUMENTS_CONTRACT, global_search, refresh_index, refresh_lock
from app.modules.search.models import SearchSyncState

router = APIRouter(tags=["search"])

QUERY_MAX_LENGTH = 200


def _sources() -> dict:
    return {record.id: record.spec for record, _ in module_registry.integration_providers(DOCUMENTS_CONTRACT)}


def _clean_query(value: str) -> str:
    # A hand-edited or stale URL must still get an answer, so out-of-range input
    # is clipped here instead of failing contract validation.
    return " ".join(value.split())[:QUERY_MAX_LENGTH].strip()


async def _run_search(query: str, module: str, db: AsyncSession, user):
    return await global_search(
        GlobalSearchRequest(query=query, limit=20, module_ids=[module] if module else []),
        IntegrationContext(session=db, user=user, registry=module_registry, consumer_id="search"),
    )


@router.get("/api/search")
async def search_api(
    q: str = Query(""),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Results for the quick palette, with each module's title in both languages."""
    query = _clean_query(q)
    if not query:
        return {"items": [], "modules": {}, "stale": False}
    try:
        result = await _run_search(query, "", db, user)
    except IntegrationServiceError as exc:
        raise HTTPException(status_code=503, detail="The search index is unavailable") from exc
    sources = _sources()
    return {
        "items": [hit.model_dump(mode="json") for hit in result.items],
        "modules": {
            module_id: {
                "en": spec.title_en,
                "ru": spec.title_ru,
                "icon": spec.icon,
                "player_catalog": spec.player_catalog_url,
            }
            for module_id, spec in sources.items()
        },
        "stale": result.stale,
    }


@router.get("/search", response_class=HTMLResponse, include_in_schema=False)
async def search_page(
    request: Request,
    q: str = Query(""),
    module: str = Query(""),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    sources = _sources()
    query = _clean_query(q)
    selected = module if module in sources else ""
    result = None
    unavailable = False
    if query:
        try:
            result = await _run_search(query, selected, db, user)
        except IntegrationServiceError:
            unavailable = True
    return templates.TemplateResponse(
        request,
        "search_dashboard.html",
        {
            "user": user,
            "lang": request.cookies.get("lang") or "en",
            "query": query,
            "selected": selected,
            "sources": sources,
            "result": result,
            "unavailable": unavailable,
        },
    )


@router.get("/api/search/status")
async def search_status(
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    states = list(
        (await db.scalars(select(SearchSyncState).order_by(SearchSyncState.source_module_id))).all()
    )
    return {
        "providers": [
            {
                "module_id": state.source_module_id,
                "integration_id": state.source_integration_id,
                "document_count": state.document_count,
                "last_completed_at": state.last_completed_at,
                "stale": state.last_error is not None,
            }
            for state in states
        ]
    }


@router.post("/api/search/reindex")
async def reindex_search(
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    async with refresh_lock:
        warnings = await refresh_index(
            IntegrationContext(
                session=db,
                user=user,
                registry=module_registry,
                consumer_id="search",
            ),
            force=True,
        )
    states = list(await db.scalars(select(SearchSyncState)))
    return {
        "status": "completed",
        "document_count": sum(state.document_count for state in states),
        "warnings": warnings,
    }
