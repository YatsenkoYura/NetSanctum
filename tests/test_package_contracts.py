import asyncio
import contextlib
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from starlette.requests import Request

from app.core.nsp2 import (
    HEADER_SIZE,
    MAGIC_FOOTER,
    MAGIC_WRITE,
    parse_footer,
    parse_header,
)
from app.core.packages_router import (
    PackageResourceError,
    download_package_nsp,
    generate_nsp,
    get_resources_for_package,
    load_cached_nsp,
    make_hybrid_manifest,
    make_package_manifest,
    nsp_cache_key,
    publish_cached_nsp,
)

with contextlib.suppress(ModuleNotFoundError):
    from app.modules.alllib.capabilities import resolve_package_resources
with contextlib.suppress(ModuleNotFoundError):
    from app.modules.alllib.router import _package_media_id, get_media_sync_manifest
with contextlib.suppress(ModuleNotFoundError):
    from app.modules.video_archiver.capabilities import (
        resolve_package_resources as resolve_video_package_resources,
    )
with contextlib.suppress(ModuleNotFoundError):
    from app.modules.video_archiver.module import MODULE as VIDEO_MODULE
with contextlib.suppress(ModuleNotFoundError):
    from app.modules.video_archiver.router import _video_resources

ROOT = Path(__file__).resolve().parents[1]

import zstandard as zstd

from tests.module_requirements import requires_modules

_ZSTD_DECOMPRESSOR = zstd.ZstdDecompressor()


def _decompress_index(payload: bytes, footer: dict) -> bytes:
    """Extract and decompress the NSP2 index block."""
    idx_off = footer["index_offset"]
    idx_len = footer["index_len"]
    raw = payload[idx_off : idx_off + idx_len]
    return _ZSTD_DECOMPRESSOR.decompress(raw)


