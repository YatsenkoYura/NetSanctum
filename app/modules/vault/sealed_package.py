"""Sealed offline packages for Vault collections: the snowden-mode producer.

One package per sealed collection (`vault_sealed_<id>`), generated on demand from
an unlocked tab: the manifest serves the passphrase-wrapped DEK from its columns,
the items endpoint opens every card in RAM and seals the snapshot under per-URL
resource keys, and media endpoints decrypt-then-reseal as a stream. Nothing here
commits: opening mutates rows in memory only, and the endpoint rolls back before
returning so a crash-shaped accident cannot persist plaintext over sealed columns.
The NSP2 container is ciphertext end to end; it is kept in the short-lived spool
cache purely so a Range resume reopens the same build, then pruned by TTL.

The NSP2 container opens on the ordinary Vault dashboard in package mode, with
the cards, the space, the stats and every card file inside it, so a sealed space
looks and behaves like any other saved one. The per-resource endpoints
(`/api/vault/sealed/<id>/items`, `/media/<id>`) remain for clients that still
fetch resources one by one; they omit posters and `size`/`sha256`, because those
would have to describe bytes that change with every fresh nonce.
"""

import asyncio
import hashlib
import io
import json
import logging
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from sqlalchemy import select

from app.core.crypto.transfer import (
    iter_sealed_chunks,
    seal_small_resource,
    transfer_resource_key,
)
from app.core.nsp2 import NspWriter, passphrase_bytes
from app.core.storage import get_storage
from app.modules.vault.images import media_type_for
from app.modules.vault.models import VaultCollection, VaultItem
from app.modules.vault.package_snapshot import (
    PACKAGE_STATIC_ASSETS,
    package_file_url,
    package_item_files,
    serialize_package_item,
    stats_from_items,
)
from app.modules.vault.schemas import VaultCollectionResponse
from app.modules.vault.sealing import (
    SEALED_FIELDS,
    derive_file_key,
    is_sealed_collection,
    open_item,
    sealed_package_id,
)
from app.modules.vault.uploads import served_media_mime

logger = logging.getLogger(__name__)

# The items JSON is built whole in RAM before it is sealed, so an unbounded vault
# would turn a download into an OOM. Media never counts here: it streams.
SEALED_SNAPSHOT_MAX_BYTES = 32 * 1024 * 1024
# Legacy non-chunked media above this is refused: it would have to be held whole
# to re-seal. Chunked media streams; this only ever bites pre-envelope files.
SEALED_LEGACY_MEDIA_MAX_BYTES = 512 * 1024 * 1024


class SealedLimitError(ValueError):
    """A sealed package would pass an offline ceiling.

    A `ValueError` so the endpoint answers 422, and its message is written for
    the person who pressed save: what is too big, by how much, and what to do.
    """


def _mib(size: int) -> str:
    return f"{size / (1024 * 1024):.1f}"


def _snapshot_too_large(size: int) -> SealedLimitError:
    return SealedLimitError(
        f"Данные карточек занимают {_mib(size)} МиБ, а офлайн-пакет вмещает не больше "
        f"{SEALED_SNAPSHOT_MAX_BYTES // (1024 * 1024)} МиБ (видео и файлы сюда не входят). "
        "Обычно это картинки, вшитые в сами карточки: вынесите их в файлы или "
        "разделите воркспейс на несколько."
    )


def _legacy_media_too_large(size: int) -> SealedLimitError:
    return SealedLimitError(
        f"Файл в старом формате хранения ({_mib(size)} МиБ) нельзя перешифровать для "
        f"офлайн-пакета: предел {SEALED_LEGACY_MEDIA_MAX_BYTES // (1024 * 1024)} МиБ. "
        "Удалите карточку с этим файлом из воркспейса или сохраните её отдельно."
    )


def _legacy_media_plaintext(storage, path: str, file_key: bytes) -> bytes:
    """A pre-chunk media file decrypted whole, refused *before* it fills memory.

    These files are one envelope, so re-sealing needs all of it at once. The size
    on disk (plaintext plus a small envelope) is checked first; only after that is
    it read, and the plaintext length is checked again as the exact figure.
    """
    stored = storage.get_file_size(path)
    if stored > SEALED_LEGACY_MEDIA_MAX_BYTES + 1024:
        raise _legacy_media_too_large(stored)
    plaintext = storage.get_file_decrypted(path, key=file_key)
    if len(plaintext) > SEALED_LEGACY_MEDIA_MAX_BYTES:
        raise _legacy_media_too_large(len(plaintext))
    return plaintext


