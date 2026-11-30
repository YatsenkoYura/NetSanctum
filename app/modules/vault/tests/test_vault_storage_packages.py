import asyncio
import datetime
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from jinja2 import Environment, FileSystemLoader
from starlette.requests import Request

from app.core.templates import register_globals
from app.modules.system.storage.capabilities import resolve_package_resources as resolve_storage_resources
from app.modules.system.storage.module import MODULE as STORAGE_MODULE
from app.modules.system.storage.router import get_storage_sync_manifest, storage_dashboard
from app.modules.vault.capabilities import resolve_package_resources as resolve_vault_resources
from app.modules.vault.module import MODULE as VAULT_MODULE
from app.modules.vault.router import get_package_items, get_vault_sync_manifest
from app.modules.vault.services import list_vault_package_items

ROOT = Path(__file__).resolve().parents[4]


def run(coro):
    return asyncio.run(coro)


def scope_patches(items, collections=()):
    """Stand in for the two reads `load_scope` makes, so no database is needed."""
    return (
        patch("app.modules.vault.services.list_vault_package_items", AsyncMock(return_value=items)),
        patch("app.modules.vault.services.list_collections", AsyncMock(return_value=list(collections))),
    )


def vault_item(item_id: int, og_image: str | None):
    now = datetime.datetime(2026, 1, 1)
    return SimpleNamespace(
        id=item_id,
        entry_type="bookmark",
        title=f"Item {item_id}",
        content=None,
        url=None,
        og_title=None,
        og_description=None,
        og_image=og_image,
        score=None,
        status=None,
        progress_current=0,
        progress_total=None,
        rewatch_count=0,
        category=None,
        tags=[],
        is_pinned=False,
        is_archived=False,
        collection_id=None,
        collection_name=None,
        related_entity_type=None,
        related_entity_id=None,
        parent_id=None,
        is_folder=False,
        node_type="note",
        canvas_data={},
        created_at=now,
        updated_at=now,
    )


