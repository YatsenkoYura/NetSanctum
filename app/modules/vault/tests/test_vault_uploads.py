"""Files uploaded from the dashboard: type sniffing, storage per collection kind.

The upload is the third way a card gets media (after the extension's pictures
and the worker's video downloads), so these pin that it lands on the same
roads: application key in a plain space, the collection's file key in an open
sealed one, a blind write in a locked one — and that nothing half-made remains
when it is refused.
"""

import asyncio
import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers, UploadFile

from app.core.database import Base
from app.core.storage import LocalStorage
from app.modules.vault.models import VaultCollection, VaultItem
from app.modules.vault.node_types import NodeType
from app.modules.vault.uploads import UploadRejectedError, classify_upload, served_media_mime, stream_length

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
OGG = b"OggS" + b"\x00" * 60
MP3 = b"ID3\x04" + b"\x00" * 60
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 30 + b"webm" + b"\x00" * 26


def ftyp(brand: bytes) -> bytes:
    return b"\x00\x00\x00\x20ftyp" + brand + b"\x00" * 48


class ClassifyTests(unittest.TestCase):
    def test_each_family_is_read_from_its_bytes(self):
        cases = [
            (PNG, None, NodeType.IMAGE, "image/png"),
            (b"\xff\xd8\xff\xe0" + b"\x00" * 40, None, NodeType.IMAGE, "image/jpeg"),
            (b"GIF89a" + b"\x00" * 40, None, NodeType.IMAGE, "image/gif"),
            (b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 40, None, NodeType.IMAGE, "image/webp"),
            (b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 40, None, NodeType.AUDIO, "audio/wav"),
            (b"fLaC" + b"\x00" * 40, None, NodeType.AUDIO, "audio/flac"),
            (OGG, None, NodeType.AUDIO, "audio/ogg"),
            (MP3, None, NodeType.AUDIO, "audio/mpeg"),
            (b"\xff\xfb\x90\x00" + b"\x00" * 40, None, NodeType.AUDIO, "audio/mpeg"),
            (ftyp(b"M4A "), None, NodeType.AUDIO, "audio/mp4"),
            (ftyp(b"isom"), "audio/mp4", NodeType.AUDIO, "audio/mp4"),
            (ftyp(b"isom"), None, NodeType.VIDEO, "video/mp4"),
            (ftyp(b"qt  "), None, NodeType.VIDEO, "video/quicktime"),
            (WEBM, "audio/webm;codecs=opus", NodeType.AUDIO, "audio/webm"),
            (WEBM, "video/webm", NodeType.VIDEO, "video/webm"),
            (
                b"\x1a\x45\xdf\xa3" + b"\x00" * 20 + b"matroska" + b"\x00" * 30,
                None,
                NodeType.VIDEO,
                "video/x-matroska",
            ),
        ]
        for head, declared, node_type, mime in cases:
            with self.subTest(mime=mime, declared=declared):
                kind = classify_upload(head, declared)
                self.assertEqual(node_type, kind.node_type)
                self.assertEqual(mime, kind.mime)

    def test_the_declared_type_cannot_change_the_family(self):
        # A picture announced as sound is still a picture.
        self.assertEqual(NodeType.IMAGE, classify_upload(PNG, "audio/mpeg").node_type)
        self.assertEqual(NodeType.AUDIO, classify_upload(MP3, "video/mp4").node_type)

    def test_unknown_bytes_are_refused_with_a_readable_reason(self):
        for head in (b"%PDF-1.7" + b"\x00" * 40, b"PK\x03\x04" + b"\x00" * 40, b""):
            with self.subTest(head=head[:4]):
                with self.assertRaises(UploadRejectedError) as raised:
                    classify_upload(head, "video/mp4")
                self.assertIn("не поддерживается", str(raised.exception))

    def test_size_limits(self):
        with self.assertRaises(UploadRejectedError):
            stream_length(io.BytesIO(b""), 10)
        with self.assertRaises(UploadRejectedError) as raised:
            stream_length(io.BytesIO(b"x" * 11), 10)
        self.assertIn("слишком большой", str(raised.exception))
        self.assertEqual(10, stream_length(io.BytesIO(b"x" * 10), 10))

    def test_served_type_falls_back_by_card_type(self):
        class Row:
            media_mime = None
            node_type = "audio"

        self.assertEqual("audio/mpeg", served_media_mime(Row()))
        Row.node_type = "video"
        self.assertEqual("video/mp4", served_media_mime(Row()))
        Row.media_mime = "audio/ogg"
        self.assertEqual("audio/ogg", served_media_mime(Row()))


