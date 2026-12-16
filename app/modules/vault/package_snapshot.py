"""What the plain ``vault_all`` offline package carries, beyond the item list.

Two rules live here so the page, the endpoints and the container agree:

* A card's picture, poster and video are packed only when they can be read
  right now. A resource that answers an error fails the whole container build,
  so a card whose file is gone or still waiting for its finalize is left out
  and shows its status instead of breaking the save.
* Sealed collections never travel in this package. Their cards are already
  excluded; listing the collection would leave a workspace that asks for a
  passphrase nobody can check offline.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass

from app.core.storage import get_storage
from app.modules.vault.capabilities import VAULT_PACKAGE_ID
from app.modules.vault.images import LOCAL_IMAGE_PREFIXES, decode_data_image
from app.modules.vault.schemas import VaultItemResponse

logger = logging.getLogger(__name__)

SPACE_PACKAGE_PREFIX = "vault_space_"

# The same-origin files the dashboard page links. One list for every kind of
# package, so a plain and a sealed container cannot disagree about them, and
# `test_package_assets_cover_what_the_page_links` fails when the page grows a new
# `<script src>` or stylesheet nobody packaged (it would 404 offline, silently).
# (file in /static, resource type, MIME type)
PACKAGE_STATIC_ASSETS: tuple[tuple[str, str, str], ...] = (
    ("tailwind.css", "css", "text/css"),
    ("htmx.min.js", "js", "application/javascript"),
    ("vault-grid.js", "js", "application/javascript"),
    ("vault-viewer.js", "js", "application/javascript"),
)


@dataclass(frozen=True)
class PackageScope:
    """What one plain package covers: the whole vault, or one space and below."""

    package_id: str
    collection_id: int | None = None


def space_package_id(collection_id: int) -> str:
    return f"{SPACE_PACKAGE_PREFIX}{int(collection_id)}"


def parse_package_scope(package_id: str) -> PackageScope:
    """``vault_all`` or ``vault_space_<id>``; anything else is a ``ValueError``.

    Sealed ids are deliberately not accepted: a sealed package is built only
    inside an unlocked request, never served from these plain endpoints.
    """
    if package_id == VAULT_PACKAGE_ID:
        return PackageScope(package_id)
    if isinstance(package_id, str) and package_id.startswith(SPACE_PACKAGE_PREFIX):
        digits = package_id[len(SPACE_PACKAGE_PREFIX) :]
        if digits.isascii() and digits.isdigit() and str(int(digits)) == digits:
            return PackageScope(package_id, int(digits))
    raise ValueError(f"Invalid Vault package ID: {package_id!r}")


def scope_collections(collections: Iterable, scope: PackageScope) -> list[tuple]:
    """``(collection, parent_id)`` rows this scope may show.

    The whole vault: every plain collection. One space: that space and its plain
    descendants, with the space itself standing at the top. A sealed collection
    ends a branch — nothing below it travels either.
    """
    rows = list(collections)
    if scope.collection_id is None:
        return package_collections(rows)
    by_parent: dict = {}
    by_id = {}
    for collection in rows:
        by_id[collection.id] = collection
        by_parent.setdefault(collection.parent_id, []).append(collection)
    root = by_id.get(scope.collection_id)
    if root is None or root.is_encrypted:
        raise ValueError(f"Invalid Vault package ID: {scope.package_id!r}")
    kept = [(root, None)]
    queue = [root.id]
    while queue:
        parent_id = queue.pop(0)
        for child in by_parent.get(parent_id, []):
            if child.is_encrypted:
                continue
            kept.append((child, child.parent_id))
            queue.append(child.id)
    return kept


def scope_items(items: Iterable, collection_ids: set | None) -> list:
    """Items of the scope; ``None`` means the whole vault."""
    if collection_ids is None:
        return list(items)
    return [item for item in items if item.collection_id in collection_ids]


def stats_from_items(items: Iterable) -> dict:
    """The stats block for a package, computed from the cards it carries."""
    rows = [item for item in items if not item.is_archived]
    scores = [item.score for item in rows if item.score is not None]
    categories: dict[str, int] = {}
    tag_counts: dict[str, int] = {}
    for item in rows:
        categories[item.category or "other"] = categories.get(item.category or "other", 0) + 1
        for tag in item.tags or []:
            tag_counts[tag] = tag_counts.get(tag, 0) + 1
    top = sorted(tag_counts.items(), key=lambda pair: pair[1], reverse=True)[:15]
    return {
        "total_items": len(rows),
        "bookmarks_count": sum(1 for item in rows if item.entry_type == "bookmark"),
        "ratings_count": sum(1 for item in rows if item.entry_type == "rating"),
        "thoughts_count": sum(1 for item in rows if item.entry_type == "thought"),
        "completed_count": sum(1 for item in rows if item.status == "completed"),
        "watching_count": sum(1 for item in rows if item.status == "watching"),
        "pinned_count": sum(1 for item in rows if item.is_pinned),
        "archived_count": 0,
        "avg_score": round(sum(scores) / len(scores), 1) if scores else 0.0,
        "categories_breakdown": categories,
        "top_tags": [{"tag": tag, "count": count} for tag, count in top],
    }


def _readable(storage, path: str | None) -> bool:
    if not path:
        return False
    try:
        return bool(storage.file_exists(path))
    except Exception:  # an unreadable backend must not fail the whole save
        logger.warning("Vault package: cannot check %s", path, exc_info=True)
        return False


def package_item_files(item) -> set[str]:
    """Which of ``image``, ``media`` and ``thumbnail`` this card can serve."""
    storage = get_storage()
    files: set[str] = set()
    if not getattr(item, "image_key_wrap", None) and _readable(storage, getattr(item, "image_path", None)):
        files.add("image")
    if not getattr(item, "media_key_wrap", None):
        if _readable(storage, getattr(item, "media_path", None)):
            files.add("media")
            if _readable(storage, getattr(item, "media_thumbnail_path", None)):
                files.add("thumbnail")
    return files


def package_file_url(item_id: int, kind: str, package_id: str) -> str:
    """The address of one card file inside a package."""
    return f"/api/vault/items/{item_id}/{kind}?package_id={package_id}"


def serialize_package_item(item, package_id: str, files: set[str] | None = None) -> dict:
    """One card as the offline dashboard reads it.

    The dashboard decides whether to ask for a picture or a video from
    `has_image` / `has_media`, and the plain response model leaves both false —
    so without these the package carried the files and nothing ever requested
    them. A flag is only raised for a file the package also packs, which is
    what keeps the page and the container in agreement.
    """
    files = package_item_files(item) if files is None else files
    serialized = VaultItemResponse.model_validate(item).model_dump()
    image = serialized.get("og_image")
    if image and not image.lower().startswith(LOCAL_IMAGE_PREFIXES):
        serialized["og_image"] = None
    serialized["has_image"] = "image" in files or bool(decode_data_image(serialized.get("og_image")))
    serialized["has_media"] = "media" in files
    serialized["media_status"] = getattr(item, "media_status", None)
    duration = getattr(item, "media_duration", None)
    serialized["media_duration"] = int(duration) if isinstance(duration, (int, float)) else None
    # The card is open inside the package, whatever it was at rest.
    serialized["is_locked"] = False
    serialized["media_url"] = None
    if "thumbnail" in files and not serialized["has_image"]:
        serialized["og_image"] = package_file_url(item.id, "thumbnail", package_id)
    return serialized


def package_file_resources(items: Iterable, package_id: str = VAULT_PACKAGE_ID) -> list[dict]:
    """Manifest resources for every packable card file."""
    resources: list[dict] = []
    for item in items:
        for kind in sorted(package_item_files(item)):
            resources.append(
                {
                    "url": package_file_url(item.id, kind, package_id),
                    "type": "image" if kind in ("image", "thumbnail") else "binary",
                }
            )
    return resources


def package_collections(collections: Iterable) -> list[tuple]:
    """``(collection, parent_id)`` for plain collections only.

    A child of a sealed collection moves up to the nearest plain ancestor. The
    new parent is returned beside the row, never assigned to it: these are live
    ORM objects and an assignment would flush on the next commit.
    """
    rows = list(collections)
    by_id = {collection.id: collection for collection in rows}

    def visible_parent(parent_id):
        seen = set()
        while parent_id is not None and parent_id not in seen:
            seen.add(parent_id)
            parent = by_id.get(parent_id)
            if parent is None:
                return None
            if not parent.is_encrypted:
                return parent_id
            parent_id = parent.parent_id
        return None

    kept = []
    for collection in rows:
        if collection.is_encrypted:
            continue
        kept.append((collection, visible_parent(collection.parent_id)))
    return kept


async def load_scope(db, scope: PackageScope) -> tuple[list, list[tuple]]:
    """``(items, [(collection, parent_id), ...])`` for one plain package."""
    from app.modules.vault.services import list_collections, list_vault_package_items

    collections = scope_collections(await list_collections(db), scope)
    ids = None if scope.collection_id is None else {collection.id for collection, _ in collections}
    return scope_items(await list_vault_package_items(db), ids), collections
