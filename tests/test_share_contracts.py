import asyncio
import contextlib
import inspect
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, call, patch

from fastapi import HTTPException, Request, Response
from pydantic import ValidationError

from app.core import security as core_security
from app.core.module_types import ShareSpec
from app.core.modules import ModuleRegistry
from app.core.security import OPERATOR_SHARE_COOKIE, get_operator_share_id

with contextlib.suppress(ModuleNotFoundError):
    from app.modules.alllib.share import AllLibShareProvider
from app.modules.music.share import MusicShareProvider, _selected_songs
from app.modules.system.sharing import router as sharing_router
from app.modules.system.sharing.router import (
    _dispatch_shared_api,
    _harden_shared_response,
    _render_shared_application,
    shared_application,
    shared_module_api,
)
from app.modules.system.sharing.schemas import ShareCreate
from app.modules.system.sharing.service import (
    CLEAR_SHARE_SESSIONS_SCRIPT,
    CREATE_SESSION_SCRIPT,
    MAX_SHARE_SESSIONS,
    RESERVE_PASSWORD_ATTEMPT_SCRIPT,
    hash_secret,
    is_active,
    session_ttl,
    verify_secret,
)
from app.modules.vault.share import VaultShareProvider

with contextlib.suppress(ModuleNotFoundError):
    from app.modules.video_archiver.share import VideoShareProvider
from tests.module_requirements import requires_modules

ROOT = Path(__file__).resolve().parents[1]


def make_request(path: str = "/s/share-id", cookie: str | None = None) -> Request:
    headers = [(b"cookie", cookie.encode())] if cookie else []
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": headers,
            "query_string": b"",
            "scheme": "https",
            "server": ("testserver", 443),
            "client": ("127.0.0.1", 1234),
            "root_path": "",
        }
    )


class ShareServiceTests(unittest.TestCase):
    def test_secret_is_hashed_and_compared(self):
        secret_hash = hash_secret("secret")

        self.assertNotEqual("secret", secret_hash)
        self.assertTrue(verify_secret("secret", secret_hash))
        self.assertFalse(verify_secret("wrong", secret_hash))

    def test_expiration_is_enforced_without_worker_cleanup(self):
        now = datetime.now(UTC)
        active = cast(Any, SimpleNamespace(status="active", expires_at=now + timedelta(minutes=5)))
        expired = cast(Any, SimpleNamespace(status="active", expires_at=now - timedelta(seconds=1)))

        self.assertTrue(is_active(active, now))
        self.assertFalse(is_active(expired, now))

    def test_session_never_outlives_share(self):
        now = datetime.now(UTC)
        share = cast(Any, SimpleNamespace(expires_at=now + timedelta(seconds=90)))

        self.assertEqual(90, session_ttl(share, now))

    def test_shared_html_blocks_external_and_embedded_content(self):
        response = _harden_shared_response(Response())

        self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", response.headers["Content-Security-Policy"])
        self.assertEqual("DENY", response.headers["X-Frame-Options"])
        self.assertEqual("no-referrer", response.headers["Referrer-Policy"])

    def test_password_length_is_validated_in_characters_and_utf8_bytes(self):
        base = {"module_id": "video_archiver", "title": "Shared videos"}

        with self.assertRaises(ValidationError):
            ShareCreate.model_validate({**base, "password": "1234567"})
        with self.assertRaises(ValidationError):
            ShareCreate.model_validate({**base, "password": ""})
        ShareCreate.model_validate({**base, "password": "x" * 72})
        with self.assertRaises(ValidationError):
            ShareCreate.model_validate({**base, "password": "x" * 73})
        with self.assertRaises(ValidationError):
            ShareCreate.model_validate({**base, "password": "я" * 37})

    def test_redis_scripts_enforce_atomic_security_contracts(self):
        self.assertIn('redis.call("ZREMRANGEBYSCORE"', CREATE_SESSION_SCRIPT)
        self.assertIn('redis.call("ZRANGE"', CREATE_SESSION_SCRIPT)
        self.assertIn('redis.call("SETEX"', CREATE_SESSION_SCRIPT)
        self.assertIn('redis.call("EXISTS", KEYS[3])', CREATE_SESSION_SCRIPT)
        self.assertIn('redis.call("ZRANGE", KEYS[1]', CLEAR_SHARE_SESSIONS_SCRIPT)
        self.assertEqual(32, MAX_SHARE_SESSIONS)
        self.assertIn('redis.call("INCR"', RESERVE_PASSWORD_ATTEMPT_SCRIPT)
        self.assertIn('redis.call("EXPIRE"', RESERVE_PASSWORD_ATTEMPT_SCRIPT)

    def test_interactive_share_path_must_be_local(self):
        with self.assertRaises(ValueError):
            ShareSpec(
                provider="example.provider:SHARE",
                selector_key="item_ids",
                dashboard_template="dashboard.html",
                api_prefix="/api/example",
                interactive_entry_path="https://example.com/tabletop",
            )


class ShareOperatorSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_operator_session_is_scoped_to_its_module(self):
        request = make_request(cookie=f"{OPERATOR_SHARE_COOKIE}=operator-session")
        with patch.object(
            core_security.redis_client,
            "get",
            AsyncMock(return_value="tabletop_games:share-id"),
        ):
            tabletop_share_id = await get_operator_share_id(request, "tabletop_games")
            video_share_id = await get_operator_share_id(request, "video_archiver")

        self.assertEqual("share-id", tabletop_share_id)
        self.assertIsNone(video_share_id)


class ShareRouteSecurityTests(unittest.IsolatedAsyncioTestCase):
    async def test_interactive_share_creates_scoped_operator_session(self):
        request = make_request()
        share = SimpleNamespace(
            id="share-id",
            module_id="tabletop_games",
            is_public=False,
            password_hash=None,
            expires_at=None,
            access_count=0,
            last_accessed_at=None,
        )
        db = AsyncMock()

        with (
            patch.object(sharing_router.redis_client, "eval", AsyncMock(return_value=1)) as evaluate,
            patch.object(sharing_router.secrets, "token_urlsafe", return_value="operator-session"),
        ):
            response = await sharing_router._establish_session(request, share, db, "/tabletop")

        self.assertEqual(303, response.status_code)
        self.assertEqual("/tabletop", response.headers["location"])
        self.assertIn(f"{OPERATOR_SHARE_COOKIE}=operator-session", response.headers["set-cookie"])
        self.assertIn("Path=/", response.headers["set-cookie"])
        self.assertIn("tabletop_games:share-id", evaluate.await_args.args)

    async def test_public_interactive_share_reuses_one_session(self):
        request = make_request()
        share = SimpleNamespace(
            id="share-id",
            module_id="tabletop_games",
            is_public=True,
            password_hash=None,
            expires_at=None,
            access_count=0,
            last_accessed_at=None,
        )
        db = AsyncMock()

        with (
            patch.object(sharing_router.redis_client, "eval", AsyncMock(return_value=2)),
            patch.object(sharing_router.secrets, "token_urlsafe") as create_token,
        ):
            response = await sharing_router._establish_session(request, share, db, "/tabletop")

        create_token.assert_not_called()
        self.assertIn(f"{OPERATOR_SHARE_COOKIE}=share-id", response.headers["set-cookie"])
        db.commit.assert_not_awaited()

    @requires_modules("video_archiver")
    async def test_public_share_without_password_skips_session_and_db_write(self):
        request = make_request()
        share = SimpleNamespace(
            id="share-id",
            is_public=True,
            password_hash=None,
            module_id="video_archiver",
        )
        db = AsyncMock()

        with (
            patch.object(sharing_router, "_active_share", AsyncMock(return_value=share)) as active_share,
            patch.object(
                sharing_router,
                "_render_shared_application",
                AsyncMock(return_value=Response("shared")),
            ) as render,
            patch.object(sharing_router, "_has_session", AsyncMock()) as has_session,
            patch.object(sharing_router, "_establish_session", AsyncMock()) as establish_session,
        ):
            response = await shared_application("share-id", request, db)

        self.assertEqual(b"shared", response.body)
        active_share.assert_awaited_once_with(db, "share-id")
        has_session.assert_not_awaited()
        establish_session.assert_not_awaited()
        render.assert_awaited_once_with(request, share)
        db.commit.assert_not_awaited()

    async def test_public_interactive_share_establishes_operator_session(self):
        request = make_request()
        share = SimpleNamespace(
            id="share-id",
            is_public=True,
            password_hash=None,
            module_id="tabletop_games",
        )
        spec = SimpleNamespace(interactive_entry_path="/tabletop")
        db = AsyncMock()
        redirect = Response(status_code=303, headers={"Location": "/tabletop"})

        with (
            patch.object(sharing_router, "_active_share", AsyncMock(return_value=share)),
            patch.object(sharing_router, "_share_spec", return_value=spec),
            patch.object(sharing_router, "_has_session", AsyncMock(return_value=False)),
            patch.object(
                sharing_router,
                "_establish_session",
                AsyncMock(return_value=redirect),
            ) as establish_session,
            patch.object(sharing_router, "_render_shared_application", AsyncMock()) as render,
        ):
            response = await shared_application("share-id", request, db)

        self.assertEqual(303, response.status_code)
        establish_session.assert_awaited_once_with(request, share, db, "/tabletop")
        render.assert_not_awaited()

    async def test_public_resource_is_authorized_without_session(self):
        request = make_request("/s/share-id/api/video-archiver/videos")
        share = SimpleNamespace(
            id="share-id",
            is_public=True,
            password_hash=None,
            module_id="video_archiver",
        )
        db = AsyncMock()

        with (
            patch.object(sharing_router, "_active_share", AsyncMock(return_value=share)) as active_share,
            patch.object(
                sharing_router,
                "_dispatch_shared_api",
                AsyncMock(return_value=Response("asset")),
            ) as dispatch,
            patch.object(sharing_router, "_has_session", AsyncMock()) as has_session,
        ):
            response = await shared_module_api("share-id", "video-archiver/videos", request, db)

        self.assertEqual(b"asset", response.body)
        active_share.assert_awaited_once_with(db, "share-id")
        has_session.assert_not_awaited()
        dispatch.assert_awaited_once_with(request, share, db, "api/video-archiver/videos")

    async def test_password_rate_limit_has_retry_after_header(self):
        request = make_request()

        with patch.object(
            sharing_router.redis_client,
            "eval",
            AsyncMock(return_value=[0, 27]),
        ):
            with self.assertRaises(HTTPException) as raised:
                await sharing_router._reserve_password_attempt(request, "share-id")

        self.assertEqual(429, raised.exception.status_code)
        self.assertEqual("27", raised.exception.headers["Retry-After"])

    async def test_password_attempt_is_reserved_before_threaded_bcrypt(self):
        request = make_request()
        share = cast(Any, SimpleNamespace(id="share-id", password_hash="password-hash"))
        operations = []

        async def reserve_attempt(*args):
            operations.append("reserve")
            return [1, 300]

        async def verify_in_thread(*args):
            operations.append("bcrypt")
            return True

        reserve = AsyncMock(side_effect=reserve_attempt)
        delete = AsyncMock()

        with (
            patch.object(sharing_router.redis_client, "eval", reserve),
            patch.object(sharing_router.redis_client, "delete", delete),
            patch.object(
                sharing_router.asyncio,
                "to_thread",
                AsyncMock(side_effect=verify_in_thread),
            ) as to_thread,
        ):
            valid = await sharing_router._check_password(request, share, "password")

        self.assertTrue(valid)
        reserve.assert_awaited_once()
        to_thread.assert_awaited_once_with(
            sharing_router.verify_password,
            "password",
            "password-hash",
        )
        self.assertEqual(["reserve", "bcrypt"], operations)
        delete.assert_awaited_once_with("share_attempts:share-id:127.0.0.1")

    async def test_revocation_marker_blocks_racing_session_creation(self):
        share = cast(
            Any,
            SimpleNamespace(
                id="share-id",
                module_id="video_archiver",
                expires_at=None,
                access_count=0,
                last_accessed_at=None,
            ),
        )
        db = AsyncMock()
        with patch.object(sharing_router.redis_client, "eval", AsyncMock(return_value=0)):
            with self.assertRaises(HTTPException) as raised:
                await sharing_router._establish_session(make_request(), share, db)

        self.assertEqual(404, raised.exception.status_code)
        db.commit.assert_not_awaited()

    async def test_revoke_atomically_clears_indexed_sessions(self):
        share = SimpleNamespace(id="share-id", status="active", revoked_at=None)
        db = AsyncMock()
        db.get.return_value = share
        evaluate = AsyncMock(return_value=2)

        with patch.object(sharing_router.redis_client, "eval", evaluate):
            result = await sharing_router.revoke_share("share-id", db, SimpleNamespace())

        self.assertEqual({"status": "revoked", "id": "share-id"}, result)
        db.flush.assert_awaited_once()
        evaluate.assert_awaited_once_with(
            CLEAR_SHARE_SESSIONS_SCRIPT,
            2,
            "share_sessions:share-id",
            "share_revoked:share-id",
            "share_session:",
        )

    async def test_revoke_rolls_back_when_sessions_cannot_be_cleared(self):
        share = SimpleNamespace(id="share-id", status="active", revoked_at=None)
        db = AsyncMock()
        db.get.return_value = share

        with patch.object(
            sharing_router,
            "_clear_share_sessions",
            AsyncMock(side_effect=RuntimeError("redis unavailable")),
        ):
            with self.assertRaises(HTTPException) as raised:
                await sharing_router.revoke_share("share-id", db, SimpleNamespace())

        self.assertEqual(503, raised.exception.status_code)
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    async def test_revoke_all_marks_active_shares_and_clears_sessions(self):
        shares = [
            SimpleNamespace(id="share-a", status="active", revoked_at=None),
            SimpleNamespace(id="share-b", status="active", revoked_at=None),
        ]
        result_proxy = SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: shares))
        db = AsyncMock()
        db.execute.return_value = result_proxy
        with patch.object(
            sharing_router,
            "_clear_share_sessions",
            AsyncMock(return_value=1),
        ) as clear_sessions:
            result = await sharing_router.revoke_all_shares(db, SimpleNamespace())

        self.assertEqual({"status": "revoked", "count": 2}, result)
        self.assertTrue(all(share.status == "revoked" for share in shares))
        db.commit.assert_awaited_once()
        self.assertEqual([call("share-a"), call("share-b")], clear_sessions.await_args_list)