class _Session:
    """The slice of AsyncSession the upload path touches, over sqlite."""

    def __init__(self, session):
        self.session = session

    def add(self, row):
        self.session.add(row)

    async def flush(self):
        self.session.flush()

    async def refresh(self, row):
        self.session.refresh(row)

    async def execute(self, statement, parameters=None):
        return self.session.execute(statement, parameters or {})

    async def get(self, model, ident):
        return self.session.get(model, ident)

    async def delete(self, row):
        self.session.delete(row)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()


def upload(data: bytes, name: str, content_type: str) -> UploadFile:
    return UploadFile(
        file=io.BytesIO(data),
        filename=name,
        headers=Headers({"content-type": content_type}),
    )


class _UploadCase(unittest.TestCase):
    """Database and storage for the endpoint tests; no tests of its own."""

    def setUp(self):
        self.engine = sa.create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.addCleanup(self.engine.dispose)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = LocalStorage(str(Path(directory.name) / "storage"))
        for target in (
            "app.modules.vault.router.get_storage",
            "app.modules.vault.images.get_storage",
            "app.modules.vault.file_rekey.get_storage",
        ):
            patcher = patch(target, return_value=self.storage)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, file, **form):
        from app.modules.vault.router import upload_item

        defaults = {
            "collection_id": None,
            "title": None,
            "content": None,
            "public_title": None,
            "duration": None,
            "width": None,
            "height": None,
            "poster": None,
            "parent_id": None,
        }
        defaults.update(form)
        return asyncio.run(
            upload_item(file=file, db=_Session(self.db), user=None, unlock_token="", **defaults)
        )

    def read_media(self, row, key=None) -> bytes:
        size = self.storage.get_seekable_plaintext_size(row.media_path)
        return b"".join(self.storage.read_seekable_range(row.media_path, 0, size, key=key))

    def sealed_collection(self, collection_id=5):
        from app.modules.vault.crypto import generate_inbox_keypair

        private, public = generate_inbox_keypair()
        row = VaultCollection(
            id=collection_id,
            name="Приватное",
            is_encrypted=True,
            public_name="Зашифрованный Vault",
            inbox_public_key=base64.b64encode(public).decode(),
        )
        self.db.add(row)
        self.db.commit()
        return row, private


