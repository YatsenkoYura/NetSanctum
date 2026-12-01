"""The sealed offline package: ciphertext out, plaintext never at rest.

Covers the vault side of `docs/sealed-offline-packages.md`: the package wrapper
lifecycle (create/unlock/rekey), the sealed resource builders, and the exact
manifest URL contract the desktop client derives its keys from. The transfer
envelopes themselves are pinned in `tests/test_sealed_transfer.py`.
"""

import asyncio
import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.core.crypto.transfer import (
    open_chunked_range,
    open_small_resource,
    transfer_resource_key,
    unwrap_package_dek,
)
from app.core.database import Base
from app.modules.vault.models import VaultCollection, VaultItem


def _page(collections, stats):
    """A stand-in dashboard: the real render is covered by its own test."""
    return b"<!doctype html><title>dashboard</title>"


class SealedPackageTestCase(unittest.TestCase):
    def setUp(self):
        self.engine = sa.create_engine("sqlite://")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.addCleanup(self.engine.dispose)

    def sealed_collection(self, collection_id=5):
        """A sealed collection with a matching inbox keypair and wrapper."""
        from app.modules.vault.crypto import context_for, generate_inbox_keypair, wrap_data_key
        from app.modules.vault.sealing import refresh_package_wrap, store_wrapper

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
        store_wrapper(
            row,
            wrap_data_key(
                private,
                "test passphrase long enough",
                context=context_for("collection", collection_id),
                t_cost=1,
                m_cost=8,
                parallelism=1,
            ),
        )
        refresh_package_wrap(row, private, "test passphrase long enough")
        self.db.commit()
        return row, private


class PackageWrapTests(SealedPackageTestCase):
    def test_the_stored_wrap_opens_with_the_collection_passphrase(self):
        from app.modules.vault.sealing import package_dek_for, sealed_package_id, sealed_package_sealing

        row, private = self.sealed_collection()
        sealing = sealed_package_sealing(row)
        self.assertIsNotNone(sealing)
        assert sealing is not None
        self.assertEqual(1, sealing["version"])
        self.assertEqual("argon2id", sealing["kdf"]["algorithm"])
        recovered = unwrap_package_dek(sealing, "test passphrase long enough", sealed_package_id(row.id))
        self.assertEqual(package_dek_for(private, row.id), recovered)
        # The cost travels with the bytes: a future cost raise must describe
        # stored wraps with their own parameters, not current ones.
        self.assertEqual(
            {"algorithm": "argon2id", "m_cost": 65536, "t_cost": 3, "parallelism": 1},
            sealing["kdf"],
        )
        self.assertEqual(sealing["kdf"], row.sealed_pkg_kdf)

    def test_a_missing_wrap_reads_as_absent_never_guessed(self):
        from app.modules.vault.sealing import sealed_package_sealing

        row, _private = self.sealed_collection()
        row.sealed_pkg_salt = None
        row.sealed_pkg_wrapped = None
        self.assertIsNone(sealed_package_sealing(row))

    def test_unlock_fills_a_missing_wrap(self):
        from app.modules.vault import sealing
        from app.modules.vault.crypto import context_for, generate_inbox_keypair, wrap_data_key
        from app.modules.vault.sealing import sealed_package_sealing, store_wrapper

        private, public = generate_inbox_keypair()
        row = VaultCollection(id=11, name="Приватное", is_encrypted=True)
        row.inbox_public_key = base64.b64encode(public).decode()
        store_wrapper(
            row,
            wrap_data_key(
                private,
                "test passphrase long enough",
                context=context_for("collection", 11),
                t_cost=1,
                m_cost=8,
                parallelism=1,
            ),
        )
        self.assertIsNone(sealed_package_sealing(row))
        with patch.object(sealing, "redis_client", AsyncMock()):
            asyncio.run(
                sealing.unlock_collection(row, "test passphrase long enough", "tok", session=AsyncMock())
            )
        self.assertIsNotNone(sealed_package_sealing(row))

    def test_package_id_names_its_collection(self):
        from app.modules.vault.sealed_package import collection_id_for_package, is_sealed_package_id
        from app.modules.vault.sealing import sealed_package_id

        self.assertEqual("vault_sealed_5", sealed_package_id(5))
        self.assertTrue(is_sealed_package_id("vault_sealed_5"))
        self.assertFalse(is_sealed_package_id("vault_all"))
        self.assertEqual(5, collection_id_for_package("vault_sealed_5"))
        with self.assertRaises(ValueError):
            collection_id_for_package("vault_all")
        with self.assertRaises(ValueError):
            collection_id_for_package("vault_sealed_x")