class ShareProviderTests(unittest.TestCase):
    @requires_modules("video_archiver")
    def test_video_provider_is_loaded_only_for_active_module(self):
        active = ModuleRegistry.discover({"video_archiver"})
        disabled = ModuleRegistry.discover(set())

        provider = active.share_provider("video_archiver")
        spec = active.share_spec("video_archiver")
        self.assertIsNotNone(provider)
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual("video_ids", spec.selector_key)
        self.assertEqual(
            {"video_ids", "playlist_ids"},
            {item.selector_key for item in spec.declared_selection_types},
        )
        self.assertIsNone(disabled.share_provider("video_archiver"))

    @requires_modules("tabletop_games")
    def test_tabletop_provider_declares_interactive_panel_access(self):
        registry = ModuleRegistry.discover({"tabletop_games"})
        spec = registry.share_spec("tabletop_games")

        self.assertIsNotNone(registry.share_provider("tabletop_games"))
        self.assertIsNotNone(spec)
        assert spec is not None
        self.assertEqual("/tabletop", spec.interactive_entry_path)

    @requires_modules("video_archiver")
    def test_selected_video_outside_scope_is_hidden(self):
        provider = VideoShareProvider()
        share = SimpleNamespace(selection_mode="selected", selector={"video_ids": ["allowed"]})

        with (
            patch.object(provider, "_selected_videos", AsyncMock(return_value=[])),
            self.assertRaises(HTTPException) as raised,
        ):
            asyncio.run(provider._get_allowed_video(AsyncMock(), share, "other"))

        self.assertEqual(404, raised.exception.status_code)

    @requires_modules("video_archiver")
    def test_music_and_video_accept_mixed_item_and_playlist_selection(self):
        def result(values):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: values))

        music_db = AsyncMock()
        music_db.execute.side_effect = [result([3]), result([7]), result([4, 5])]
        music = asyncio.run(
            MusicShareProvider().selection(
                music_db,
                "selected",
                {"song_ids": ["3"], "playlist_ids": ["7"]},
            )
        )
        video_db = AsyncMock()
        video_db.execute.side_effect = [result(["video-1"]), result([9]), result(["video-2"])]
        video = asyncio.run(
            VideoShareProvider().selection(
                video_db,
                "selected",
                {"video_ids": ["video-1"], "playlist_ids": ["9"]},
            )
        )

        self.assertEqual(
            {"song_ids": [3, 4, 5], "playlist_ids": [7]},
            music,
        )
        self.assertEqual(
            {
                "video_ids": ["video-1", "video-2"],
                "playlist_ids": [9],
            },
            video,
        )

    @requires_modules("video_archiver")
    def test_selected_playlists_expand_the_shared_media_scope(self):
        def result(values):
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: values))

        songs = [SimpleNamespace(id=2), SimpleNamespace(id=3)]
        music_db = AsyncMock()
        music_db.execute.return_value = result(songs)
        selected_songs = asyncio.run(
            _selected_songs(
                music_db,
                SimpleNamespace(
                    selection_mode="selected",
                    selector={"song_ids": [2, 3], "playlist_ids": [7]},
                ),
            )
        )

        videos = [SimpleNamespace(id="video-2"), SimpleNamespace(id="video-3")]
        video_db = AsyncMock()
        video_db.execute.return_value = result(videos)
        selected_videos = asyncio.run(
            VideoShareProvider()._selected_videos(
                video_db,
                SimpleNamespace(
                    selection_mode="selected",
                    selector={"video_ids": ["video-2", "video-3"], "playlist_ids": [9]},
                ),
            )
        )

        self.assertEqual([2, 3], [song.id for song in selected_songs])
        self.assertEqual(["video-2", "video-3"], [video.id for video in selected_videos])

    def test_sharing_ui_builds_multi_type_selectors_and_bulk_revoke(self):
        template = (ROOT / "app/modules/system/sharing/templates/shares_dashboard.html").read_text()

        self.assertIn("input.dataset.selectorKey", template)
        self.assertIn("revokeAllShares", template)
        self.assertIn("shares.filter(share => share.status === 'active')", template)

    def test_public_routes_do_not_depend_on_owner_auth(self):
        application_dependencies = {
            parameter.name for parameter in inspect.signature(shared_application).parameters.values()
        }
        api_dependencies = {
            parameter.name for parameter in inspect.signature(shared_module_api).parameters.values()
        }

        self.assertNotIn("user", application_dependencies)
        self.assertNotIn("user", api_dependencies)

    @requires_modules("video_archiver")
    def test_shared_video_template_uses_only_scoped_resource_urls(self):
        template = (ROOT / "app/modules/video_archiver/templates/video_dashboard.html").read_text()
        provider = (ROOT / "app/modules/video_archiver/share.py").read_text()
        router = (ROOT / "app/modules/system/sharing/router.py").read_text()

        self.assertIn('extends module_base|default("base.html")', template)
        self.assertNotIn("handle_api", provider)
        self.assertNotIn("serve_asset", provider)
        self.assertIn('"/s/{share_id}/api/{path:path}"', router)
        self.assertFalse((ROOT / "app/modules/video_archiver/templates/shared_video.html").exists())