def sealed_items_url(collection_id: int, package_id: str) -> str:
    """The exact manifest URL of a collection's sealed items snapshot.

    The exact string — query included — is also the HKDF info and the envelope
    AAD on both ends. Build it here or not at all.
    """
    return f"/api/vault/sealed/{int(collection_id)}/items?package_id={package_id}"


def sealed_media_url(item_id: int, package_id: str) -> str:
    """The exact manifest URL of one card's sealed media bytes."""
    return f"/api/vault/sealed/media/{int(item_id)}?package_id={package_id}"


async def sealed_package_resources(session, collection: VaultCollection) -> list[dict]:
    """Manifest resource descriptors for one sealed collection. Ciphertext has no
    size or hash here (fresh nonces per generation — see module docstring)."""
    package_id = sealed_package_id(collection.id)
    resources = [
        {
            "url": sealed_items_url(collection.id, package_id),
            "type": "sealed",
            "mime": "application/json",
        },
    ]
    rows = (
        (
            await session.execute(
                select(VaultItem).where(VaultItem.collection_id == collection.id).order_by(VaultItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    for item in rows:
        if not (item.image_path or item.media_path):
            continue
        if (item.media_path and item.media_key_wrap) or (
            item.image_path and item.image_key_wrap and not item.media_path
        ):
            continue
        mime = served_media_mime(item)
        if item.image_path and not item.media_path:
            mime = media_type_for(item.image_path)
        resources.append({"url": sealed_media_url(item.id, package_id), "type": "sealed", "mime": mime})
    return resources


def sealed_viewer_url(collection_id: int, package_id: str) -> str:
    """The page a sealed container opens on: the ordinary Vault dashboard.

    It is the same page, in the same package mode, as an unsealed Vault package —
    so a sealed space looks and behaves like any other saved space — and
    `collection_id` is not part of the URL because the package id names it.
    """
    return f"/vault/dashboard?package_id={package_id}"


def open_snapshot_item(private_key: bytes, item: VaultItem) -> dict:
    """One card as plain data for the sealed snapshot. In-memory only."""
    opened = open_item(private_key, item)
    fields = {field: getattr(opened, field, None) for field in SEALED_FIELDS}
    og_image = fields.get("og_image")
    if opened.image_path and isinstance(og_image, str) and og_image.startswith("data:"):
        # A blind write not yet externalized carries the picture twice: once as
        # a data URL in the payload, once as a file. The file is the copy the
        # package ships (as its own sealed resource); the duplicate only burns
        # snapshot budget toward the 32 MB ceiling.
        fields["og_image"] = None
    media = None
    if opened.image_path or opened.media_path:
        # The URL is only given when the container really carries the bytes
        # (`_media_target` is what `_sealed_media_targets` packs), so the viewer
        # never has to guess one and a blind card shows no broken element.
        target = _media_target(opened)
        media = {
            "url": sealed_media_url(opened.id, sealed_package_id(opened.collection_id)) if target else None,
            "kind": ("video" if opened.media_path else "image") if target else None,
            "mime": opened.media_mime,
            "size": opened.media_size,
            "status": opened.media_status,
            "has_image": bool(opened.image_path) and not opened.image_key_wrap,
            # A blind video is stored but unopenable until the finalize: report
            # no media rather than a resource the manifest deliberately omits.
            "has_media": bool(opened.media_path) and not opened.media_key_wrap,
        }
    return {
        "id": opened.id,
        "public_title": opened.public_title,
        "fields": fields,
        "media": media,
    }


async def build_sealed_items_plaintext(session, collection: VaultCollection, private_key: bytes) -> bytes:
    """Every sealed card of the collection as one JSON document, in id order."""
    rows = (
        (
            await session.execute(
                select(VaultItem).where(VaultItem.collection_id == collection.id).order_by(VaultItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    cards = [open_snapshot_item(private_key, item) for item in rows if item.sealed_payload]
    raw = json.dumps({"items": cards}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > SEALED_SNAPSHOT_MAX_BYTES:
        raise _snapshot_too_large(len(raw))
    return raw


def seal_items_snapshot(dek: bytes, package_id: str, collection_id: int, plaintext: bytes) -> bytes:
    """Seal an items snapshot under its own resource key."""
    url = sealed_items_url(collection_id, package_id)
    return seal_small_resource(transfer_resource_key(dek, package_id, url), url, plaintext)


def iter_sealed_media(dek: bytes, package_id: str, item: VaultItem, file_key: bytes) -> Iterator[bytes]:
    """Yield one card's media re-sealed under its resource key, header first.

    Decrypts under the file key and seals under the resource key chunk by
    chunk: the plaintext exists only in transit. Covers the card's video when
    it has one, else its image. Posters are never served sealed — a sealed
    package has no previews.
    """
    if getattr(item, "media_key_wrap", None) or (
        not item.media_path and getattr(item, "image_key_wrap", None)
    ):
        raise ValueError("The card's media is blind until the finalize re-seals it")
    storage = get_storage()
    path = item.media_path or item.image_path
    if not path:
        raise ValueError("The card holds no media")
    url = sealed_media_url(item.id, package_id)
    key = transfer_resource_key(dek, package_id, url)
    if storage.is_seekable_encrypted(path):
        total = storage.get_seekable_plaintext_size(path)
        source = storage.read_seekable_range(path, 0, total, key=file_key)
        yield from iter_sealed_chunks(key, url, source, total)
        return
    plaintext = _legacy_media_plaintext(storage, path, file_key)
    yield from iter_sealed_chunks(key, url, iter((plaintext,)), len(plaintext))


def sealed_package_title(collection: VaultCollection) -> str:
    """The manifest title. The alias — never the real name — while locked, and
    the manifest is built unlocked, so the alias is what travels in all cases."""
    return f"Vault (sealed): {collection.public_name or 'Vault'}"


def sealed_nsp_url(collection_id: int, package_id: str) -> str:
    """The exact URL of a collection's sealed NSP2 container."""
    return f"/api/vault/sealed/{int(collection_id)}/nsp?package_id={package_id}"


def sealed_nsp_manifest_entry(collection_id: int, package_id: str) -> dict:
    """The manifest's top-level ``nsp`` block for a sealed collection.

    Sealed bytes change on every build (fresh container id, salt and padding), so
    size and hash stay ``null``; the client learns the concrete hash from the
    response's ``X-NSP-Sha256`` and verifies the container structurally. The
    spool cache keeps one build stable while a Range resume is in flight.
    """
    return {
        "url": sealed_nsp_url(collection_id, package_id),
        "size": None,
        "sha256": None,
        "sealed": True,
    }


def sealed_nsp_cache_key(collection_id: int, passphrase: str) -> str:
    """An opaque spool-cache key for one collection and one passphrase.

    The key is a digest, never the passphrase: a spool directory listing must
    not reveal a secret that is also the only thing protecting the container.
    The NFC form is hashed because NSP2 derives its keys from it, so two
    spellings of one passphrase share a build and still open it. A resume looks
    the artifact up by its ETag instead, because a ``GET`` carries no passphrase.
    """
    digest = hashlib.sha256(
        b"ns:vault:nsp2:spool:v1|"
        + str(int(collection_id)).encode("ascii")
        + b"|"
        + passphrase_bytes(passphrase)
    ).hexdigest()
    return f"sealed-{int(collection_id)}-{digest[:32]}"


def sealed_nsp_package_info(collection: VaultCollection) -> dict:
    """The Index JSON ``package`` metadata for a sealed NSP2 container."""
    package_id = sealed_package_id(collection.id)
    root_url = sealed_viewer_url(collection.id, package_id)
    return {
        "schema_version": 2,
        "package": {
            "id": package_id,
            "title": sealed_package_title(collection),
            "revision": 1,
            "root_url": root_url,
            "module": {
                "id": "vault",
                "title": "Vault",
                "root_url": "/vault/dashboard",
            },
        },
        # Also at the top level, like every manifest-derived package: desktop
        # builds before the gateway learned the nested layout read only this
        # key and would open `/` (a 404) for a file that nests it alone.
        "root_url": root_url,
    }


class _IteratorReader(io.RawIOBase):
    """A blocking binary reader over an iterator of plaintext chunks.

    ``NspWriter`` reads sealed blobs in 64 KiB slices; storage yields whatever
    chunk size its envelope uses. This adapter buffers just enough to satisfy
    each read — the plaintext still exists only in transit.
    """

    def __init__(self, chunks: Iterator[bytes]) -> None:
        self._chunks = iter(chunks)
        self._buffer = b""

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:  # type: ignore[override]
        if size is None or size < 0:
            data = self._buffer + b"".join(self._chunks)
            self._buffer = b""
            return data
        while len(self._buffer) < size:
            try:
                self._buffer += next(self._chunks)
            except StopIteration:
                break
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data


def _media_target(item: VaultItem) -> tuple[str, str] | None:
    """The plaintext file and MIME an item contributes, or ``None``.

    Mirrors :func:`sealed_package_resources`: blind media has no usable file
    key and is omitted until the next unlock finalizes it.
    """
    if not (item.media_path or item.image_path):
        return None
    if (item.media_path and item.media_key_wrap) or (
        item.image_path and item.image_key_wrap and not item.media_path
    ):
        return None
    if item.media_path:
        return item.media_path, served_media_mime(item)
    return item.image_path, media_type_for(item.image_path)


def _plaintext_media_chunks(path: str, file_key: bytes) -> Iterator[bytes]:
    """Yield one item's media decrypted under its file key."""
    storage = get_storage()
    if storage.is_seekable_encrypted(path):
        total = storage.get_seekable_plaintext_size(path)
        yield from storage.read_seekable_range(path, 0, total, key=file_key)
        return
    yield _legacy_media_plaintext(storage, path, file_key)


@dataclass
class SealedSnapshot:
    """Everything a sealed container carries, as plain data held only in RAM."""

    package_id: str
    items: list[dict]
    collections: list[dict]
    stats: dict
    # (url, storage path, mime) for every card file the container re-seals.
    files: list[tuple[str, str, str]] = field(default_factory=list)


def sealed_package_json_urls(package_id: str) -> dict[str, str]:
    """The exact URLs the package-mode dashboard reads its data from."""
    query = f"package_id={package_id}"
    return {
        "stats": f"/api/vault/stats?{query}",
        "collections": f"/api/vault/collections?{query}",
        "items": f"/api/vault/package-items?{query}",
    }


def _file_mime(kind: str, path: str, item: VaultItem) -> str:
    if kind == "media":
        return served_media_mime(item)
    return media_type_for(path)


def _file_path(item: VaultItem, kind: str) -> str | None:
    return {"image": item.image_path, "media": item.media_path, "thumbnail": item.media_thumbnail_path}.get(
        kind
    )


def _decrypts(path: str, file_key: bytes) -> bool:
    """Whether the first bytes of a stored file open under `file_key`."""
    storage = get_storage()
    try:
        if storage.is_seekable_encrypted(path):
            for _chunk in storage.read_seekable_range(path, 0, 1, key=file_key):
                break
        else:
            storage.get_file_decrypted(path, key=file_key)
    except Exception:
        logger.debug("sealed package: %s does not open under its key", path, exc_info=True)
        return False
    return True


def _readable_files(item: VaultItem, present: set[str], file_key: bytes) -> set[str]:
    """Drop the files of a card that cannot be decrypted under this space's key.

    One such file — left under another space's key by a move made before files
    followed their card — failed the whole container build halfway through the
    stream. The card is packed without it (its flags then say it has no file) and
    the build goes on; the log names the card so it can be repaired.
    """
    keep = set()
    for kind in present:
        path = _file_path(item, kind)
        if path and _decrypts(path, file_key):
            keep.add(kind)
        else:
            logger.warning(
                "sealed package: item %s %s is not readable under its space's key; left out", item.id, kind
            )
    return keep


async def collect_sealed_snapshot(session, collection: VaultCollection, private_key: bytes) -> SealedSnapshot:
    """Open every card of the collection and shape it for the offline dashboard.

    Mutates the ORM rows in memory (opening restores their fields), so the
    caller must roll the session back — the endpoint does, in `finally`.
    """
    package_id = sealed_package_id(collection.id)
    rows = (
        (
            await session.execute(
                select(VaultItem)
                .where(VaultItem.collection_id == collection.id, VaultItem.is_archived.is_(False))
                .order_by(VaultItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    opened_rows = [open_item(private_key, row) for row in rows if row.sealed_payload]
    items: list[dict] = []
    files: list[tuple[str, str, str]] = []
    file_key = derive_file_key(private_key, collection.id)
    for opened in opened_rows:
        present = _readable_files(opened, package_item_files(opened), file_key)
        payload = serialize_package_item(opened, package_id, present)
        if "image" in present and isinstance(payload.get("og_image"), str):
            # A blind write not yet externalized carries the picture twice: as a
            # data URL in the payload and as a file. The file is the copy shipped.
            if payload["og_image"].startswith("data:"):
                payload["og_image"] = None
        # Inside the container the card is open, and it is plain: nothing here
        # may send the page to a lock screen that has no server to ask.
        payload["is_sealed"] = False
        payload["public_title"] = None
        payload["collection_name"] = collection.name
        items.append(payload)
        for kind, path in (
            ("image", opened.image_path),
            ("media", opened.media_path),
            ("thumbnail", opened.media_thumbnail_path),
        ):
            if kind in present and path:
                files.append(
                    (package_file_url(opened.id, kind, package_id), path, _file_mime(kind, path, opened))
                )
    collection_row = VaultCollectionResponse.model_validate(collection).model_dump()
    collection_row.update(
        {
            "parent_id": None,
            "is_encrypted": False,
            "is_locked": False,
            "public_name": None,
            "key_fingerprint": None,
            "items_count": len(items),
            "description": None,
        }
    )
    return SealedSnapshot(
        package_id=package_id,
        items=items,
        collections=[collection_row],
        stats=stats_from_items(opened_rows),
        files=files,
    )


def _static_bytes(name: str) -> bytes:
    """A static asset the dashboard links, read from disk like the app serves it."""
    directory = Path("/app/static")
    if not directory.is_dir():
        directory = Path(__file__).resolve().parents[3] / "static"
    return (directory / name).read_bytes()


def _json_bytes(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")


def write_sealed_entries(
    writer: NspWriter,
    snapshot: SealedSnapshot,
    dashboard_html: bytes,
    open_file: Callable[[str], Iterator[bytes]],
    static_asset: Callable[[str], bytes] = _static_bytes,
) -> None:
    """Add the dashboard, its data and the card files to *writer*.

    One function for the producer and the golden-fixture generator, so the
    fixture cannot drift from what the server really writes.
    """
    package_id = snapshot.package_id
    urls = sealed_package_json_urls(package_id)
    data = {
        urls["stats"]: _json_bytes(snapshot.stats),
        urls["collections"]: _json_bytes(snapshot.collections),
        urls["items"]: _json_bytes(snapshot.items),
    }
    # Same ceiling as before: the snapshot is built whole in RAM.
    snapshot_size = sum(len(blob) for blob in data.values())
    if snapshot_size > SEALED_SNAPSHOT_MAX_BYTES:
        raise _snapshot_too_large(snapshot_size)
    # The page the client opens: its URL is the index's `root_url`, so it has to
    # be a real entry or the offline gateway answers 404 for the root.
    writer.add_blob(
        f"/vault/dashboard?package_id={package_id}", dashboard_html, mime="text/html", rtype="html"
    )
    for name, kind, mime in PACKAGE_STATIC_ASSETS:
        writer.add_blob(f"/static/{name}", static_asset(name), mime=mime, rtype=kind)
    for url, blob in data.items():
        writer.add_blob(url, blob, mime="application/json", rtype="json")
    for url, path, mime in snapshot.files:
        writer.add_blob(
            url,
            _IteratorReader(open_file(path)),
            mime=mime,
            rtype="image" if mime.startswith("image/") else "binary",
        )


def _write_sealed_nsp(
    collection: VaultCollection,
    private_key: bytes,
    passphrase: str,
    snapshot: SealedSnapshot,
    dashboard_html: bytes,
    package_info: dict,
    output: BinaryIO,
) -> None:
    """Write one sealed container into *output*, streaming files as they decrypt.

    The container is sealed with the passphrase the user supplied for this
    download, so the resulting file opens offline with exactly that passphrase —
    no server-side transport phrase and no client rekey step.
    """
    file_key = derive_file_key(private_key, collection.id)
    writer = NspWriter(output, sealed=True, passphrase=passphrase, padded=True)
    write_sealed_entries(
        writer, snapshot, dashboard_html, lambda path: _plaintext_media_chunks(path, file_key)
    )
    writer.finish(package_info)


def _build_sealed_nsp(
    collection: VaultCollection,
    private_key: bytes,
    passphrase: str,
    snapshot: SealedSnapshot,
    dashboard_html: bytes,
    package_info: dict,
) -> BinaryIO:
    """Build the sealed NSP2 container in a spooled temporary file."""
    output = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        _write_sealed_nsp(collection, private_key, passphrase, snapshot, dashboard_html, package_info, output)
        output.seek(0)
        return output
    except Exception:
        output.close()
        raise


# Renders the dashboard page for the snapshot's collections and stats.
DashboardRenderer = Callable[[list[dict], dict], bytes]


async def build_sealed_nsp_file(
    session,
    collection: VaultCollection,
    private_key: bytes,
    passphrase: str,
    package_info: dict,
    render_dashboard: DashboardRenderer,
) -> BinaryIO:
    """A sealed ``FLAG_SEALED | FLAG_PADDED`` NSP2 container for one collection.

    Cards are opened in memory (rolled back by the caller) and their files are
    decrypted-read-and-re-encrypted chunk by chunk: the plaintext never leaves
    the pipeline. The caller supplies the passphrase the user will need offline;
    the container is sealed with exactly that string.
    """
    snapshot = await collect_sealed_snapshot(session, collection, private_key)
    dashboard_html = render_dashboard(snapshot.collections, snapshot.stats)
    return await asyncio.to_thread(
        _build_sealed_nsp, collection, private_key, passphrase, snapshot, dashboard_html, package_info
    )


async def build_sealed_nsp_cached(
    session,
    collection: VaultCollection,
    private_key: bytes,
    passphrase: str,
    package_info: dict,
    render_dashboard: DashboardRenderer,
) -> dict:
    """A sealed container in the short-lived spool cache, or the cached one.

    Sealed builds are random by design, so the same request must not produce a
    second container before the client has finished its Range resume. Returning
    the cached artifact keeps the bytes — and therefore the ETag — stable. The
    cache key is a digest of the passphrase, so the spool never holds it.
    """
    from app.core.packages_router import load_cached_nsp, write_cached_nsp

    cache_key = sealed_nsp_cache_key(collection.id, passphrase)
    artifact = load_cached_nsp(cache_key)
    if artifact is not None:
        return artifact

    snapshot = await collect_sealed_snapshot(session, collection, private_key)
    dashboard_html = render_dashboard(snapshot.collections, snapshot.stats)

    def build() -> dict:
        def write(sink: BinaryIO) -> None:
            _write_sealed_nsp(
                collection, private_key, passphrase, snapshot, dashboard_html, package_info, sink
            )

        return write_cached_nsp(cache_key, write)

    return await asyncio.to_thread(build)


def is_sealed_package_id(package_id: str) -> bool:
    from app.modules.vault.sealing import SEALED_PACKAGE_PREFIX

    return package_id.startswith(SEALED_PACKAGE_PREFIX + "_")


def collection_id_for_package(package_id: str) -> int:
    """The collection a sealed package id names, or ValueError for anything else."""
    from app.modules.vault.sealing import SEALED_PACKAGE_PREFIX

    prefix = SEALED_PACKAGE_PREFIX + "_"
    if not package_id.startswith(prefix):
        raise ValueError(f"Invalid sealed package ID: {package_id!r}")
    remainder = package_id.removeprefix(prefix)
    if not remainder.isdigit() or len(remainder) > 10:
        raise ValueError(f"Invalid sealed package ID: {package_id!r}")
    return int(remainder)


async def require_sealed_collection(session, collection_id: int) -> VaultCollection:
    """The sealed collection a sealed-package request names, else 404 semantics."""
    collection = await session.get(VaultCollection, collection_id)
    if collection is None or not is_sealed_collection(collection):
        raise LookupError(f"Sealed Vault {collection_id} not found")
    return collection


__all__ = [
    "SealedLimitError",
    "SealedSnapshot",
    "build_sealed_items_plaintext",
    "build_sealed_nsp_cached",
    "build_sealed_nsp_file",
    "collect_sealed_snapshot",
    "collection_id_for_package",
    "is_sealed_package_id",
    "iter_sealed_media",
    "open_snapshot_item",
    "require_sealed_collection",
    "seal_items_snapshot",
    "sealed_items_url",
    "sealed_media_url",
    "sealed_nsp_cache_key",
    "sealed_nsp_manifest_entry",
    "sealed_nsp_package_info",
    "sealed_nsp_url",
    "sealed_package_json_urls",
    "sealed_package_resources",
    "sealed_package_title",
    "write_sealed_entries",
]