class UploadEndpointTests(_UploadCase):
    def test_a_voice_message_becomes_a_playable_audio_card(self):
        data = OGG + bytes(range(256)) * 600
        payload = self.call(upload(data, "voice 2026-11-30.ogg", "audio/ogg"), duration=12.7)
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual(NodeType.AUDIO, row.node_type)
        self.assertEqual("voice 2026-11-30", row.title)
        self.assertEqual("audio/ogg", row.media_mime)
        self.assertEqual("completed", row.media_status)
        self.assertEqual(13, row.media_duration)
        self.assertEqual(len(data), row.media_size)
        self.assertTrue(self.storage.is_seekable_encrypted(row.media_path))
        self.assertEqual(data, self.read_media(row))
        self.assertTrue(payload["has_media"])

    def test_a_video_keeps_the_poster_the_browser_drew(self):
        poster = "data:image/png;base64," + base64.b64encode(PNG).decode()
        payload = self.call(
            upload(ftyp(b"isom") + b"\x01" * 5000, "clip.mp4", "video/mp4"),
            poster=poster,
            width=1280,
            height=720,
        )
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual(NodeType.VIDEO, row.node_type)
        self.assertIsNotNone(row.image_path)
        self.assertIsNone(row.og_image)
        self.assertEqual((1280, 720), (row.media_width, row.media_height))

    def test_a_picture_goes_through_the_image_intake(self):
        payload = self.call(upload(PNG + b"\x02" * 100, "shot.png", "image/png"))
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual(NodeType.IMAGE, row.node_type)
        self.assertIsNotNone(row.image_path)
        self.assertIsNone(row.media_path)

    def test_a_refused_file_leaves_no_card_and_no_file(self):
        with self.assertRaises(HTTPException) as raised:
            self.call(upload(b"%PDF-1.7" + b"\x00" * 100, "doc.pdf", "application/pdf"))
        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual(0, self.db.query(VaultItem).count())

    def test_a_failed_write_removes_the_plain_card(self):
        with patch.object(self.storage, "save_file_encrypted_seekable", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.call(upload(MP3 + b"\x00" * 100, "a.mp3", "audio/mpeg"))
        self.assertEqual(0, self.db.query(VaultItem).count())

    def test_open_sealed_space_stores_under_the_file_key_and_seals_the_type(self):
        from app.modules.vault.sealing import derive_file_key

        collection, private = self.sealed_collection()
        file_key = derive_file_key(private, collection.id)
        data = MP3 + b"\x07" * 3000
        with patch("app.modules.vault.router.file_key_for_write", AsyncMock(return_value=(file_key, False))):
            payload = self.call(upload(data, "secret.mp3", "audio/mpeg"), collection_id=collection.id)
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual(NodeType.AUDIO, row.node_type)
        self.assertTrue(row.media_path.startswith(f"vault/{collection.id}/{row.id}/"))
        self.assertIsNone(row.media_key_wrap)
        # The type is content: sealed into the payload, gone from the column.
        self.assertIsNone(row.media_mime)
        self.assertNotIn("secret", row.title or "")
        self.assertIsNotNone(row.sealed_payload)
        self.assertEqual(data, self.read_media(row, key=file_key))
        # Served by card type while the row says nothing.
        self.assertEqual("audio/mpeg", served_media_mime(row))

    def test_locked_sealed_space_takes_a_blind_write(self):
        collection, _private = self.sealed_collection()
        with patch("app.modules.vault.router.file_key_for_write", AsyncMock(return_value=(None, True))):
            payload = self.call(
                upload(OGG + b"\x03" * 2000, "v.ogg", "audio/ogg"), collection_id=collection.id
            )
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual("blind", row.media_status)
        self.assertIsNotNone(row.media_key_wrap)
        self.assertIsNotNone(row.sealed_payload)

    def test_locked_sealed_space_without_an_inbox_key_refuses_cleanly(self):
        collection, _private = self.sealed_collection()
        collection.inbox_public_key = None
        self.db.commit()
        with patch("app.modules.vault.router.file_key_for_write", AsyncMock(return_value=(None, True))):
            with self.assertRaises(HTTPException) as raised:
                self.call(upload(OGG + b"\x03" * 200, "v.ogg", "audio/ogg"), collection_id=collection.id)
        self.assertEqual(423, raised.exception.status_code)
        self.assertEqual(0, self.db.query(VaultItem).count())

    def test_an_unknown_space_is_a_404(self):
        with self.assertRaises(HTTPException) as raised:
            self.call(upload(MP3 + b"\x00" * 10, "a.mp3", "audio/mpeg"), collection_id=999)
        self.assertEqual(404, raised.exception.status_code)


JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 60


class ReplaceImageTests(_UploadCase):
    """A picture pasted into an open note attaches to that note."""

    def note(self, collection_id=None) -> VaultItem:
        row = VaultItem(
            entry_type="thought", node_type="note", title="Заметка", tags=[], collection_id=collection_id
        )
        self.db.add(row)
        self.db.commit()
        return row

    def put(self, item_id, file, token=""):
        from app.modules.vault.router import replace_item_image

        return asyncio.run(
            replace_item_image(
                item_id=item_id, file=file, db=_Session(self.db), user=None, unlock_token=token
            )
        )

    def test_a_note_gains_an_image_and_stays_a_note(self):
        row = self.note()
        result = self.put(row.id, upload(PNG + b"\x05" * 50, "p.png", "image/png"))
        self.db.expire_all()
        row = self.db.get(VaultItem, row.id)
        self.assertEqual({"id": row.id, "has_image": True}, result)
        self.assertEqual("note", row.node_type)
        self.assertTrue(self.storage.file_exists(row.image_path))

    def test_replacing_removes_the_previous_file(self):
        row = self.note()
        self.put(row.id, upload(PNG + b"\x05" * 50, "p.png", "image/png"))
        self.db.expire_all()
        first = self.db.get(VaultItem, row.id).image_path
        self.put(row.id, upload(JPEG, "p.jpg", "image/jpeg"))
        self.db.expire_all()
        second = self.db.get(VaultItem, row.id).image_path
        self.assertNotEqual(first, second)
        self.assertFalse(self.storage.file_exists(first))
        self.assertTrue(self.storage.file_exists(second))

    def test_only_pictures_are_accepted(self):
        row = self.note()
        with self.assertRaises(HTTPException) as raised:
            self.put(row.id, upload(MP3 + b"\x00" * 20, "a.mp3", "audio/mpeg"))
        self.assertEqual(422, raised.exception.status_code)

    def test_a_locked_sealed_card_needs_the_unlock(self):
        collection, _private = self.sealed_collection()
        row = self.note(collection_id=collection.id)
        with self.assertRaises(HTTPException) as raised:
            self.put(row.id, upload(PNG + b"\x05" * 50, "p.png", "image/png"))
        self.assertEqual(423, raised.exception.status_code)
        self.db.expire_all()
        self.assertIsNone(self.db.get(VaultItem, row.id).image_path)


class NoteAttachmentTests(_UploadCase):
    """Media added to an open note hangs under it and is shown inside it."""

    def note(self, node_type="note", collection_id=None) -> VaultItem:
        row = VaultItem(
            entry_type="thought", node_type=node_type, title="Заметка", tags=[], collection_id=collection_id
        )
        self.db.add(row)
        self.db.commit()
        return row

    def test_an_upload_with_a_parent_belongs_to_that_note(self):
        note = self.note()
        payload = self.call(
            upload(OGG + b"\x01" * 500, "v.ogg", "audio/ogg"), parent_id=note.id, collection_id=999
        )
        child = self.db.get(VaultItem, payload["id"])
        self.assertEqual(note.id, child.parent_id)
        # The note's space, not whatever the form claimed.
        self.assertIsNone(child.collection_id)

    def test_only_notes_take_attachments(self):
        picture = self.note(node_type="image")
        with self.assertRaises(HTTPException) as raised:
            self.call(upload(OGG + b"\x01" * 50, "v.ogg", "audio/ogg"), parent_id=picture.id)
        self.assertEqual(422, raised.exception.status_code)
        with self.assertRaises(HTTPException) as raised:
            self.call(upload(OGG + b"\x01" * 50, "v.ogg", "audio/ogg"), parent_id=999)
        self.assertEqual(404, raised.exception.status_code)

    def test_the_grid_leaves_attachments_out_and_counts_them(self):
        from app.modules.vault.services import attachment_counts, list_vault_items

        note = self.note()
        for name in ("a.ogg", "b.ogg"):
            self.call(upload(OGG + b"\x01" * 50, name, "audio/ogg"), parent_id=note.id)
        loose = self.call(upload(MP3 + b"\x00" * 50, "c.mp3", "audio/mpeg"))
        session = _Session(self.db)
        grid = asyncio.run(list_vault_items(session, hide_attachments=True))
        self.assertEqual({note.id, loose["id"]}, {row.id for row in grid})
        everything = asyncio.run(list_vault_items(session))
        self.assertEqual(4, len(everything))
        inside = asyncio.run(list_vault_items(session, parent_id=note.id))
        self.assertEqual(2, len(inside))
        self.assertEqual({note.id: 2}, asyncio.run(attachment_counts(session, [note.id, loose["id"]])))

    def test_deleting_the_note_takes_its_media_and_files(self):
        from app.modules.vault.services import delete_vault_item

        note = self.note()
        child = self.call(upload(OGG + b"\x01" * 500, "v.ogg", "audio/ogg"), parent_id=note.id)
        path = self.db.get(VaultItem, child["id"]).media_path
        self.assertTrue(self.storage.file_exists(path))
        with patch("app.core.storage.get_storage", return_value=self.storage):
            asyncio.run(delete_vault_item(_Session(self.db), self.db.get(VaultItem, note.id)))
        self.db.expire_all()
        self.assertIsNone(self.db.get(VaultItem, child["id"]))
        self.assertFalse(self.storage.file_exists(path))


class MoveKeepsFilesReadableTests(_UploadCase):
    """A card's files follow it between spaces, under the new space's key."""

    def two_sealed(self):
        a, a_private = self.sealed_collection(5)
        b, b_private = self.sealed_collection(6)
        return a, a_private, b, b_private

    def sealed_collection(self, collection_id=5):
        from app.modules.vault.crypto import generate_inbox_keypair

        private, public = generate_inbox_keypair()
        row = VaultCollection(
            id=collection_id,
            name=f"Закрытое {collection_id}",
            is_encrypted=True,
            public_name="Зашифрованный Vault",
            inbox_public_key=base64.b64encode(public).decode(),
        )
        self.db.add(row)
        self.db.commit()
        return row, private

    def uploaded(self, collection, private, data=None):
        from app.modules.vault.sealing import derive_file_key

        key = derive_file_key(private, collection.id)
        data = data or OGG + bytes(range(256)) * 700
        with patch("app.modules.vault.router.file_key_for_write", AsyncMock(return_value=(key, False))):
            payload = self.call(upload(data, "v.ogg", "audio/ogg"), collection_id=collection.id)
        return self.db.get(VaultItem, payload["id"]), data

    def test_sealed_to_sealed_media_opens_under_the_target_key(self):
        from app.modules.vault.sealing import derive_file_key, move_sealed_item

        a, a_private, b, b_private = self.two_sealed()
        row, data = self.uploaded(a, a_private)
        old_path = row.media_path
        b_key = derive_file_key(b_private, b.id)
        asyncio.run(move_sealed_item(_Session(self.db), row, b, a_private, target_file_key=b_key))
        self.db.expire_all()
        moved = self.db.get(VaultItem, row.id)
        self.assertEqual(b.id, moved.collection_id)
        self.assertTrue(moved.media_path.startswith(f"vault/{b.id}/{row.id}/"))
        self.assertEqual(data, self.read_media(moved, key=b_key))
        self.assertIsNone(moved.media_key_wrap)
        self.assertFalse(self.storage.file_exists(old_path))

    def test_sealed_to_a_locked_sealed_space_becomes_a_blind_write(self):
        from app.modules.vault.sealing import move_sealed_item

        a, a_private, b, _b_private = self.two_sealed()
        row, _data = self.uploaded(a, a_private)
        asyncio.run(move_sealed_item(_Session(self.db), row, b, a_private, target_file_key=None))
        self.db.expire_all()
        moved = self.db.get(VaultItem, row.id)
        self.assertEqual("blind", moved.media_status)
        self.assertIsNotNone(moved.media_key_wrap)

    def test_a_blind_file_can_be_moved_out_of_an_unlocked_space(self):
        from app.modules.vault.sealing import derive_file_key, move_sealed_item

        a, a_private, b, b_private = self.two_sealed()
        data = OGG + b"\x05" * 3000
        with patch("app.modules.vault.router.file_key_for_write", AsyncMock(return_value=(None, True))):
            payload = self.call(upload(data, "v.ogg", "audio/ogg"), collection_id=a.id)
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual("blind", row.media_status)
        b_key = derive_file_key(b_private, b.id)
        asyncio.run(move_sealed_item(_Session(self.db), row, b, a_private, target_file_key=b_key))
        self.db.expire_all()
        moved = self.db.get(VaultItem, row.id)
        self.assertEqual(data, self.read_media(moved, key=b_key))
        self.assertEqual("completed", moved.media_status)

    def test_a_plain_card_filed_into_a_sealed_space_keeps_its_files(self):
        from app.modules.vault.schemas import VaultItemUpdate
        from app.modules.vault.sealing import derive_file_key
        from app.modules.vault.services import update_vault_item

        b, b_private = self.sealed_collection(6)
        payload = self.call(upload(MP3 + bytes(range(200)) * 50, "m.mp3", "audio/mpeg"))
        row = self.db.get(VaultItem, payload["id"])
        data = self.read_media(row)
        b_key = derive_file_key(b_private, b.id)
        asyncio.run(
            update_vault_item(
                _Session(self.db), row, VaultItemUpdate(collection_id=b.id), target_file_key=b_key
            )
        )
        self.db.expire_all()
        moved = self.db.get(VaultItem, row.id)
        self.assertEqual(b.id, moved.collection_id)
        self.assertEqual(data, self.read_media(moved, key=b_key))

    def test_a_failure_leaves_no_new_files_and_the_old_ones_in_place(self):
        from app.modules.vault.sealing import derive_file_key, move_sealed_item

        a, a_private, b, b_private = self.two_sealed()
        row, _data = self.uploaded(a, a_private)
        old_path = row.media_path
        before = (
            {p for p in Path(self.storage.root).rglob("*") if p.is_file()}
            if hasattr(self.storage, "root")
            else None
        )
        with patch("app.modules.vault.sealing.seal_item", side_effect=RuntimeError("boom")):
            from app.modules.vault.sealing import VaultMoveError

            with self.assertRaises(VaultMoveError):
                asyncio.run(
                    move_sealed_item(
                        _Session(self.db), row, b, a_private, target_file_key=derive_file_key(b_private, b.id)
                    )
                )
        self.db.expire_all()
        again = self.db.get(VaultItem, row.id)
        self.assertEqual(a.id, again.collection_id)
        self.assertEqual(old_path, again.media_path)
        self.assertTrue(self.storage.file_exists(old_path))
        if before is not None:
            self.assertEqual(before, {p for p in Path(self.storage.root).rglob("*") if p.is_file()})


if __name__ == "__main__":
    unittest.main()


class ChunkedUploadTests(_UploadCase):
    """A file sent in pieces ends up exactly where a single upload would put it."""

    def setUp(self):
        super().setUp()
        import secrets

        self.upload_id = secrets.token_hex(16)
        self.addCleanup(self._discard)

    def _discard(self):
        from app.modules.vault.uploads import discard_staged

        discard_staged(self.upload_id)

    def piece(self, offset, data):
        from app.modules.vault.router import upload_piece

        class _Request:
            def __init__(self):
                self.headers = {"content-length": str(len(data))}

            async def body(self):
                return data

        return asyncio.run(upload_piece(self.upload_id, _Request(), offset=offset, user=None))

    def finish(self, **form):
        from app.modules.vault.router import finish_upload

        defaults = {
            "filename": "clip.mp4",
            "content_type": "video/mp4",
            "collection_id": None,
            "title": None,
            "content": None,
            "public_title": None,
            "duration": None,
            "width": None,
            "height": None,
            "poster": None,
            "parent_id": None,
        }
        defaults.update(form)
        return asyncio.run(
            finish_upload(self.upload_id, db=_Session(self.db), user=None, unlock_token="", **defaults)
        )

    def test_pieces_become_the_same_card_as_one_request(self):
        data = ftyp(b"isom") + bytes(range(256)) * 900
        cut = (70_000, 150_000)
        offset = 0
        for end in (*cut, len(data)):
            reply = self.piece(offset, data[offset:end])
            offset = end
            self.assertEqual(offset, reply["received"])
        payload = self.finish(duration=9.0)
        row = self.db.get(VaultItem, payload["id"])
        self.assertEqual(NodeType.VIDEO, row.node_type)
        self.assertEqual("clip", row.title)
        self.assertEqual(len(data), row.media_size)
        self.assertEqual(data, self.read_media(row))

    def test_the_staging_file_is_gone_afterwards(self):
        from app.modules.vault.uploads import staging_path

        self.piece(0, ftyp(b"isom") + b"\x01" * 3000)
        self.assertTrue(staging_path(self.upload_id).exists())
        self.finish()
        self.assertFalse(staging_path(self.upload_id).exists())

    def test_a_piece_out_of_order_is_answered_with_what_is_staged(self):
        self.piece(0, b"a" * 100)
        reply = self.piece(500, b"b" * 10)
        self.assertEqual(409, reply.status_code)
        self.assertIn(b'"received":100', reply.body.replace(b" ", b""))

    def test_a_repeated_piece_is_not_written_twice(self):
        self.piece(0, b"a" * 100)
        self.assertEqual(409, self.piece(0, b"a" * 100).status_code)
        from app.modules.vault.uploads import staging_path

        self.assertEqual(100, staging_path(self.upload_id).stat().st_size)

    def test_an_id_that_is_not_ours_is_refused(self):
        from app.modules.vault.uploads import UploadRejectedError, staging_path

        for bad in ("../../etc/passwd", "short", "g" * 32, ""):
            with self.assertRaises(UploadRejectedError):
                staging_path(bad)

    def test_finishing_without_pieces_is_a_404(self):
        with self.assertRaises(HTTPException) as raised:
            self.finish()
        self.assertEqual(404, raised.exception.status_code)

    def test_a_staged_file_that_is_not_media_is_refused_and_cleaned(self):
        from app.modules.vault.uploads import staging_path

        self.piece(0, b"%PDF-1.7" + b"\x00" * 100)
        with self.assertRaises(HTTPException) as raised:
            self.finish(filename="doc.pdf", content_type="application/pdf")
        self.assertEqual(422, raised.exception.status_code)
        self.assertFalse(staging_path(self.upload_id).exists())
        self.assertEqual(0, self.db.query(VaultItem).count())

    def test_the_total_is_capped(self):
        from app.modules.vault.uploads import UploadRejectedError, append_chunk

        append_chunk(self.upload_id, 0, b"x" * 60, limit=100)
        with self.assertRaises(UploadRejectedError):
            append_chunk(self.upload_id, 60, b"x" * 60, limit=100)