class VaultPackageTests(unittest.TestCase):
    def test_vault_provider_accepts_only_the_complete_vault_id(self):
        self.assertEqual(("vault_all", "vault_space", "vault_sealed"), VAULT_MODULE.package_prefixes)
        with self.assertRaises(ValueError):
            run(resolve_vault_resources("vault_all_backup", object()))
        with self.assertRaises(ValueError):
            run(resolve_vault_resources("vault_", object()))
        # A sealed prefix without a collection is not a package either.
        with self.assertRaises(ValueError):
            run(resolve_vault_resources("vault_sealed", object()))
        with self.assertRaises(ValueError):
            run(resolve_vault_resources("vault_sealed_x", object()))

    def test_vault_manifest_and_resolver_share_one_complete_snapshot_resource_set(self):
        manifest = run(get_vault_sync_manifest(db=object(), user=None, hybrid=False))
        patch_items, patch_collections = scope_patches([])
        with patch_items, patch_collections:
            resolved = run(resolve_vault_resources("vault_all", object()))
        urls = [resource["url"] for resource in manifest["resources"]]

        # With no card files to add, the resolver is exactly the manifest.
        self.assertEqual(manifest["resources"], resolved)
        self.assertEqual(1, urls.count("/api/vault/package-items?package_id=vault_all"))
        self.assertFalse(any("offset=" in url or "limit=" in url for url in urls))
        self.assertFalse(any("/preview" in url for url in urls))

    def test_vault_snapshot_nulls_remote_images_and_keeps_embedded_images(self):
        items = [
            vault_item(2, "https://example.com/live.jpg"),
            vault_item(1, "data:image/png;base64,AAAA"),
        ]
        db = object()
        patch_items, patch_collections = scope_patches(items)
        with patch_items as list_items, patch_collections:
            payload = run(get_package_items("vault_all", db=db, user=None))

        list_items.assert_awaited_once_with(db)
        self.assertIsNone(payload[0]["og_image"])
        self.assertEqual("data:image/png;base64,AAAA", payload[1]["og_image"])

    def test_package_carries_card_files_and_flags_only_what_it_packs(self):
        """A card's picture, poster and video are packed, and the page is told so.

        The page asks for a file only when `has_image` / `has_media` is set, so a
        flag without its resource is a broken tile and a resource without its
        flag is dead weight in the container.
        """
        photo = vault_item(1, None)
        photo.image_path = "vault/1.png.enc"
        video = vault_item(2, None)
        video.media_path = "vault/2.mp4.enc"
        video.media_thumbnail_path = "vault/2.jpg.enc"
        video.media_status = "completed"
        video.media_duration = 61
        gone = vault_item(3, None)
        gone.media_path = "vault/missing.mp4.enc"
        blind = vault_item(4, None)
        blind.media_path = "vault/4.mp4.enc"
        blind.media_key_wrap = "wrapped"
        plain = vault_item(5, None)
        items = [photo, video, gone, blind, plain]
        storage = SimpleNamespace(
            file_exists=lambda path: (
                path
                in {
                    "vault/1.png.enc",
                    "vault/2.mp4.enc",
                    "vault/2.jpg.enc",
                    "vault/4.mp4.enc",
                }
            )
        )
        patch_items, patch_collections = scope_patches(items)
        with (
            patch("app.modules.vault.package_snapshot.get_storage", return_value=storage),
            patch_items,
            patch_collections,
        ):
            resources = run(resolve_vault_resources("vault_all", object()))
            payload = {row["id"]: row for row in run(get_package_items("vault_all", db=object(), user=None))}

        by_url = {resource["url"]: resource["type"] for resource in resources}
        self.assertEqual("image", by_url["/api/vault/items/1/image?package_id=vault_all"])
        self.assertEqual("binary", by_url["/api/vault/items/2/media?package_id=vault_all"])
        self.assertEqual("image", by_url["/api/vault/items/2/thumbnail?package_id=vault_all"])
        # Nothing for a missing file, a blind (not yet re-sealed) file or a bare note.
        for item_id in (3, 4, 5):
            self.assertFalse([url for url in by_url if f"/items/{item_id}/" in url])

        self.assertTrue(payload[1]["has_image"])
        self.assertFalse(payload[1]["has_media"])
        self.assertTrue(payload[2]["has_media"])
        self.assertEqual("completed", payload[2]["media_status"])
        self.assertEqual(61, payload[2]["media_duration"])
        self.assertEqual("/api/vault/items/2/thumbnail?package_id=vault_all", payload[2]["og_image"])
        for item_id in (3, 4, 5):
            self.assertFalse(payload[item_id]["has_media"])
            self.assertFalse(payload[item_id]["has_image"])

    def test_space_package_covers_that_space_and_its_plain_descendants_only(self):
        from app.modules.vault.package_snapshot import (
            load_scope,
            parse_package_scope,
            stats_from_items,
        )

        def collection(cid, parent, encrypted=False):
            return SimpleNamespace(id=cid, parent_id=parent, is_encrypted=encrypted, name=f"c{cid}")

        def card(item_id, collection_id, **extra):
            item = vault_item(item_id, None)
            item.collection_id = collection_id
            for key, value in extra.items():
                setattr(item, key, value)
            return item

        collections = [
            collection(1, None),
            collection(2, 1),
            collection(3, 2, encrypted=True),
            collection(4, 3),
            collection(5, None),
        ]
        items = [card(10, 1), card(11, 2), card(12, 4), card(13, 5), card(14, None)]
        patch_items, patch_collections = scope_patches(items, collections)
        with patch_items, patch_collections:
            kept_items, kept = run(load_scope(object(), parse_package_scope("vault_space_1")))
            _, whole = run(load_scope(object(), parse_package_scope("vault_all")))
            with self.assertRaises(ValueError):
                run(load_scope(object(), parse_package_scope("vault_space_3")))  # sealed
            with self.assertRaises(ValueError):
                run(load_scope(object(), parse_package_scope("vault_space_99")))  # missing

        self.assertEqual({(1, None), (2, 1)}, {(c.id, parent) for c, parent in kept})
        self.assertEqual([10, 11], [item.id for item in kept_items])
        # The whole vault keeps every plain collection; the sealed branch is cut.
        self.assertEqual({1, 2, 4, 5}, {c.id for c, _ in whole})
        for bad in (
            "vault_space_",
            "vault_space_01",
            "vault_space_-1",
            "vault_space_1x",
            "vault_sealed_1",
            "x",
        ):
            with self.assertRaises(ValueError):
                parse_package_scope(bad)
        stats = stats_from_items([card(1, 1, score=4.0, tags=["a", "b"]), card(2, 1, score=5.0, tags=["a"])])
        self.assertEqual(2, stats["total_items"])
        self.assertEqual(4.5, stats["avg_score"])
        self.assertEqual({"tag": "a", "count": 2}, stats["top_tags"][0])

    def test_package_assets_cover_what_the_page_links(self):
        """Every same-origin file the rendered dashboard loads is in the package.

        The offline page can only get what the container holds, and a script or
        stylesheet that is missing 404s without any visible error. Add a
        `<script src>` to the page and forget to package it, and this fails.
        """
        from html.parser import HTMLParser
        from urllib.parse import urlsplit

        from starlette.requests import Request

        from app.modules.vault import node_types
        from app.modules.vault.package_snapshot import PACKAGE_STATIC_ASSETS
        from app.modules.vault.router import _sealed_dashboard_renderer

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "raw_path": b"/",
            "query_string": b"",
            "headers": [],
            "server": ("testserver", 80),
            "scheme": "http",
            "client": ("127.0.0.1", 1),
            "app": None,
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        render = _sealed_dashboard_renderer(Request(scope, receive), object(), "vault_all")
        deferred = {"active_modules": lambda: [], "vault_views": node_types.view_map()}
        with patch("app.core.templates.DEFERRED_GLOBALS", deferred):
            html = render([], {"total_items": 0, "avg_score": 0}).decode("utf-8")

        class Links(HTMLParser):
            def __init__(self):
                super().__init__()
                self.found = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag in ("script", "img", "source", "video", "audio", "iframe") and attrs.get("src"):
                    self.found.append((tag, attrs["src"]))
                elif tag == "link" and attrs.get("href"):
                    self.found.append((tag, attrs["href"]))

        links = Links()
        links.feed(html)
        packaged = {f"/static/{name}" for name, _kind, _mime in PACKAGE_STATIC_ASSETS}
        local = [
            (tag, urlsplit(ref).path)
            for tag, ref in links.found
            if ref.startswith("/") and not ref.startswith("//")
        ]
        self.assertTrue(local, "the page links no local files; the parser is not seeing the markup")
        missing = [(tag, path) for tag, path in local if path not in packaged]
        self.assertEqual([], missing, "linked by the dashboard but not in the package")

    def test_packaged_page_does_not_poll_or_refetch_cards_it_cannot_have(self):
        """A saved package is a snapshot: no media polling, no per-card refetch."""
        template = (ROOT / "app/modules/vault/templates/vault_dashboard.html").read_text(encoding="utf-8")
        watch = template[template.index("function watchMediaStatus") :]
        self.assertIn("if (packageMode) return;", watch[:400])
        self.assertIn("if (!item && !packageMode)", template)

    def test_package_collections_leave_sealed_workspaces_out(self):
        from app.modules.vault.package_snapshot import package_collections

        def collection(cid, parent, encrypted):
            return SimpleNamespace(id=cid, parent_id=parent, is_encrypted=encrypted)

        rows = [
            collection(1, None, False),
            collection(2, 1, True),
            collection(3, 2, False),
            collection(4, 3, False),
            collection(5, None, True),
        ]
        kept = {c.id: parent for c, parent in package_collections(rows)}
        self.assertEqual({1: None, 3: 1, 4: 3}, kept)
        # The live rows are untouched: assigning would flush on the next commit.
        self.assertEqual(2, rows[2].parent_id)

    def test_vault_snapshot_rejects_alias_before_reading_items(self):
        patch_items, patch_collections = scope_patches([])
        with patch_items as list_items, patch_collections:
            with self.assertRaises(HTTPException):
                run(get_package_items("vault_all_backup", db=object(), user=None))
            with self.assertRaises(HTTPException):
                run(get_package_items("vault_space_x", db=object(), user=None))

        list_items.assert_not_awaited()

    def test_vault_snapshot_order_has_id_tie_breaker(self):
        """The exported snapshot must be ordered, and ordered the same way twice.

        Position travels with the export, so a shared space reads the way it did
        on the instance; the id tiebreaker is what keeps two cards with the same
        position from swapping places between two exports.
        """

        class Result:
            def scalars(self):
                return self

            def all(self):
                return []

        class Database:
            statement = None

            async def execute(self, statement):
                self.statement = statement
                return Result()

        db = Database()
        run(list_vault_package_items(db))
        order_clause = str(db.statement).split("ORDER BY ", 1)[1]

        self.assertEqual(
            "vault_items.is_pinned DESC, vault_items.position ASC NULLS LAST, "
            "vault_items.created_at DESC, vault_items.id ASC",
            order_clause,
        )

    def test_vault_template_uses_only_the_packaged_snapshot_offline(self):
        template = (ROOT / "app/modules/vault/templates/vault_dashboard.html").read_text()

        self.assertIn("packageUrl('/api/vault/package-items')", template)
        self.assertNotIn("packageUrl(`/api/vault/items?limit=500&offset=${offset}", template)


