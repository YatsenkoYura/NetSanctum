from functools import lru_cache

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.modules.search.models import SearchRefreshOutbox

DOCUMENTS_CONTRACT = "search.documents.v1"
_registered = False


@lru_cache(maxsize=1)
def indexed_table_modules() -> dict[str, str]:
    """Table name to the module to reindex, as the document providers declare it."""
    from app.core.modules import module_registry

    return {
        table: record.id
        for record, integration in module_registry.integration_providers(DOCUMENTS_CONTRACT)
        for table in integration.source_tables
    }


def register_search_outbox() -> None:
    global _registered
    if _registered:
        return
    event.listen(Session, "before_flush", _enqueue_changed_modules)
    _registered = True


def unregister_search_outbox() -> None:
    global _registered
    if not _registered:
        return
    event.remove(Session, "before_flush", _enqueue_changed_modules)
    _registered = False


def _enqueue_changed_modules(session: Session, _flush_context, _instances) -> None:
    indexed = indexed_table_modules()
    changed_modules = {
        module_id
        for instance in (*session.new, *session.dirty, *session.deleted)
        if (table := getattr(instance, "__table__", None)) is not None
        and (module_id := indexed.get(table.name))
    }
    queued_modules = {item.source_module_id for item in session.new if isinstance(item, SearchRefreshOutbox)}
    for module_id in changed_modules - queued_modules:
        session.add(SearchRefreshOutbox(source_module_id=module_id))
