from sqlalchemy import select

from app.contracts.search_documents_v1 import (
    SearchDocument,
    SearchDocumentsRequest,
    SearchDocumentsResult,
)
from app.core.module_types import IntegrationContext
from app.modules.vault.models import VaultItem
from app.modules.vault.services import is_readable_item


async def search_documents(
    request: SearchDocumentsRequest,
    context: IntegrationContext,
) -> SearchDocumentsResult:
    result = await context.session.execute(
        select(VaultItem)
        .where(
            VaultItem.is_archived.is_(False),
            VaultItem.is_folder.is_(False),
            # Sealed items are excluded outright, not blanked. Their readable
            # columns are empty, so indexing them would only ever publish
            # "Vault item #12"; opening them to index properly would move
            # plaintext out of the vault and into a global search index.
            # `is_readable_item` rather than the payload check alone: it also
            # catches a row that landed in a sealed collection before it was
            # sealed, which the payload check would happily index.
            is_readable_item(),
        )
        .order_by(VaultItem.updated_at.desc(), VaultItem.id.desc())
        .offset(request.offset)
        .limit(request.limit + 1)
    )
    items = list(result.scalars())
    return SearchDocumentsResult(
        module_id="vault",
        documents=[
            SearchDocument(
                document_id=str(item.id),
                entity_type=item.node_type or item.entry_type or "note",
                title=(item.title or item.og_title or f"Vault item #{item.id}")[:255],
                subtitle=(item.category or item.entry_type or "")[:255] or None,
                body=(item.content or item.og_description or "")[:4000] or None,
                keywords=[str(tag)[:100] for tag in (item.tags or []) if str(tag).strip()][:50],
                updated_at=item.updated_at or item.created_at,
                open_path=f"/vault/dashboard?item={item.id}",
            )
            for item in items[: request.limit]
        ],
        next_offset=request.offset + request.limit if len(items) > request.limit else None,
    )