class StoragePackageTests(unittest.TestCase):
    def test_storage_declares_strict_package_provider(self):
        self.assertEqual(("storage_manager",), STORAGE_MODULE.package_prefixes)
        self.assertEqual(
            "app.modules.system.storage.capabilities:resolve_package_resources",
            STORAGE_MODULE.package_resolver,
        )
        with self.assertRaises(ValueError):
            run(resolve_storage_resources("storage_manager_backup", object()))

    def test_storage_resolver_matches_manifest_and_manifest_supports_hybrid(self):
        manifest = run(get_storage_sync_manifest(user=None, hybrid=False))
        resolved = run(resolve_storage_resources("storage_manager", object()))
        hybrid = run(get_storage_sync_manifest(user=None, hybrid=True))

        self.assertEqual(manifest["resources"], resolved)
        self.assertEqual(
            [{"url": "/api/packages/storage_manager/nsp", "type": "container"}],
            hybrid["resources"],
        )

    def test_storage_dashboard_sets_package_read_only_context(self):
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/storage/dashboard",
                "query_string": b"package_id=storage_manager",
                "headers": [],
            }
        )
        with (
            patch(
                "app.modules.system.storage.router.asyncio.to_thread",
                AsyncMock(return_value={"modules": [], "large_files": []}),
            ),
            patch("app.modules.system.storage.router.templates.TemplateResponse") as render,
        ):
            run(storage_dashboard(request, package_id="storage_manager", user=object()))

        context = render.call_args.args[2]
        self.assertTrue(context["package_mode"])
        self.assertTrue(context["is_readonly"])

        with self.assertRaises(HTTPException):
            run(storage_dashboard(request, package_id="storage_manager_backup", user=object()))

    def test_storage_read_only_template_hides_all_mutation_controls(self):
        environment = Environment(
            loader=FileSystemLoader(ROOT / "app/modules/system/storage/templates"),
            autoescape=True,
        )
        register_globals(environment)
        template = environment.get_template("storage_content.html")
        stats = {
            "is_s3": False,
            "bucket_name": None,
            "used_human": "1 KB",
            "used_percent": 1,
            "total_human": "1 MB",
            "free_human": "999 KB",
            "modules": [{"name": "vault", "size_human": "1 KB", "file_count": 1}],
            "large_files": [
                {
                    "module": "vault",
                    "name": "item.bin",
                    "path": "vault/item.bin",
                    "size_human": "1 KB",
                }
            ],
        }

        def translate(_module, key, **kwargs):
            return key.format(**kwargs)

        read_only = template.render(stats=stats, is_readonly=True, _=translate)
        online = template.render(stats=stats, is_readonly=False, _=translate)

        for mutation in (
            'hx-post="/storage/api/recalculate"',
            'hx-post="/storage/api/clean-module',
            'hx-delete="/storage/api/file',
        ):
            self.assertNotIn(mutation, read_only)
            self.assertIn(mutation, online)


if __name__ == "__main__":
    unittest.main()