class SharedApiRoutingTests(unittest.IsolatedAsyncioTestCase):
    @requires_modules("video_archiver")
    async def test_a_scoped_url_reaches_its_provider_through_the_real_route(self):
        # What the route captures is the point, so the URL a shared page asks for
        # is matched by the route's own pattern rather than typed in by hand.
        route = next(r for r in sharing_router.router.routes if r.path == "/s/{share_id}/api/{path:path}")
        params = route.path_regex.match("/s/share-id/api/video-archiver/videos").groupdict()
        share = SimpleNamespace(id="share-id", module_id="video_archiver")
        provider = SimpleNamespace(entities=AsyncMock(return_value=[{"id": "video-id"}]))

        with (
            patch.object(sharing_router, "_active_share", AsyncMock(return_value=share)),
            patch.object(sharing_router, "_is_authorized", AsyncMock(return_value=True)),
            patch.object(sharing_router, "_provider", return_value=provider),
        ):
            response = await shared_module_api(
                params["share_id"], params["path"], make_request(), AsyncMock()
            )

        self.assertEqual(200, response.status_code)
        provider.entities.assert_awaited_once()


class SharedVideoUiTests(unittest.IsolatedAsyncioTestCase):
    @requires_modules("video_archiver")
    async def test_core_renders_owner_dashboard_with_scoped_urls(self):
        request = make_request()
        cases = (
            ("video_archiver", "/s/share-id/api/video-archiver/videos"),
            ("music", "/s/share-id/api/music/songs"),
            ("alllib", "/s/share-id/api/alllib/library"),
            ("vault", "/s/share-id/api/vault/items"),
        )
        for module_id, scoped_url in cases:
            with self.subTest(module=module_id):
                share = SimpleNamespace(id="share-id", module_id=module_id)
                response = await _render_shared_application(request, share)
                body = response.body.decode()
                self.assertIn(scoped_url, body)

    @requires_modules("video_archiver")
    async def test_content_providers_reject_empty_selected_scope(self):
        providers = (
            (VideoShareProvider(), "video_ids"),
            (MusicShareProvider(), "song_ids"),
            (AllLibShareProvider(), "media_ids"),
            (VaultShareProvider(), "item_ids"),
        )
        for provider, selector_key in providers:
            with self.subTest(selector=selector_key), self.assertRaises(HTTPException) as raised:
                await provider.selection(AsyncMock(), "selected", {selector_key: []})
            self.assertEqual(422, raised.exception.status_code)

    async def test_core_rejects_mutations_before_provider_dispatch(self):
        request = make_request()
        request.scope["method"] = "DELETE"
        share = SimpleNamespace(id="share-id", module_id="video_archiver")

        with patch.object(sharing_router, "_provider") as provider:
            response = await _dispatch_shared_api(
                request,
                share,
                AsyncMock(),
                "api/video-archiver/videos/video-id",
            )

        provider.assert_not_called()
        self.assertEqual(403, response.status_code)

    @requires_modules("video_archiver")
    async def test_core_dispatches_only_declared_routes(self):
        request = make_request()
        share = SimpleNamespace(id="share-id", module_id="video_archiver")
        provider = SimpleNamespace(entities=AsyncMock(return_value=[{"id": "video-id"}]))

        with patch.object(sharing_router, "_provider", return_value=provider):
            response = await _dispatch_shared_api(
                request,
                share,
                AsyncMock(),
                "api/video-archiver/videos",
            )

        self.assertEqual(200, response.status_code)
        provider.entities.assert_awaited_once()
        with self.assertRaises(HTTPException) as raised:
            await _dispatch_shared_api(
                request,
                share,
                AsyncMock(),
                "api/video-archiver/undeclared",
            )
        self.assertEqual(404, raised.exception.status_code)

    @requires_modules("video_archiver")
    async def test_core_dispatches_full_api_paths_as_served_by_router(self):
        # FastAPI captures `path` from `/s/{share_id}/api/{path:path}`, so it
        # keeps the leading `api/` segment. Dispatch must accept it, otherwise
        # every shared API/asset request ends in 404.
        request = make_request()
        share = SimpleNamespace(id="share-id", module_id="video_archiver")
        provider = SimpleNamespace(entities=AsyncMock(return_value=[{"id": "video-id"}]))

        with patch.object(sharing_router, "_provider", return_value=provider):
            response = await _dispatch_shared_api(
                request,
                share,
                AsyncMock(),
                "api/video-archiver/videos",
            )

        self.assertEqual(200, response.status_code)
        provider.entities.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
