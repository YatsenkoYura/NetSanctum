from sqlalchemy.ext.asyncio import AsyncSession

VAULT_PACKAGE_ID = "vault_all"


async def resolve_package_resources(package_id: str, db: AsyncSession) -> list:
    if package_id == VAULT_PACKAGE_ID or package_id.startswith("vault_space_"):
        from app.modules.vault.package_snapshot import (
            load_scope,
            package_file_resources,
            parse_package_scope,
        )
        from app.modules.vault.router import get_vault_sync_manifest

        scope = parse_package_scope(package_id)  # ValueError for a malformed id
        try:
            items, _collections = await load_scope(db, scope)
        except ValueError:
            raise ValueError(f"Invalid Vault package ID: {package_id!r}") from None
        collection_id = scope.collection_id
        manifest = await get_vault_sync_manifest(db=db, hybrid=False, collection_id=collection_id)
        return [*manifest.get("resources", []), *package_file_resources(items, scope.package_id)]

    from app.modules.vault.sealed_package import (
        collection_id_for_package,
        is_sealed_package_id,
        require_sealed_collection,
        sealed_package_resources,
    )

    if not is_sealed_package_id(package_id):
        raise ValueError("Invalid Vault package ID")
    try:
        collection = await require_sealed_collection(db, collection_id_for_package(package_id))
    except (LookupError, ValueError) as exc:
        raise ValueError(f"Invalid Vault package ID: {package_id!r}") from exc
    return await sealed_package_resources(db, collection)