class PackageContractTests(unittest.TestCase):
    def test_manifest_contains_explicit_module_metadata(self):
        manifest = make_package_manifest(
            module_id="music",
            package_id="song_1",
            package_title="Song: Example",
            root_url="/music/dashboard?package_id=song_1",
            resources=[{"url": "/music/audio/1", "type": "binary"}],
        )

        self.assertEqual(2, manifest["schema_version"])
        self.assertEqual("music", manifest["package"]["module"]["id"])
        self.assertEqual("/music/dashboard", manifest["package"]["module"]["root_url"])

    def test_manifest_always_carries_the_nsp_container_block(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
        ):
            manifest = make_package_manifest(
                module_id="music",
                package_id="song_1",
                package_title="Song: Example",
                root_url="/music/dashboard?package_id=song_1",
                resources=[{"url": "/music/audio/1", "type": "binary"}],
            )

        self.assertEqual(
            {
                "url": "/api/packages/song_1/nsp",
                "size": None,
                "sha256": None,
                "sealed": False,
            },
            manifest["nsp"],
        )

    def test_manifest_reports_a_cached_build_without_building_one(self):
        resources = [{"url": "/music/audio/1", "type": "binary"}]
        payload = b"cached container bytes"
        digest = hashlib.sha256(payload).hexdigest()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
        ):
            temporary = Path(directory) / "build.tmp"
            temporary.write_bytes(payload)
            publish_cached_nsp(
                nsp_cache_key("song_1", resources),
                temporary,
                size=len(payload),
                sha256=digest,
            )
            cached = load_cached_nsp(nsp_cache_key("song_1", resources))
            manifest = make_package_manifest(
                module_id="music",
                package_id="song_1",
                package_title="Song: Example",
                root_url="/music/dashboard?package_id=song_1",
                resources=resources,
            )

        self.assertIsNotNone(cached)
        self.assertEqual(len(payload), manifest["nsp"]["size"])
        self.assertEqual(digest, manifest["nsp"]["sha256"])

    def test_large_resources_are_spooled_next_to_the_container_cache(self):
        # A package holding videos is larger than the process temp dir in the
        # shipped image, so the spool must share the cache's volume rather than
        # discover ENOSPC halfway through a build.
        from app.core.packages_router import _nsp_spool_root

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
        ):
            spool = _nsp_spool_root()

            self.assertEqual(Path(directory) / "spool", spool)
            self.assertTrue(spool.is_dir())

    def test_hybrid_manifest_keeps_the_nsp_block(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
        ):
            manifest = make_package_manifest(
                module_id="music",
                package_id="song_1",
                package_title="Song: Example",
                root_url="/music/dashboard?package_id=song_1",
                resources=[{"url": "/music/dashboard", "type": "html"}],
            )
            hybrid = make_hybrid_manifest("song_1", manifest)

        self.assertEqual("/api/packages/song_1/nsp", hybrid["nsp"]["url"])
        self.assertFalse(hybrid["nsp"]["sealed"])

    def test_hybrid_manifest_keeps_sealed_and_adds_container(self):
        """NSP2 packs binary, so only sealed resources stay standalone."""
        manifest = make_package_manifest(
            module_id="music",
            package_id="song_1",
            package_title="Song: Example",
            root_url="/music/dashboard?package_id=song_1",
            resources=[
                {"url": "/music/dashboard", "type": "html"},
                {"url": "/music/audio/1", "type": "binary"},
            ],
        )

        hybrid = make_hybrid_manifest("song_1", manifest)

        # Binary is now packed into NSP2, only sealed resources stay standalone
        self.assertEqual(
            [{"url": "/api/packages/song_1/nsp", "type": "container"}],
            hybrid["resources"],
        )

    def test_desktop_bridge_uses_manifest_url_not_manifest_payload(self):
        base = (ROOT / "app/core/templates/base.html").read_text()

        self.assertIn("__NETSANCTUM_DESKTOP__?.requestDownload", base)
        self.assertIn("requestDownload(manifestUrl)", base)
        self.assertIn("pathHasPackage", base)
        self.assertIn("manifest_url: manifestUrl", base)
        self.assertIn("sessionStorage.removeItem('active_package_id')", base)
        self.assertIn("input instanceof Request", base)
        self.assertIn("Offline packages are read-only.", base)
        self.assertIn("this.form.requestSubmit()", base)

    def test_manifest_rejects_external_resources_and_deduplicates_urls(self):
        manifest = make_package_manifest(
            module_id="music",
            package_id="song_1",
            package_title="Song: Example",
            root_url="/music/dashboard?package_id=song_1",
            resources=[
                {"url": "/static/tailwind.css", "type": "css"},
                {"url": "/static/tailwind.css", "type": "css"},
            ],
        )
        self.assertEqual(1, len(manifest["resources"]))

        with self.assertRaises(ValueError):
            make_package_manifest(
                module_id="music",
                package_id="song_1",
                package_title="Song: Example",
                root_url="/music/dashboard?package_id=song_1",
                resources=[{"url": "https://example.com/cover.jpg", "type": "image"}],
            )

    def test_manifest_rejects_invalid_resource_identity(self):
        base = {
            "module_id": "music",
            "package_id": "song_1",
            "package_title": "Song: Example",
            "root_url": "/music/dashboard?package_id=song_1",
        }
        invalid_resources = (
            {"url": "/music/audio/1", "type": "binary", "size": -1, "sha256": "a" * 64},
            {"url": "/music/audio/1", "type": "binary", "size": 10, "sha256": "A" * 64},
        )
        for resource in invalid_resources:
            with self.subTest(resource=resource), self.assertRaises(ValueError):
                make_package_manifest(**base, resources=[resource])

        for legacy_resource in (
            {"url": "/music/audio/1", "type": "binary", "size": 10},
            {"url": "/music/audio/1", "type": "binary", "sha256": "a" * 64},
        ):
            with self.subTest(resource=legacy_resource):
                manifest = make_package_manifest(**base, resources=[legacy_resource])
                self.assertEqual([legacy_resource], manifest["resources"])

    def test_manifest_rejects_conflicting_duplicate_resource_definitions(self):
        with self.assertRaises(ValueError):
            make_package_manifest(
                module_id="music",
                package_id="song_1",
                package_title="Song: Example",
                root_url="/music/dashboard?package_id=song_1",
                resources=[
                    {"url": "/music/audio/1", "type": "binary"},
                    {"url": "/music/audio/1", "type": "image"},
                ],
            )

    @requires_modules("video_archiver")
    def test_video_module_declares_package_provider(self):
        self.assertEqual(("video_playlist_", "video_"), VIDEO_MODULE.package_prefixes)
        self.assertEqual(
            "app.modules.video_archiver.capabilities:resolve_package_resources",
            VIDEO_MODULE.package_resolver,
        )

    @requires_modules("video_archiver")
    def test_video_manifest_resource_includes_known_media_identity(self):
        video = SimpleNamespace(
            id="video-id",
            file_path="video.mp4",
            file_size=123456,
            sha256="a" * 64,
            thumbnail_path=None,
            channel_avatar_url=None,
            subtitles=None,
        )

        resources = _video_resources(video, "video_video-id")
        media = next(resource for resource in resources if resource["type"] == "binary")

        self.assertEqual(123456, media["size"])
        self.assertEqual("a" * 64, media["sha256"])

    @requires_modules("video_archiver")
    def test_legacy_video_manifest_resource_allows_missing_media_identity(self):
        video = SimpleNamespace(
            id="legacy",
            file_path="legacy.mp4",
            file_size=None,
            sha256=None,
            thumbnail_path=None,
            channel_avatar_url=None,
            subtitles=None,
        )

        media = next(
            resource for resource in _video_resources(video, "video_legacy") if resource["type"] == "binary"
        )

        self.assertNotIn("size", media)
        self.assertNotIn("sha256", media)

    @requires_modules("alllib")
    def test_alllib_manifest_covers_package_runtime_urls(self):
        media = SimpleNamespace(
            id=7,
            media_type="novel",
            title="Example",
            cover_path=None,
        )
        chapter = SimpleNamespace(
            id=11,
            content_html="",
            pages_list=None,
            video_path=None,
        )

        class Result:
            def scalars(self):
                return self

            def all(self):
                return [chapter]

        class Database:
            async def get(self, model, item_id):
                return media

            async def execute(self, statement):
                return Result()

        manifest = asyncio.run(get_media_sync_manifest(7, db=Database(), user=None, hybrid=False))
        urls = {resource["url"] for resource in manifest["resources"]}

        self.assertIn("/alllib/ui/chapter/11?package_id=novel_7", urls)
        self.assertNotIn("/alllib/ui/active_downloads?package_id=novel_7", urls)
        self.assertNotIn("/alllib/ui/settings?package_id=novel_7", urls)
        self.assertNotIn("/alllib/dashboard", urls)
        self.assertNotIn("/alllib/ui/chapter/11", urls)
        self.assertIn("/static/placeholder.svg", urls)
        self.assertEqual("/alllib/reader/7?package_id=novel_7", manifest["root_url"])

    @requires_modules("alllib")
    def test_alllib_package_ids_are_strict(self):
        self.assertEqual(7, _package_media_id("novel_7"))
        self.assertIsNone(_package_media_id(None))
        with self.assertRaises(HTTPException):
            _package_media_id("video_7")
        with self.assertRaises(HTTPException):
            _package_media_id("novel_0")

    def test_nsp_compiler_preserves_query_bearing_resource_keys(self):
        """NSP2 packs all resources (including binary) and preserves query-bearing URLs."""
        resources = [
            {"url": "/static/tailwind.css", "type": "css"},
            {"url": "/alllib/ui/chapter/11?package_id=novel_7", "type": "html"},
            {"url": "/alllib/api/novel/7/export", "type": "binary"},
        ]
        package_info = {
            "schema_version": 2,
            "package": {"id": "test_pkg", "title": "Test", "revision": 1, "root_url": "/"},
            "runtime": {"embedded": True, "sha256": ""},
        }

        class Response:
            status_code = 200

            def __init__(self, url):
                self.headers = {"content-type": "text/plain"}
                self.content = url.encode()

            async def aiter_bytes(self):
                yield self.content

        class Stream:
            def __init__(self, response):
                self.response = response

            async def __aenter__(self):
                return self.response

            async def __aexit__(self, *exc_info):
                return False

        class Client:
            def stream(self, method, url, headers, cookies):
                return Stream(Response(url))

        async def compile_package():
            return b"".join(
                [
                    chunk
                    async for chunk in generate_nsp(
                        resources,
                        Client(),
                        {},
                        {},
                        package_info,
                    )
                ]
            )

        payload = asyncio.run(compile_package())
        # NSP2: 32-byte header + data + index + footer(72 bytes)
        self.assertEqual(MAGIC_WRITE, payload[:4])
        fmt_ver, _flags, _cid = parse_header(payload[:HEADER_SIZE])
        self.assertEqual(2, fmt_ver)
        footer = parse_footer(payload[-72:])
        self.assertEqual(MAGIC_FOOTER, payload[len(payload) - 4 :])
        self.assertEqual(2, footer["format_version"])

        index = json.loads(_decompress_index(payload, footer))
        # NSP2 includes binary — all three URLs present in entries
        entry_urls = {e["url"] for e in index["entries"]}
        self.assertIn("/static/tailwind.css", entry_urls)
        self.assertIn("/alllib/ui/chapter/11?package_id=novel_7", entry_urls)
        self.assertIn("/alllib/api/novel/7/export", entry_urls)
        # Verify blob SHA-256 lengths
        for blob in index["blobs"]:
            self.assertEqual(64, len(blob["sha256"]))

    def test_nsp_compiler_rejects_partial_packages(self):
        package_info = {
            "schema_version": 2,
            "package": {"id": "test", "title": "Test", "revision": 1, "root_url": "/"},
            "runtime": {"embedded": True, "sha256": ""},
        }

        class Response:
            status_code = 404
            content = b""

            def __init__(self):
                self.headers = {}

        class Stream:
            async def __aenter__(self):
                return Response()

            async def __aexit__(self, *exc_info):
                return False

        class Client:
            def stream(self, method, url, headers, cookies):
                return Stream()

        async def compile_package():
            return b"".join(
                [
                    chunk
                    async for chunk in generate_nsp(
                        [{"url": "/missing", "type": "json"}],
                        Client(),
                        {},
                        {},
                        package_info,
                    )
                ]
            )

        with self.assertRaises(PackageResourceError):
            asyncio.run(compile_package())

    def test_nsp_endpoint_reuses_the_trusted_request_host(self):
        request = Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "http",
                "path": "/api/packages/song_1/nsp",
                "query_string": b"",
                "headers": [(b"host", b"localhost")],
                "server": ("localhost", 80),
                "client": ("127.0.0.1", 1234),
            }
        )

        async def download():
            with patch(
                "app.core.packages_router.get_resources_for_package",
                AsyncMock(return_value=[{"url": "/static/placeholder.svg", "type": "image"}]),
            ):
                response = await download_package_nsp("song_1", request, user=object())
                return b"".join([chunk async for chunk in response.body_iterator])

        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"NETSANCTUM_NSP_CACHE_DIR": directory}),
        ):
            payload = asyncio.run(download())
        # NSP2: header starts with MAGIC_WRITE
        self.assertEqual(MAGIC_WRITE, payload[:4])
        # Footer ends with MAGIC_FOOTER
        self.assertEqual(MAGIC_FOOTER, payload[len(payload) - 4 :])

    @requires_modules("video_archiver")
    def test_offline_templates_only_request_packaged_vault_and_video_urls(self):
        vault = (ROOT / "app/modules/vault/templates/vault_dashboard.html").read_text()
        video = (ROOT / "app/modules/video_archiver/templates/video_dashboard.html").read_text()

        self.assertIn("for (let offset = 0; ; offset += 500)", vault)
        self.assertIn("{% if not package_mode %}loadManagement();{% endif %}", video)
        self.assertIn("{% if package_scope != 'video' %}", video)
        self.assertIn("video.dataset.mediaId", video)

    @requires_modules("alllib")
    def test_alllib_package_resolver_rejects_type_aliases(self):
        media = SimpleNamespace(id=7, media_type="novel", title="Example", cover_path=None)

        class Result:
            def scalars(self):
                return self

            def all(self):
                return []

        class Database:
            async def get(self, model, item_id):
                return media

            async def execute(self, statement):
                return Result()

        with self.assertRaises(ValueError):
            asyncio.run(resolve_package_resources("anime_7", Database()))

    def test_resolver_value_error_is_a_client_error(self):
        """A resolver that rejects the id does so with 400, not with a 500.

        The id is the caller's input; only a ValueError raised while
        normalizing the resolver's *result* — a list this router is
        responsible for — still counts as a server fault.
        """

        async def resolver(package_id, db):
            raise ValueError("Invalid Vault package ID")

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

        with (
            patch("app.core.packages_router.AsyncSessionLocal", return_value=Session()),
            patch("app.core.packages_router.module_registry.package_resolver", return_value=resolver),
            self.assertRaises(HTTPException) as caught,
        ):
            asyncio.run(get_resources_for_package("vault_example"))

        self.assertEqual(400, caught.exception.status_code)
        self.assertEqual("Invalid Vault package ID", caught.exception.detail)

    @requires_modules("video_archiver")
    def test_video_package_resolver_rejects_malformed_ids(self):
        """Malformed video ids fail before any lookup, as 400 rather than 500."""
        for package_id in ("video_playlist_abc", "video_playlist_0", "video_", "song_1"):
            with self.subTest(package_id=package_id), self.assertRaises(HTTPException) as caught:
                asyncio.run(resolve_video_package_resources(package_id, None))
            self.assertEqual(400, caught.exception.status_code)

    @requires_modules("video_archiver")
    def test_video_package_resolver_enforces_package_identity(self):
        """A manifest that names another package is refused, not served."""

        async def run():
            with patch(
                "app.modules.video_archiver.router.get_playlist_sync_manifest",
                AsyncMock(return_value={"package_id": "video_playlist_9", "resources": []}),
            ):
                await resolve_video_package_resources("video_playlist_7", None)

        with self.assertRaises(HTTPException) as caught:
            asyncio.run(run())

        self.assertEqual(400, caught.exception.status_code)
        self.assertEqual("Video package identity mismatch", caught.exception.detail)

    @requires_modules("video_archiver")
    def test_video_package_resolver_returns_resources_for_a_valid_id(self):
        manifest = AsyncMock(
            return_value={"package_id": "video_abc", "resources": [{"url": "/x", "type": "json"}]}
        )
        with patch("app.modules.video_archiver.router.get_video_sync_manifest", manifest):
            resources = asyncio.run(resolve_video_package_resources("video_abc", None))

        self.assertEqual([{"url": "/x", "type": "json"}], resources)
        manifest.assert_awaited_once_with("abc", db=None, hybrid=False)

    @requires_modules("video_archiver")
    def test_video_package_resolver_reads_the_v2_nested_identity(self):
        # The manifest builder nests the id under ``package.id``; reading only
        # the legacy flat key rejected every real package as a mismatch.
        manifest = AsyncMock(
            return_value={
                "package": {"id": "video_abc"},
                "resources": [{"url": "/x", "type": "json"}],
            }
        )
        with patch("app.modules.video_archiver.router.get_video_sync_manifest", manifest):
            resources = asyncio.run(resolve_video_package_resources("video_abc", None))

        self.assertEqual([{"url": "/x", "type": "json"}], resources)


if __name__ == "__main__":
    unittest.main()