class SealedResourcesTests(SealedPackageTestCase):
    def sealed_item(self, item_id=10, collection_id=5):
        from app.modules.vault.sealing import inbox_public_key, seal_item

        if self.db.get(VaultCollection, collection_id) is None:
            self.sealed_collection(collection_id)
        row = VaultItem(
            id=item_id,
            entry_type="bookmark",
            title="",
            content=None,
            url="https://example.com/sealed",
            tags=[],
            collection_id=collection_id,
        )
        self.db.add(row)
        self.db.commit()
        collection = self.db.get(VaultCollection, collection_id)
        public = inbox_public_key(collection)
        assert public is not None
        row.title = "Секретная заметка"
        row.content = "содержимое, которое не должно утекать"
        seal_item(row, public)
        self.db.commit()
        return row

    def test_items_snapshot_seals_every_card_and_nothing_else(self):
        from app.modules.vault.sealed_package import (
            build_sealed_items_plaintext,
            seal_items_snapshot,
            sealed_items_url,
        )
        from app.modules.vault.sealing import package_dek_for, sealed_package_id

        row, private = self.sealed_collection()
        self.sealed_item()
        plaintext = asyncio.run(build_sealed_items_plaintext(_Async(self.db), row, private))
        self.assertIn("Секретная заметка".encode(), plaintext)
        self.assertIn("не должно утекать".encode(), plaintext)

        package_id = sealed_package_id(row.id)
        dek = package_dek_for(private, row.id)
        blob = seal_items_snapshot(dek, package_id, row.id, plaintext)
        url = sealed_items_url(row.id, package_id)
        key = transfer_resource_key(dek, package_id, url)
        self.assertEqual(plaintext, open_small_resource(key, url, blob))

    def test_snapshot_building_never_persists_opened_columns(self):
        from app.modules.vault.sealed_package import build_sealed_items_plaintext

        row, private = self.sealed_collection()
        item = self.sealed_item()
        asyncio.run(build_sealed_items_plaintext(_Async(self.db), row, private))
        self.db.expire_all()
        reread = self.db.get(VaultItem, item.id)
        self.assertEqual("", reread.title)
        self.assertIsNotNone(reread.sealed_payload)

    def test_manifest_resources_name_exact_key_urls(self):
        from app.modules.vault.sealed_package import sealed_media_url, sealed_package_resources

        row, _private = self.sealed_collection()
        resources = asyncio.run(sealed_package_resources(_Async(self.db), row))
        package_id = f"vault_sealed_{row.id}"
        self.assertEqual(f"/api/vault/sealed/{row.id}/items?package_id={package_id}", resources[0]["url"])
        self.assertEqual("sealed", resources[0]["type"])
        self.assertNotIn("size", resources[0])
        self.assertNotIn("sha256", resources[0])
        media = self.sealed_item(item_id=21)
        media.image_path = "vault/images/21-abcdef0123456789.png.enc"
        self.db.commit()
        resources = asyncio.run(sealed_package_resources(_Async(self.db), row))
        self.assertIn(sealed_media_url(21, package_id), [r["url"] for r in resources])

    def test_manifest_nsp_entry_names_the_sealed_container(self):
        from app.modules.vault.sealed_package import sealed_nsp_manifest_entry
        from app.modules.vault.sealing import sealed_package_id

        row, _private = self.sealed_collection()
        package_id = sealed_package_id(row.id)
        self.assertEqual(
            {
                "url": f"/api/vault/sealed/{row.id}/nsp?package_id={package_id}",
                "size": None,
                "sha256": None,
                "sealed": True,
            },
            sealed_nsp_manifest_entry(row.id, package_id),
        )

    def test_cached_sealed_container_is_one_stable_build(self):
        from app.core.nsp2_reader import open_nsp2
        from app.modules.vault.sealed_package import (
            build_sealed_nsp_cached,
            sealed_nsp_cache_key,
            sealed_nsp_package_info,
        )

        row, private = self.sealed_collection()
        passphrase = "sealed-collection-passphrase"
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
        ):
            first = asyncio.run(
                build_sealed_nsp_cached(
                    _Async(self.db), row, private, passphrase, sealed_nsp_package_info(row), _page
                )
            )
            second = asyncio.run(
                build_sealed_nsp_cached(
                    _Async(self.db), row, private, passphrase, sealed_nsp_package_info(row), _page
                )
            )
            key = sealed_nsp_cache_key(row.id, passphrase)
            self.assertTrue(key.startswith(f"sealed-{row.id}-"))
            self.assertNotIn(passphrase, key)
            self.assertEqual(first["sha256"], second["sha256"])
            self.assertEqual(first["path"], second["path"])
            payload = first["path"].read_bytes()
            self.assertEqual(first["size"], len(payload))
            container = open_nsp2(io.BytesIO(payload), passphrase=passphrase)
            self.assertTrue(container.is_sealed)

    def test_sealed_media_round_trips_through_both_envelopes(self):
        import tempfile
        from pathlib import Path

        from app.core.storage import LocalStorage
        from app.modules.vault.sealed_package import iter_sealed_media, sealed_media_url
        from app.modules.vault.sealing import derive_file_key, package_dek_for, sealed_package_id

        row, private = self.sealed_collection()
        package_id = sealed_package_id(row.id)
        dek = package_dek_for(private, row.id)
        file_key = derive_file_key(private, row.id)
        plaintext = bytes((i * 5) % 256 for i in range(2 * 1024 * 1024 + 777))

        with tempfile.TemporaryDirectory() as directory:
            from unittest.mock import patch

            storage = LocalStorage(str(Path(directory) / "storage"))
            storage.save_file_encrypted_seekable(
                io.BytesIO(plaintext), "vault/images/30-x.png.enc", key=file_key, length=len(plaintext)
            )
            item = VaultItem(
                id=30,
                entry_type="bookmark",
                title="",
                tags=[],
                collection_id=row.id,
                image_path="vault/images/30-x.png.enc",
            )
            url = sealed_media_url(30, package_id)
            key = transfer_resource_key(dek, package_id, url)
            with patch("app.modules.vault.sealed_package.get_storage", return_value=storage):
                sealed = b"".join(iter_sealed_media(dek, package_id, item, file_key))
        self.assertEqual(plaintext, b"".join(open_chunked_range(key, url, sealed, 0, len(plaintext))))
        self.assertEqual(
            plaintext[12345 : 12345 + 999],
            b"".join(open_chunked_range(key, url, sealed, 12345, 999)),
        )

    def test_sealed_nsp2_container_round_trips_items_and_media(self):
        import tempfile
        from pathlib import Path

        from app.core.nsp2 import FLAG_PADDED, FLAG_SEALED
        from app.core.nsp2_reader import open_nsp2, read_blob, resolve_url
        from app.core.storage import LocalStorage
        from app.modules.vault.package_snapshot import package_file_url
        from app.modules.vault.sealed_package import (
            build_sealed_nsp_file,
            sealed_nsp_package_info,
            sealed_package_json_urls,
        )
        from app.modules.vault.sealing import derive_file_key, sealed_package_id

        row, private = self.sealed_collection()
        card = self.sealed_item(item_id=40)
        plaintext = bytes((i * 7 + 3) % 256 for i in range(96 * 1024 + 123))
        package_id = sealed_package_id(row.id)
        passphrase = "sealed-collection-passphrase"

        with tempfile.TemporaryDirectory() as directory:
            storage = LocalStorage(str(Path(directory) / "storage"))
            path = "vault/images/40-sealed.png.enc"
            storage.save_file_encrypted_seekable(
                io.BytesIO(plaintext),
                path,
                key=derive_file_key(private, row.id),
                length=len(plaintext),
            )
            card.image_path = path
            self.db.commit()
            with (
                patch("app.modules.vault.sealed_package.get_storage", return_value=storage),
                patch("app.modules.vault.package_snapshot.get_storage", return_value=storage),
            ):
                package = asyncio.run(
                    build_sealed_nsp_file(
                        _Async(self.db), row, private, passphrase, sealed_nsp_package_info(row), _page
                    )
                )
            try:
                container = open_nsp2(package, passphrase=passphrase)
                self.assertEqual(FLAG_SEALED | FLAG_PADDED, container.flags)
                self.assertEqual(package_id, container.index["package"]["id"])
                self.assertEqual(
                    sealed_nsp_package_info(row)["package"]["title"], container.index["package"]["title"]
                )

                items_url = sealed_package_json_urls(package_id)["items"]
                items_meta, dek = resolve_url(container, items_url)
                self.assertEqual(container.dek, dek)
                cards = json.loads(read_blob(package, items_meta, container.container_id, dek))
                self.assertEqual([40], [entry["id"] for entry in cards])
                self.assertEqual("Секретная заметка", cards[0]["title"])

                media_meta, dek = resolve_url(container, package_file_url(40, "image", package_id))
                self.assertEqual(plaintext, read_blob(package, media_meta, container.container_id, dek))
                self.assertEqual(
                    plaintext[7000:7500],
                    read_blob(package, media_meta, container.container_id, dek, start=7000, length=500),
                )
            finally:
                package.close()

    def test_sealed_nsp2_opens_on_the_ordinary_dashboard_with_its_data(self):
        import tempfile
        from pathlib import Path

        from app.core.nsp2_reader import open_nsp2, read_blob, resolve_url
        from app.core.storage import LocalStorage
        from app.modules.vault.package_snapshot import package_file_url
        from app.modules.vault.sealed_package import (
            build_sealed_nsp_file,
            sealed_nsp_package_info,
            sealed_package_json_urls,
        )
        from app.modules.vault.sealing import derive_file_key, sealed_package_id

        row, private = self.sealed_collection()
        card = self.sealed_item(item_id=40)
        blind = self.sealed_item(item_id=41)
        blind.media_path = "vault/5/41/abc.mp4.enc"
        blind.media_key_wrap = "nsi:v2:blind"
        package_id = sealed_package_id(row.id)
        passphrase = "sealed-collection-passphrase"
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalStorage(str(Path(directory) / "storage"))
            path = "vault/images/40-sealed.png.enc"
            data = bytes(range(256)) * 300
            storage.save_file_encrypted_seekable(
                io.BytesIO(data), path, key=derive_file_key(private, row.id), length=len(data)
            )
            card.image_path = path
            self.db.commit()
            with (
                patch("app.modules.vault.sealed_package.get_storage", return_value=storage),
                patch("app.modules.vault.package_snapshot.get_storage", return_value=storage),
            ):
                package = asyncio.run(
                    build_sealed_nsp_file(
                        _Async(self.db), row, private, passphrase, sealed_nsp_package_info(row), _page
                    )
                )
            try:
                container = open_nsp2(package, passphrase=passphrase)
                root = container.index["package"]["root_url"]
                # The same page an unsealed package opens on, in package mode.
                self.assertEqual(f"/vault/dashboard?package_id={package_id}", root)
                entries = {e["url"]: e for e in container.index["entries"]}
                self.assertEqual("text/html", entries[root]["mime"])
                for asset in (
                    "/static/tailwind.css",
                    "/static/htmx.min.js",
                    "/static/netsanctum-calendar.js",
                ):
                    self.assertIn(asset, entries)

                def read(url):
                    meta, dek = resolve_url(container, url)
                    return read_blob(package, meta, container.container_id, dek)

                urls = sealed_package_json_urls(package_id)
                cards = {c["id"]: c for c in json.loads(read(urls["items"]))}
                self.assertTrue(cards[40]["has_image"])
                self.assertFalse(cards[40]["is_locked"])
                self.assertEqual("Секретная заметка", cards[40]["title"])
                self.assertIn(package_file_url(40, "image", package_id), entries)
                self.assertEqual(data, read(package_file_url(40, "image", package_id)))
                # A blind card's file is not packed, so it must not claim one.
                self.assertFalse(cards[41]["has_media"])
                self.assertFalse([u for u in entries if "/items/41/" in u])

                collections = json.loads(read(urls["collections"]))
                self.assertEqual(["Приватное"], [c["name"] for c in collections])
                self.assertFalse(collections[0]["is_encrypted"])
                self.assertFalse(collections[0]["is_locked"])
                self.assertIsNone(collections[0]["parent_id"])
                stats = json.loads(read(urls["stats"]))
                self.assertEqual(len(cards), stats["total_items"])
            finally:
                package.close()

    def test_sealed_dashboard_page_renders_from_the_real_template(self):
        from starlette.requests import Request

        from app.modules.vault.router import _sealed_dashboard_renderer

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/vault/sealed/5/nsp",
            "raw_path": b"/api/vault/sealed/5/nsp",
            "query_string": b"package_id=vault_sealed_5",
            "headers": [],
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("127.0.0.1", 1),
            "app": None,
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        render = _sealed_dashboard_renderer(Request(scope, receive), object(), "vault_sealed_5")
        # What modules publish at startup; the page extends the shared base.
        with patch("app.core.templates.DEFERRED_GLOBALS", {"active_modules": lambda: [], "vault_views": []}):
            html = self._render_page(render)
        self.assertIn("Приватное", html)
        self.assertIn("<html", html.lower())

    def _render_page(self, render):
        collection = {
            "id": 5,
            "name": "Приватное",
            "is_locked": False,
            "is_encrypted": False,
            "items_count": 1,
        }
        return render([collection], {"total_items": 1}).decode("utf-8")

    def test_snapshot_ceiling_is_exact_readable_and_leaves_no_build(self):
        from app.modules.vault import sealed_package
        from app.modules.vault.sealed_package import (
            SealedLimitError,
            build_sealed_items_plaintext,
            build_sealed_nsp_cached,
            sealed_nsp_package_info,
        )

        row, private = self.sealed_collection()
        self.sealed_item(item_id=40)
        size = len(asyncio.run(build_sealed_items_plaintext(_Async(self.db), row, private)))

        # Exactly at the ceiling is fine; one byte over is refused.
        with patch.object(sealed_package, "SEALED_SNAPSHOT_MAX_BYTES", size):
            asyncio.run(build_sealed_items_plaintext(_Async(self.db), row, private))
        with patch.object(sealed_package, "SEALED_SNAPSHOT_MAX_BYTES", size - 1):
            with self.assertRaises(SealedLimitError) as raised:
                asyncio.run(build_sealed_items_plaintext(_Async(self.db), row, private))
        self.assertIsInstance(raised.exception, ValueError)  # the endpoint's 422 path
        message = str(raised.exception)
        self.assertIn("МиБ", message)
        self.assertNotIn("ceiling", message)

        # The container's own data blobs share the same ceiling, and a refusal
        # must not leave a half-written build in the spool.
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
            patch.object(sealed_package, "SEALED_SNAPSHOT_MAX_BYTES", 10),
        ):
            with self.assertRaises(SealedLimitError):
                asyncio.run(
                    build_sealed_nsp_cached(
                        _Async(self.db),
                        row,
                        private,
                        "sealed-collection-passphrase",
                        sealed_nsp_package_info(row),
                        _page,
                    )
                )
            leftovers = [p for p in Path(directory).rglob("*") if p.is_file()]
            self.assertEqual([], leftovers)

    def test_legacy_media_ceiling_is_exact_and_checked_before_reading(self):
        from app.core.storage import LocalStorage
        from app.modules.vault import sealed_package
        from app.modules.vault.sealed_package import SealedLimitError, _plaintext_media_chunks
        from app.modules.vault.sealing import derive_file_key

        row, private = self.sealed_collection()
        key = derive_file_key(private, row.id)
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalStorage(str(Path(directory) / "storage"))
            storage.save_file_encrypted(b"x" * 1000, "vault/legacy-ok.mp4.enc", key=key)
            storage.save_file_encrypted(b"x" * 1001, "vault/legacy-over.mp4.enc", key=key)
            storage.save_file_encrypted(b"x" * 5000, "vault/legacy-huge.mp4.enc", key=key)
            self.assertFalse(storage.is_seekable_encrypted("vault/legacy-ok.mp4.enc"))
            with (
                patch.object(sealed_package, "get_storage", return_value=storage),
                patch.object(sealed_package, "SEALED_LEGACY_MEDIA_MAX_BYTES", 1000),
            ):
                ok = b"".join(_plaintext_media_chunks("vault/legacy-ok.mp4.enc", key))
                self.assertEqual(1000, len(ok))
                with self.assertRaises(SealedLimitError) as raised:
                    b"".join(_plaintext_media_chunks("vault/legacy-over.mp4.enc", key))
                self.assertIn("МиБ", str(raised.exception))

                # Far over: refused from the size on disk, without decrypting.
                with patch.object(storage, "get_file_decrypted", side_effect=AssertionError("read it")):
                    with self.assertRaises(SealedLimitError):
                        b"".join(_plaintext_media_chunks("vault/legacy-huge.mp4.enc", key))

    def test_chunked_media_is_not_limited_by_the_legacy_ceiling(self):
        from app.core.storage import LocalStorage
        from app.modules.vault import sealed_package
        from app.modules.vault.sealed_package import _plaintext_media_chunks
        from app.modules.vault.sealing import derive_file_key

        row, private = self.sealed_collection()
        key = derive_file_key(private, row.id)
        data = bytes(range(256)) * 600
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalStorage(str(Path(directory) / "storage"))
            storage.save_file_encrypted_seekable(
                io.BytesIO(data), "vault/new.mp4.enc", key=key, length=len(data)
            )
            with (
                patch.object(sealed_package, "get_storage", return_value=storage),
                patch.object(sealed_package, "SEALED_LEGACY_MEDIA_MAX_BYTES", 10),
            ):
                self.assertEqual(data, b"".join(_plaintext_media_chunks("vault/new.mp4.enc", key)))

    def test_a_file_under_the_wrong_key_does_not_fail_the_whole_package(self):
        """A card moved before files followed it still has its media under the old key."""
        import tempfile
        from pathlib import Path

        from app.core.nsp2_reader import open_nsp2
        from app.core.storage import LocalStorage
        from app.modules.vault.crypto import generate_inbox_keypair
        from app.modules.vault.sealed_package import build_sealed_nsp_file, sealed_nsp_package_info
        from app.modules.vault.sealing import derive_file_key

        row, private = self.sealed_collection()
        good = self.sealed_item(item_id=40)
        bad = self.sealed_item(item_id=41)
        other_private, _ = generate_inbox_keypair()
        passphrase = "sealed-collection-passphrase"
        data = bytes(range(256)) * 300
        with tempfile.TemporaryDirectory() as directory:
            storage = LocalStorage(str(Path(directory) / "storage"))
            storage.save_file_encrypted_seekable(
                io.BytesIO(data),
                "vault/5/40/good.mp4.enc",
                key=derive_file_key(private, row.id),
                length=len(data),
            )
            storage.save_file_encrypted_seekable(
                io.BytesIO(data),
                "vault/5/41/bad.mp4.enc",
                key=derive_file_key(other_private, 99),
                length=len(data),
            )
            good.media_path, bad.media_path = "vault/5/40/good.mp4.enc", "vault/5/41/bad.mp4.enc"
            self.db.commit()
            with (
                patch("app.modules.vault.sealed_package.get_storage", return_value=storage),
                patch("app.modules.vault.package_snapshot.get_storage", return_value=storage),
            ):
                package = asyncio.run(
                    build_sealed_nsp_file(
                        _Async(self.db), row, private, passphrase, sealed_nsp_package_info(row), _page
                    )
                )
            try:
                container = open_nsp2(package, passphrase=passphrase)
                urls = {e["url"] for e in container.index["entries"]}
                self.assertIn("/api/vault/items/40/media?package_id=vault_sealed_5", urls)
                self.assertNotIn("/api/vault/items/41/media?package_id=vault_sealed_5", urls)
            finally:
                package.close()

    def test_package_info_carries_root_url_at_both_levels(self):
        from app.modules.vault.sealed_package import sealed_nsp_package_info, sealed_viewer_url
        from app.modules.vault.sealing import sealed_package_id

        row, _private = self.sealed_collection()
        info = sealed_nsp_package_info(row)
        expected = sealed_viewer_url(row.id, sealed_package_id(row.id))
        self.assertEqual(expected, info["package"]["root_url"])
        self.assertEqual(expected, info["root_url"])

    def test_sealed_nsp2_needs_the_download_passphrase(self):
        from app.core.nsp2_reader import NSP2SealedError, open_nsp2
        from app.modules.vault.sealed_package import build_sealed_nsp_file, sealed_nsp_package_info

        row, private = self.sealed_collection()
        package = asyncio.run(
            build_sealed_nsp_file(
                _Async(self.db),
                row,
                private,
                "sealed-collection-passphrase",
                sealed_nsp_package_info(row),
                _page,
            )
        )
        try:
            with self.assertRaises(NSP2SealedError):
                open_nsp2(package, passphrase="not the download passphrase")
        finally:
            package.close()

    def test_resolver_refuses_anything_but_a_sealed_collection(self):
        from app.modules.vault.capabilities import resolve_package_resources

        async def run():
            # The plaintext package still resolves; only sealed ids are new.
            existing = await resolve_package_resources("vault_all", _Async(self.db))
            self.assertIsInstance(existing, list)
            with self.assertRaises(ValueError):
                await resolve_package_resources("vault_sealed_x", _Async(self.db))
            with self.assertRaises(ValueError):
                await resolve_package_resources("vault_sealed_999", _Async(self.db))
            resources = await resolve_package_resources("vault_sealed_5", _Async(self.db))
            self.assertTrue(resources)
            self.assertTrue(all(r["type"] == "sealed" for r in resources))

        self.sealed_collection()
        asyncio.run(run())


class _Async:
    """The slice of AsyncSession the sealed producer touches, over sqlite."""

    def __init__(self, session):
        self.session = session

    async def execute(self, statement, parameters=None):
        return self.session.execute(statement, parameters or {})

    async def get(self, model, ident):
        return self.session.get(model, ident)

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()


if __name__ == "__main__":
    unittest.main()
