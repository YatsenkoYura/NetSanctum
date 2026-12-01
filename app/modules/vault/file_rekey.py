"""Re-encrypt a card's files when the card changes spaces.

A sealed space's files are encrypted under that space's own file key, derived
from its private key and its id. Moving a card re-sealed its text under the new
space's key but left the picture, the video and the poster under the old one, so
the new space opened the card and then failed to decrypt its media halfway
through the response ("Response content shorter than Content-Length"). The same
held for a plain card filed into a sealed space: its files stayed under the
application key, which the sealed reader never tries for media.

So the files travel with the card, re-encrypted on the way:

* read under the key they are stored under now — the source space's file key,
  the application key for a plain card, or a blind item key (a file the next
  unlock was going to finalize), opened with the source space's private key;
* written under the target's file key when this tab has the target open, and
  otherwise as a blind write wrapped to the target's inbox: the target's next
  unlock finalizes it, exactly as it does for a download that arrived locked.

Old files are deleted only after the rows are committed; new files are deleted
if anything fails before that.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field

from app.core.storage import get_storage

logger = logging.getLogger(__name__)


@dataclass
class RekeyPlan:
    """What a move wrote and what it replaced, for the commit-or-undo step."""

    written: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)

    def discard_written(self) -> None:
        storage = get_storage()
        for path in self.written:
            try:
                storage.delete_file(path)
            except Exception:
                logger.debug("could not remove a re-encrypted file", exc_info=True)

    def discard_stale(self) -> None:
        storage = get_storage()
        for path in self.stale:
            try:
                storage.delete_file(path)
            except Exception:
                logger.debug("could not remove a replaced file", exc_info=True)


def _has_files(row) -> bool:
    return bool(row.image_path or row.media_path or row.media_thumbnail_path)


def _source_key(
    row,
    kind: str,
    *,
    source_private_key: bytes | None,
    source_collection_id: int | None,
    source_file_key: bytes | None,
) -> bytes | None:
    """The key a file of this row is stored under right now."""
    from app.core.crypto.asymmetric import SealedWrite, open_inbox_key
    from app.modules.vault.tasks import IMAGE_KEY_KIND, MEDIA_KEY_KIND

    wrap = row.image_key_wrap if kind == "image" else row.media_key_wrap
    if not wrap:
        return source_file_key
    if source_private_key is None or source_collection_id is None:
        raise ValueError("a blind file can only be moved out of an unlocked space")
    return open_inbox_key(
        SealedWrite(payload="", wrapped_key=wrap),
        source_private_key,
        collection_id=source_collection_id,
        kind=IMAGE_KEY_KIND if kind == "image" else MEDIA_KEY_KIND,
        row_id=row.id,
    )


def _blind_key(target_id: int, row_id: int, inbox_public_b64: str | None, kind: str) -> tuple[bytes, str]:
    from app.core.crypto.asymmetric import rewrap_inbox_key
    from app.core.crypto.kdf import new_data_key
    from app.modules.vault.tasks import IMAGE_KEY_KIND, MEDIA_KEY_KIND

    public = base64.b64decode(inbox_public_b64 or "")
    if len(public) != 32:
        raise ValueError("the target space has no inbox key")
    key = new_data_key()
    wrap = rewrap_inbox_key(
        key,
        public,
        collection_id=target_id,
        kind=IMAGE_KEY_KIND if kind == "image" else MEDIA_KEY_KIND,
        row_id=row_id,
    )
    return key, wrap


def _suffix(path: str, default: str) -> str:
    """`mp4.enc` from `.../abcd.mp4.enc`: the new file keeps its old shape."""
    parts = str(path).rsplit("/", 1)[-1].split(".")
    if len(parts) >= 3 and parts[-1] == "enc" and parts[-2]:
        return f"{parts[-2]}.enc"
    return default


def rekey_row_files(
    row,
    plan: RekeyPlan,
    *,
    source_collection_id: int | None,
    source_private_key: bytes | None,
    source_file_key: bytes | None,
    target_id: int,
    target_file_key: bytes | None,
    target_inbox_public_b64: str | None,
) -> None:
    """Re-encrypt one row's files for the target space and point the row at them.

    Synchronous and streaming: a video is decrypted chunk by chunk straight into
    the new envelope, never held whole. Call it in a worker thread.
    """
    if not _has_files(row):
        return
    from app.modules.vault.images import media_type_for, store_image_bytes
    from app.modules.vault.tasks import MEDIA_BLIND_STATUS, sealed_media_path

    storage = get_storage()
    source = {
        "source_private_key": source_private_key,
        "source_collection_id": source_collection_id,
        "source_file_key": source_file_key,
    }

    if row.image_path:
        old = row.image_path
        read_key = _source_key(row, "image", **source)
        with storage.get_file_stream_decrypted(old, key=read_key) as plain:
            content = plain.read()
        if target_file_key is not None:
            write_key, wrap = target_file_key, None
        else:
            write_key, wrap = _blind_key(target_id, row.id, target_inbox_public_b64, "image")
        new = store_image_bytes(content, media_type_for(old), row.id, key=write_key, sealed=True)
        plan.written.append(new)
        plan.stale.append(old)
        row.image_path = new
        row.image_key_wrap = wrap

    if row.media_path or row.media_thumbnail_path:
        read_key = _source_key(row, "media", **source)
        if target_file_key is not None:
            write_key, wrap = target_file_key, None
        else:
            write_key, wrap = _blind_key(target_id, row.id, target_inbox_public_b64, "media")
        if row.media_path:
            old = row.media_path
            new = sealed_media_path(target_id, row.id, _suffix(old, "media.enc"))
            length = storage.get_seekable_plaintext_size(old) if storage.is_seekable_encrypted(old) else None
            with storage.get_file_stream_decrypted(old, key=read_key) as plain:
                storage.save_file_encrypted_seekable(plain, new, key=write_key, length=length)
            plan.written.append(new)
            plan.stale.append(old)
            row.media_path = new
        if row.media_thumbnail_path:
            old = row.media_thumbnail_path
            try:
                with storage.get_file_stream_decrypted(old, key=read_key) as plain:
                    content = plain.read()
                new = sealed_media_path(target_id, row.id, _suffix(old, "jpg.enc"))
                storage.save_file_encrypted(content, new, key=write_key)
                plan.written.append(new)
                row.media_thumbnail_path = new
            except Exception:
                # A poster is best-effort everywhere else too; a card without one
                # still plays, a card whose poster blocked the move does not move.
                logger.debug("dropped the poster of item %s on a move", row.id, exc_info=True)
                row.media_thumbnail_path = None
            plan.stale.append(old)
        row.media_key_wrap = wrap
        if row.media_path:
            if wrap:
                row.media_status = MEDIA_BLIND_STATUS
            elif row.media_status == MEDIA_BLIND_STATUS:
                row.media_status = "completed"


__all__ = ["RekeyPlan", "rekey_row_files"]
