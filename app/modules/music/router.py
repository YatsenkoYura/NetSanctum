"""
Music module router.
"""

import json
import logging
import re
import uuid

import anyio
import redis.asyncio as aioredis
from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import escape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.browser_client import revoke_browser_credentials
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import get_current_user
from app.core.storage import get_storage, stream_size_sha256
from app.core.task_dispatch import dispatch_tracked_async, is_terminal_task_payload
from app.core.templates import templates
from app.modules.music.models import Playlist, PlaylistSong, Song

redis_client = aioredis.Redis.from_url(get_settings().REDIS_URL, decode_responses=True)
from app.modules.music import uploads
from app.modules.music.schemas import DownloadRequest
from app.modules.music.security import validate_music_url
from app.modules.music.tasks import import_uploaded_audio_task, process_youtube_url_task
from app.modules.system.settings import service as settings_service


def _get_lang(request: Request) -> str:
    return request.cookies.get("lang") or "en"


def _t(key: str, lang: str = "en") -> str:
    from app.modules.music.i18n import TRANSLATIONS

    return TRANSLATIONS.get(lang, TRANSLATIONS["en"]).get(key, TRANSLATIONS["en"].get(key, key))


router = APIRouter(prefix="/music", tags=["music"])
TASK_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,128}$")
MUSIC_PACKAGE_PATTERN = re.compile(r"^(song|playlist)_([1-9][0-9]*)$")
logger = logging.getLogger(__name__)


def _playlist_songs_query(playlist_id: int):
    return (
        select(Song)
        .join(PlaylistSong)
        .where(PlaylistSong.playlist_id == playlist_id)
        .order_by(PlaylistSong.position.asc(), Song.id.asc())
    )


def _stored_audio_identity(path: str) -> tuple[int, str] | None:
    storage = get_storage()
    try:
        if not storage.file_exists(path):
            return None
        with storage.get_file_stream(path) as stream:
            return stream_size_sha256(stream)
    except Exception as exc:
        logger.warning("Could not read legacy song audio metadata for %s: %s", path, exc)
        return None


async def _backfill_song_audio_identity(song: Song) -> bool:
    if song.audio_file_size is not None and song.audio_sha256:
        return False
    identity = await anyio.to_thread.run_sync(_stored_audio_identity, song.audio_file_id)
    if identity is None:
        return False
    song.audio_file_size, song.audio_sha256 = identity
    return True


def _song_audio_resource(song: Song) -> dict:
    resource = {"url": f"/music/audio/{song.id}", "type": "binary"}
    if song.audio_file_size is not None and song.audio_sha256:
        resource["size"] = song.audio_file_size
        resource["sha256"] = song.audio_sha256
    return resource


def _delete_storage_file(storage, path: str) -> None:
    try:
        storage.delete_file(path)
    except Exception as exc:
        logger.warning("Could not delete orphaned song file %s: %s", path, exc)


async def _ensure_playlist_cover(db: AsyncSession, playlist: Playlist) -> bool:
    previous_path = playlist.cover_path
    if previous_path and await anyio.to_thread.run_sync(get_storage().file_exists, previous_path):
        return False
    await _regenerate_playlist_cover(db, playlist)
    return playlist.cover_path != previous_path


async def _regenerate_playlist_cover(db: AsyncSession, playlist: Playlist) -> None:
    from app.modules.music.covers import regenerate_playlist_cover
    from app.modules.music.models import PlaylistSong

    paths = (
        (
            await db.execute(
                select(Song.cover_file_id)
                .join(PlaylistSong)
                .where(PlaylistSong.playlist_id == playlist.id, Song.cover_file_id.isnot(None))
                .order_by(PlaylistSong.position, PlaylistSong.song_id)
                .limit(9)
            )
        )
        .scalars()
        .all()
    )
    playlist.cover_path = await anyio.to_thread.run_sync(regenerate_playlist_cover, playlist, paths)


def _music_package_scope(package_id: str | None) -> tuple[str | None, int | None]:
    if not package_id:
        return None, None
    match = MUSIC_PACKAGE_PATTERN.fullmatch(package_id)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid music package ID")
    return match.group(1), int(match.group(2))


@router.get("/api/playlists")
async def api_list_playlists(
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    package_id: str | None = None,
):
    """API: Return a list of all playlists with generated cover URLs."""
    from sqlalchemy.orm import selectinload

    from app.modules.music.models import PlaylistSong

    scope, item_id = _music_package_scope(package_id)
    if scope == "song":
        return []
    query = (
        select(Playlist)
        .options(
            selectinload(Playlist.playlist_songs).selectinload(PlaylistSong.song),
        )
        .order_by(Playlist.created_at.desc())
    )
    if scope == "playlist":
        query = query.where(Playlist.id == item_id)
    result = await db.execute(query)
    playlists = result.scalars().all()
    generated_covers = False
    for playlist in playlists:
        if not playlist.cover_path:
            await _regenerate_playlist_cover(db, playlist)
            generated_covers = True
    if generated_covers:
        await db.commit()

    out = []
    for p in playlists:
        out.append(
            {
                "id": p.id,
                "name": p.name,
                "source_url": p.source_url,
                "cover_url": f"/music/playlists/{p.id}/cover" if p.cover_path else None,
                "songs": [ps.song_id for ps in p.playlist_songs] if p.playlist_songs else [],
            }
        )
    return out


@router.put("/api/playlists/{playlist_id}/source")
async def set_playlist_source(
    playlist_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    body = await request.json()
    source_url = str(body.get("source_url") or "").strip()
    try:
        validate_music_url(source_url, resolve=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    playlist = await db.get(Playlist, playlist_id)
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    playlist.source_url = source_url
    await db.commit()
    return {"status": "saved", "playlist_id": playlist.id, "source_url": playlist.source_url}


@router.post("/api/playlists/{playlist_id}/sync")
async def sync_playlist_source(
    playlist_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """Additively refresh a source playlist, preserving all existing local membership."""
    playlist = await db.get(Playlist, playlist_id)
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")
    if not playlist.source_url:
        raise HTTPException(status_code=400, detail="Attach a playlist URL before synchronizing")
    task = await dispatch_tracked_async(
        process_youtube_url_task,
        redis_client,
        "music_dl",
        {
            "url": playlist.source_url,
            "title": playlist.name,
            "status": "Synchronizing playlist",
            "progress": "0%",
        },
        args=(playlist.source_url, True, None, None, playlist.id),
    )
    return {"status": "dispatched", "task_id": task.id, "playlist_id": playlist.id}


@router.get("/api/playlists/{playlist_id}/songs")
async def api_list_playlist_songs(
    playlist_id: int,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    package_id: str | None = None,
):
    """API: Return all songs in a specific playlist."""
    scope, item_id = _music_package_scope(package_id)
    if (scope != "playlist" and scope is not None) or (scope == "playlist" and item_id != playlist_id):
        raise HTTPException(status_code=404, detail="Playlist is not part of this package")
    result = await db.execute(_playlist_songs_query(playlist_id))
    songs = result.scalars().all()
    return [
        {
            "id": s.id,
            "title": s.title,
            "author": s.author,
            "original_artist": s.original_artist,
            "youtube_url": s.youtube_url,
            "audio_url": f"/music/audio/{s.id}",
            "cover_url": f"/music/cover/{s.id}" if s.cover_file_id else None,
            "cover_offset_x": s.cover_offset_x,
            "cover_offset_y": s.cover_offset_y,
        }
        for s in songs
    ]


@router.get("/api/songs")
async def api_list_songs(
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    package_id: str | None = None,
):
    """API: Return a list of all downloaded songs, optionally filtered by search."""
    from sqlalchemy import or_

    scope, item_id = _music_package_scope(package_id)
    query = select(Song).order_by(Song.created_at.desc())
    if scope == "song":
        query = query.where(Song.id == item_id)
    elif scope == "playlist":
        from app.modules.music.models import PlaylistSong

        query = query.join(PlaylistSong).where(PlaylistSong.playlist_id == item_id)
    if search:
        search_term = f"%{search}%"
        query = query.where(
            or_(
                Song.title.ilike(search_term),
                Song.author.ilike(search_term),
                Song.original_artist.ilike(search_term),
            )
        )
    result = await db.execute(query)
    songs = result.scalars().all()
    return [
        {
            "id": s.id,
            "title": s.title,
            "author": s.author,
            "original_artist": s.original_artist,
            "youtube_url": s.youtube_url,
            "audio_url": f"/music/audio/{s.id}",
            "cover_url": f"/music/cover/{s.id}" if s.cover_file_id else None,
            "cover_offset_x": s.cover_offset_x,
            "cover_offset_y": s.cover_offset_y,
        }
        for s in songs
    ]


@router.put("/api/songs/{song_id}/cover-position")
async def update_cover_position(
    song_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """API: Update the cover image crop position for a song."""
    body = await request.json()
    offset_x = float(body.get("offset_x", 50))
    offset_y = float(body.get("offset_y", 50))
    offset_x = max(0, min(100, offset_x))
    offset_y = max(0, min(100, offset_y))

    song = await db.get(Song, song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")
    song.cover_offset_x = offset_x
    song.cover_offset_y = offset_y
    await db.commit()
    return {"status": "ok", "offset_x": offset_x, "offset_y": offset_y}


@router.put("/api/songs/{song_id}")
async def update_song_metadata(
    song_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """API: Quick edit song title, author, or original_artist."""
    body = await request.json()
    song = await db.get(Song, song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")

    if "title" in body and body["title"].strip():
        song.title = body["title"].strip()
    if "author" in body:
        song.author = body["author"].strip() if body["author"] else None
    if "original_artist" in body:
        song.original_artist = body["original_artist"].strip() if body["original_artist"] else None

    await db.commit()
    return {
        "status": "ok",
        "id": song.id,
        "title": song.title,
        "author": song.author,
        "original_artist": song.original_artist,
    }


@router.post("/api/download")
async def api_download(
    req: DownloadRequest, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    """API: Trigger YouTube download via Celery."""
    try:
        validate_music_url(req.url, resolve=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if req.openai_api_key or req.openai_base_url:
        raise HTTPException(
            status_code=400,
            detail="Configure AI credentials in owner settings instead of sending them with a task",
        )
    if req.youtube_cookies:
        if req.youtube_cookies.strip().upper() == "CLEAR":
            await revoke_browser_credentials("youtube")
            setting = await settings_service.resolve_setting(db, key="youtube_cookies")
            if setting:
                await settings_service.delete_setting(db, setting.id)
                await db.commit()
            return {"status": "cleared", "url": req.url, "use_ai": req.use_ai}
        else:
            if (
                "# Netscape HTTP Cookie File" not in req.youtube_cookies
                and ".youtube.com" not in req.youtube_cookies
            ):
                raise HTTPException(status_code=400, detail="Invalid Cookie Format. Must be Netscape format.")

            await revoke_browser_credentials("youtube")
            await settings_service.upsert_setting(
                db,
                key="youtube_cookies",
                value=req.youtube_cookies,
                scope="global",
                value_type="string",
                is_secret=True,
            )
    await dispatch_tracked_async(
        process_youtube_url_task,
        redis_client,
        "music_dl",
        {"url": req.url, "title": "Resolving URL...", "status": "Queued", "progress": "0%"},
        args=(req.url, req.use_ai, None, None, req.playlist_id),
    )
    return {"status": "dispatched", "url": req.url, "use_ai": req.use_ai}


async def _accept_upload(file: UploadFile, playlist_id: int | None) -> dict:
    """Park one uploaded file in storage and queue its import; report a refusal instead of raising."""
    filename = uploads.display_name(file.filename) or "upload"
    try:
        try:
            extension = uploads.upload_extension(filename)
        except uploads.UploadRejectedError as exc:
            return {"filename": filename, "status_code": 415, "error": str(exc)}
        if file.size is not None and file.size > uploads.MAX_UPLOAD_BYTES:
            limit = uploads.MAX_UPLOAD_BYTES // (1024 * 1024)
            return {"filename": filename, "status_code": 413, "error": f"The file is larger than {limit} MiB"}
        if file.size == 0:
            return {"filename": filename, "status_code": 400, "error": "The file is empty"}

        storage = get_storage()
        incoming_path = f"{uploads.INCOMING_PREFIX}{uuid.uuid4().hex}{extension}"
        try:
            await anyio.to_thread.run_sync(storage.save_stream, file.file, incoming_path)
        except Exception as exc:
            logger.warning("Could not store uploaded music file %s: %s", filename, exc)
            await anyio.to_thread.run_sync(_delete_storage_file, storage, incoming_path)
            return {"filename": filename, "status_code": 500, "error": "Could not store the file"}
    finally:
        await file.close()

    try:
        task = await dispatch_tracked_async(
            import_uploaded_audio_task,
            redis_client,
            "music_convert",
            {
                "source_id": "upload",
                "title": filename,
                "status": "Queued",
                "state": "queued",
                "progress": "0%",
                "progress_percent": 0,
            },
            kwargs={"incoming_path": incoming_path, "filename": filename, "playlist_id": playlist_id},
        )
    except Exception:
        await anyio.to_thread.run_sync(_delete_storage_file, storage, incoming_path)
        raise
    return {"filename": filename, "task_id": task.id, "status_url": f"/music/api/conversions/{task.id}"}


async def _store_uploads(files: list[UploadFile], playlist_id: int | None, db: AsyncSession) -> list[dict]:
    if not files:
        raise HTTPException(status_code=400, detail="No file was uploaded")
    if len(files) > uploads.MAX_UPLOAD_FILES:
        raise HTTPException(
            status_code=400, detail=f"Upload at most {uploads.MAX_UPLOAD_FILES} files at a time"
        )
    if playlist_id is not None and await db.get(Playlist, playlist_id) is None:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return [await _accept_upload(file, playlist_id) for file in files]


@router.post("/api/upload")
async def api_upload(
    files: list[UploadFile] = File(...),
    playlist_id: int | None = Form(None),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """API: Import audio files from the owner's device into the library."""
    results = await _store_uploads(files, playlist_id, db)
    if not any("task_id" in result for result in results):
        raise HTTPException(status_code=results[0]["status_code"], detail=results[0]["error"])
    return {
        "status": "dispatched",
        "uploads": [
            {key: value for key, value in result.items() if key != "status_code"} for result in results
        ],
    }


@router.get("", response_class=RedirectResponse, include_in_schema=False)
async def redirect_to_music():
    return RedirectResponse(url="/music/dashboard", status_code=303)


@router.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
async def music_dashboard(
    request: Request,
    user=Depends(get_current_user),
    lang: str = Depends(_get_lang),
):
    """Render the full Music dashboard with tabs."""
    package_id = request.query_params.get("package_id")
    package_scope, _ = _music_package_scope(package_id)
    return templates.TemplateResponse(
        request,
        "music.html",
        {
            "user": user,
            "lang": lang,
            "package_id": package_id,
            "package_mode": bool(package_id),
            "package_scope": package_scope,
        },
    )


@router.get("/ui/player", response_class=HTMLResponse, include_in_schema=False)
async def music_player_ui(
    request: Request,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    lang: str = Depends(_get_lang),
):
    """HTMX partial: list of all downloaded songs."""
    # Template uses only what is in the API!
    package_id = request.query_params.get("package_id")
    package_scope, _ = _music_package_scope(package_id)
    songs = await api_list_songs(search=search, db=db, user=user, package_id=package_id)
    return templates.TemplateResponse(
        request,
        "player.html",
        {
            "songs": songs,
            "lang": lang,
            "search": search or "",
            "music_upload_extensions": ",".join(sorted(uploads.UPLOAD_EXTENSIONS)),
            "package_mode": bool(package_id),
            "package_scope": package_scope,
        },
    )


@router.delete("/ui/songs/{song_id}", response_class=HTMLResponse, include_in_schema=False)
async def delete_song_ui(song_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    song = await db.get(Song, song_id)
    if song:
        audio_file_id = song.audio_file_id
        cover_file_id = song.cover_file_id
        playlist_ids = (
            (await db.execute(select(PlaylistSong.playlist_id).where(PlaylistSong.song_id == song_id)))
            .scalars()
            .all()
        )
        await db.delete(song)
        await db.flush()
        for playlist_id in playlist_ids:
            playlist = await db.get(Playlist, playlist_id)
            if playlist:
                await _regenerate_playlist_cover(db, playlist)
        await db.commit()
        storage = get_storage()
        for column, path in (
            (Song.audio_file_id, audio_file_id),
            (Song.cover_file_id, cover_file_id),
        ):
            if not path:
                continue
            remaining = await db.scalar(select(Song.id).where(column == path).limit(1))
            if remaining is None:
                await anyio.to_thread.run_sync(_delete_storage_file, storage, path)
    return ""


@router.delete(
    "/ui/playlists/{playlist_id}/songs/{song_id}", response_class=HTMLResponse, include_in_schema=False
)
async def remove_song_from_playlist_ui(
    playlist_id: int, song_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    from sqlalchemy import select

    from app.modules.music.models import PlaylistSong

    result = await db.execute(
        select(PlaylistSong).where(PlaylistSong.playlist_id == playlist_id, PlaylistSong.song_id == song_id)
    )
    ps = result.scalar_one_or_none()
    if ps:
        await db.delete(ps)
        playlist = await db.get(Playlist, playlist_id)
        if playlist:
            await db.flush()
            await _regenerate_playlist_cover(db, playlist)
        await db.commit()
    return ""


@router.delete("/ui/playlists/{playlist_id}", response_class=HTMLResponse, include_in_schema=False)
async def delete_playlist_ui(
    playlist_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    playlist = await db.get(Playlist, playlist_id)
    if playlist:
        from app.core.storage import get_storage

        if playlist.cover_path:
            await anyio.to_thread.run_sync(get_storage().delete_file, playlist.cover_path)
        await db.delete(playlist)
        await db.commit()
    return ""


@router.post("/api/playlists", response_class=HTMLResponse, include_in_schema=False)
async def create_playlist_api(
    name: str = Form(...), db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    from app.modules.music.models import Playlist

    playlist = Playlist(name=name)
    db.add(playlist)
    await db.commit()
    # Now we need to return the updated playlists list. We can just return empty and let HTMX hx-get refresh,
    # but wait, the form has hx-get along with hx-post? No, hx-post replaces the area, so we should return the updated list.
    await api_list_playlists(db, user)

    # We can just redirect to the get UI endpoint, or we can use HX-Trigger to trigger a reload.
    response = HTMLResponse("")
    response.headers["HX-Trigger"] = "reloadPlaylists"
    return response


@router.get("/ui/playlists", response_class=HTMLResponse, include_in_schema=False)
async def music_playlists_ui(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    lang: str = Depends(_get_lang),
):
    """HTMX partial: playlists management and download form."""
    # Template uses only what is in the API!
    package_id = request.query_params.get("package_id")
    _music_package_scope(package_id)
    playlists = await api_list_playlists(db, user, package_id)
    return templates.TemplateResponse(
        request,
        "playlists.html",
        {
            "playlists": playlists,
            "lang": lang,
            "package_id": package_id,
            "package_mode": bool(package_id),
        },
    )


@router.get("/ui/playlists/{playlist_id}", response_class=HTMLResponse, include_in_schema=False)
async def music_playlist_detail_ui(
    playlist_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    lang: str = Depends(_get_lang),
):
    """HTMX partial: AIMP-style tracklist for a specific playlist."""
    playlist = await db.get(Playlist, playlist_id)
    if not playlist:
        raise HTTPException(status_code=404)
    package_id = request.query_params.get("package_id")
    songs = await api_list_playlist_songs(playlist_id, db, user, package_id)
    return templates.TemplateResponse(
        request,
        "playlist_detail.html",
        {
            "playlist": playlist,
            "songs": songs,
            "lang": lang,
            "package_id": package_id,
            "package_mode": bool(package_id),
        },
    )


@router.get("/ui/playlists/{playlist_id}/library", response_class=HTMLResponse, include_in_schema=False)
async def get_playlist_library_ui(
    playlist_id: int,
    request: Request,
    search: str | None = None,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    from sqlalchemy import select

    from app.modules.music.models import PlaylistSong, Song

    lang = _get_lang(request)

    stmt = select(Song)
    if search:
        stmt = stmt.where(Song.title.ilike(f"%{search}%") | Song.author.ilike(f"%{search}%"))
    stmt = stmt.order_by(Song.title)

    res = await db.execute(stmt)
    songs = res.scalars().all()

    in_playlist_stmt = select(PlaylistSong.song_id).where(PlaylistSong.playlist_id == playlist_id)
    in_playlist_res = await db.execute(in_playlist_stmt)
    in_playlist_ids = set(in_playlist_res.scalars().all())

    escaped_search = escape(search or "")
    escaped_placeholder = escape(_t("search_library_placeholder", lang))
    html = f"""
    <div class="mb-4">
        <input type="text" name="search" value="{escaped_search}"
               placeholder="{escaped_placeholder}"
               hx-get="/music/ui/playlists/{playlist_id}/library"
               hx-trigger="keyup changed delay:200ms"
               hx-target="#playlist-library-sidebar"
               class="w-full bg-black border border-zinc-800 rounded-none px-3 py-1.5 text-xs font-mono text-zinc-100 placeholder-zinc-700 focus:border-teal-400 focus:outline-none transition-colors">
    </div>
    <div class="space-y-2 overflow-y-auto max-h-[400px] pr-2">
    """
    if not songs:
        html += f'<div class="text-xs font-mono text-zinc-600 text-center py-4">{escape(_t("no_songs_in_library", lang))}</div>'
    for song in songs:
        is_added = song.id in in_playlist_ids
        btn = (
            f'<span class="text-ui-10 font-mono text-zinc-500 bg-zinc-900 border border-zinc-800 px-2 py-0.5">{escape(_t("in_list", lang))}</span>'
            if is_added
            else f"""
        <button hx-post="/music/ui/playlists/{playlist_id}/songs/{song.id}"
                hx-target="this"
                hx-swap="outerHTML"
                class="text-ui-10 font-mono text-emerald-400 border border-emerald-500/30 bg-emerald-950/20 px-2 py-0.5 hover:bg-emerald-500 hover:text-black transition-all">
            {escape(_t("add", lang))}
        </button>
        """
        )

        cover_html = ""
        cover_url = f"/music/cover/{song.id}" if song.cover_file_id else None
        if cover_url:
            cover_html = (
                f'<img src="{cover_url}" class="w-6 h-6 object-cover rounded-sm border border-zinc-800">'
            )
        else:
            cover_html = """
            <div class="w-6 h-6 rounded-sm bg-zinc-900 border border-zinc-800 flex items-center justify-center">
                <svg class="w-3 h-3 text-zinc-700" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 19V6l12-3v13M9 19c0 1.105-1.343 2-3 2s-3-.895-3-2 1.343-2 3-2 3 .895 3 2zm12-3c0 1.105-1.343 2-3 2s-3-.895-3-2 1.343-2 3-2 3 .895 3 2zM9 10l12-3"></path></svg>
            </div>
            """

        escaped_title = escape(song.title)
        escaped_author = escape(song.author or "Unknown")
        html += f"""
        <div class="flex items-center gap-3 p-2 bg-zinc-950/40 border border-zinc-900/60 hover:border-zinc-800">
            {cover_html}
            <div class="flex-1 min-w-0">
                <div class="text-xs font-semibold text-zinc-200 truncate" title="{escaped_title}">{escaped_title}</div>
                <div class="text-ui-10 text-zinc-500 truncate">{escaped_author}</div>
            </div>
            <div class="flex-shrink-0">
                {btn}
            </div>
        </div>
        """
    html += "</div>"
    return HTMLResponse(html)


@router.post(
    "/ui/playlists/{playlist_id}/songs/{song_id}", response_class=HTMLResponse, include_in_schema=False
)
async def add_song_to_playlist_ui(
    playlist_id: int,
    song_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    from sqlalchemy import func, select

    from app.modules.music.models import PlaylistSong

    lang = _get_lang(request)

    exists_stmt = select(PlaylistSong).where(
        PlaylistSong.playlist_id == playlist_id, PlaylistSong.song_id == song_id
    )
    exists_res = await db.execute(exists_stmt)
    if exists_res.scalar_one_or_none():
        return HTMLResponse(
            f'<span class="text-zinc-500 font-mono text-ui-10">{escape(_t("in_list", lang))}</span>'
        )

    pos_stmt = select(func.coalesce(func.max(PlaylistSong.position), -1)).where(
        PlaylistSong.playlist_id == playlist_id
    )
    pos_res = await db.execute(pos_stmt)
    max_pos = pos_res.scalar()
    if max_pos is None:
        max_pos = -1

    ps = PlaylistSong(playlist_id=playlist_id, song_id=song_id, position=max_pos + 1)
    db.add(ps)
    playlist = await db.get(Playlist, playlist_id)
    if playlist:
        await db.flush()
        await _regenerate_playlist_cover(db, playlist)
    await db.commit()

    response = HTMLResponse(
        f'<span class="text-emerald-400 font-bold font-mono text-ui-10">{escape(_t("added", lang))}</span>'
    )
    response.headers["HX-Trigger"] = "reloadPlaylistDetail"
    return response


@router.post("/ui/download", response_class=HTMLResponse, include_in_schema=False)
async def start_download(
    request: Request,
    url: str = Form(...),
    use_ai: bool = Form(False),
    openai_api_key: str | None = Form(None),
    openai_base_url: str | None = Form(None),
    youtube_cookies: str | None = Form(None),
    playlist_id: int | None = Form(None),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
    lang: str = Depends(_get_lang),
):
    """HTMX endpoint to trigger YouTube download via Celery."""
    if not url:
        return HTMLResponse(
            '<div class="text-red-500 font-mono text-xs border border-red-500 p-2">URL required.</div>'
        )

    # Template uses only what is in the API!
    req_model = DownloadRequest(
        url=url,
        use_ai=use_ai,
        openai_api_key=openai_api_key or None,
        openai_base_url=openai_base_url or None,
        youtube_cookies=youtube_cookies or None,
        playlist_id=playlist_id,
    )
    try:
        await api_download(req_model, db, user)
    except HTTPException as e:
        return HTMLResponse(
            f'<div class="text-red-500 font-mono text-xs border border-red-500 p-2">{escape(e.detail)}</div>'
        )

    success_msg = "Download task dispatched!" if lang == "en" else "Задача скачивания запущена!"

    html = f"""
    <div class="border border-emerald-500 bg-emerald-950/20 p-3 rounded-none mb-4">
        <span class="text-emerald-500 text-xs font-mono font-bold uppercase">{success_msg}</span>
    </div>
    """
    return HTMLResponse(html)


def _upload_row(task_id: str | None, title: str, payload: dict | None, error: str | None = None) -> str:
    """One line of upload feedback; it polls its own status until the import ends."""
    if error is not None:
        state, status, progress = "failed", error, ""
    elif payload is None:
        state, status, progress = "failed", "Status is no longer available", ""
    else:
        state = "completed" if str(payload.get("state")) == "completed" else "running"
        if is_terminal_task_payload(payload) and state != "completed":
            state = "failed"
        status = str(payload.get("status") or "")
        progress = str(payload.get("progress") or "") if state == "running" else ""
        title = str(payload.get("title") or title)
    colour = {"completed": "text-emerald-400", "failed": "text-red-500"}.get(state, "text-zinc-500")
    poll = (
        f' hx-get="/music/ui/conversions/{escape(task_id)}" hx-trigger="every 2s" hx-swap="outerHTML"'
        if state == "running" and task_id
        else ""
    )
    return f"""
    <div class="border border-zinc-800 bg-zinc-950 p-2 flex flex-col gap-1"{poll}>
        <span class="text-ui-10 font-mono text-zinc-200 truncate" title="{escape(title)}">{escape(title)}</span>
        <div class="flex justify-between items-center gap-2 text-ui-9 font-mono {colour}">
            <span class="truncate" title="{escape(status)}">{escape(status)}</span>
            <span>{escape(progress)}</span>
        </div>
    </div>
    """


@router.post("/ui/upload", response_class=HTMLResponse, include_in_schema=False)
async def upload_ui(
    files: list[UploadFile] = File(...),
    playlist_id: int | None = Form(None),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user),
):
    """HTMX endpoint: queue uploaded files and show a self-polling row for each."""
    try:
        results = await _store_uploads(files, playlist_id, db)
    except HTTPException as exc:
        return HTMLResponse(
            f'<div class="text-red-500 font-mono text-xs border border-red-500 p-2">{escape(exc.detail)}</div>'
        )
    rows = []
    for result in results:
        if "task_id" in result:
            payload = {"title": result["filename"], "status": "Queued", "state": "queued", "progress": "0%"}
            rows.append(_upload_row(result["task_id"], result["filename"], payload))
        else:
            rows.append(_upload_row(None, result["filename"], None, error=result["error"]))
    return HTMLResponse('<div class="space-y-2">' + "".join(rows) + "</div>")


@router.get("/ui/conversions/{task_id}", response_class=HTMLResponse, include_in_schema=False)
async def conversion_status_ui(task_id: str, user=Depends(get_current_user)):
    """HTMX partial: the current state of one upload; a finished import reloads the song grid."""
    if not TASK_ID_PATTERN.fullmatch(task_id):
        raise HTTPException(status_code=404, detail="Conversion task not found")
    raw = await redis_client.get(f"music_convert:{task_id}")
    try:
        payload = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        payload = None
    response = HTMLResponse(_upload_row(task_id, "Upload", payload))
    if payload and str(payload.get("state")) == "completed":
        response.headers["HX-Trigger"] = "reloadSongLibrary"
    return response


@router.get("/ui/downloads_active", response_class=HTMLResponse, include_in_schema=False)
async def active_downloads_ui(request: Request, user=Depends(get_current_user)):
    """HTMX endpoint to poll active downloads."""
    keys = []
    for pattern in ("music_dl:*", "music_convert:*"):
        keys.extend([key async for key in redis_client.scan_iter(match=pattern, count=100)])
    downloads = []
    for k in keys:
        data = await redis_client.get(k)
        if data:
            payload = json.loads(data)
            if not is_terminal_task_payload(payload):
                downloads.append(payload)

    if not downloads:
        return HTMLResponse('<div class="text-xs font-mono text-zinc-600">No active downloads</div>')

    html = '<div class="space-y-2">'
    for d in downloads:
        title = escape(d.get("title") or "")
        task_id = escape(d.get("task_id") or "")
        status = escape(d.get("status") or "")
        progress = escape(d.get("progress") or "")
        html += f'''
        <div class="border border-zinc-800 bg-zinc-950 p-2 flex flex-col gap-1">
            <div class="flex justify-between items-center">
                <span class="text-ui-10 font-mono text-emerald-400 truncate max-w-[200px]" title="{title}">{title}</span>
                <button hx-delete="/music/ui/downloads/{task_id}" hx-swap="outerHTML" class="text-red-500 hover:text-red-400 font-bold ml-2">❌</button>
            </div>
            <div class="flex justify-between items-center text-ui-9 font-mono text-zinc-500">
                <span>{status}</span>
                <span>{progress}</span>
            </div>
        </div>
        '''
    html += "</div>"
    return HTMLResponse(html)


@router.delete("/ui/downloads/all", response_class=HTMLResponse, include_in_schema=False)
async def cancel_all_downloads_ui(request: Request, user=Depends(get_current_user)):
    """HTMX endpoint to cancel all active downloads."""
    from app.core.scheduler import celery_app

    keys = []
    for pattern in ("music_dl:*", "music_convert:*"):
        keys.extend([key async for key in redis_client.scan_iter(match=pattern, count=100)])
    for k in keys:
        data = await redis_client.get(k)
        if data:
            parsed = json.loads(data)
            if is_terminal_task_payload(parsed):
                continue
            task_id = parsed.get("task_id")
            if task_id:
                celery_app.control.revoke(task_id, terminate=True)
        await redis_client.delete(k)
    return HTMLResponse('<div class="text-xs font-mono text-zinc-600">No active downloads</div>')


@router.delete("/ui/downloads/{task_id}", response_class=HTMLResponse, include_in_schema=False)
async def cancel_download_ui(task_id: str, request: Request, user=Depends(get_current_user)):
    """HTMX endpoint to cancel an active download."""
    from app.core.scheduler import celery_app

    celery_app.control.revoke(task_id, terminate=True)
    await redis_client.delete(f"music_dl:{task_id}")
    await redis_client.delete(f"music_convert:{task_id}")
    return HTMLResponse("")


@router.get("/api/conversions/{task_id}")
async def get_conversion_status(task_id: str, user=Depends(get_current_user)):
    """Return persisted progress and the resulting Music audio URL."""
    if not TASK_ID_PATTERN.fullmatch(task_id):
        raise HTTPException(status_code=404, detail="Conversion task not found")
    raw = await redis_client.get(f"music_convert:{task_id}")
    if not raw:
        raise HTTPException(status_code=404, detail="Conversion task not found")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=500, detail="Conversion status is unavailable") from exc


@router.get("/api/songs/{song_id}/sync-manifest")
async def get_song_sync_manifest(
    song_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user), hybrid: bool = True
):
    """API: Generates a NetOutpost sync manifest for a specific song."""
    song = await db.get(Song, song_id)
    if not song:
        raise HTTPException(status_code=404, detail="Song not found")

    pkg_id = f"song_{song_id}"
    identity_changed = await _backfill_song_audio_identity(song)
    resources = [
        {"url": "/static/tailwind.css", "type": "css"},
        {"url": "/static/htmx.min.js", "type": "js"},
        {"url": f"/music/dashboard?package_id={pkg_id}", "type": "html"},
        {"url": f"/music/ui/player?package_id={pkg_id}", "type": "html"},
        {"url": f"/music/api/songs?package_id={pkg_id}", "type": "json"},
        _song_audio_resource(song),
    ]
    if song.cover_file_id:
        resources.append({"url": f"/music/cover/{song_id}", "type": "image"})
    if identity_changed:
        await db.commit()

    title_str = f"Song: {song.title}" + (f" - {song.author}" if song.author else "")
    from app.core.packages_router import make_package_manifest

    manifest = make_package_manifest(
        module_id="music",
        package_id=pkg_id,
        package_title=title_str,
        root_url=f"/music/dashboard?package_id={pkg_id}",
        resources=resources,
    )
    if hybrid:
        from app.core.packages_router import make_hybrid_manifest

        return make_hybrid_manifest(pkg_id, manifest)
    return manifest


@router.get("/api/playlists/{playlist_id}/sync-manifest")
async def get_playlist_sync_manifest(
    playlist_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user), hybrid: bool = True
):
    """API: Generates a NetOutpost sync manifest for an entire playlist."""
    playlist = await db.get(Playlist, playlist_id)
    if not playlist:
        raise HTTPException(status_code=404, detail="Playlist not found")

    cover_changed = await _ensure_playlist_cover(db, playlist)
    result = await db.execute(_playlist_songs_query(playlist_id))
    songs = result.scalars().all()

    identity_changed = False
    for song in songs:
        identity_changed = await _backfill_song_audio_identity(song) or identity_changed
    if cover_changed or identity_changed:
        await db.commit()

    pkg_id = f"playlist_{playlist_id}"
    resources = [
        {"url": "/static/tailwind.css", "type": "css"},
        {"url": "/static/htmx.min.js", "type": "js"},
        {"url": f"/music/dashboard?package_id={pkg_id}", "type": "html"},
        {"url": f"/music/ui/player?package_id={pkg_id}", "type": "html"},
        {"url": f"/music/ui/playlists/{playlist_id}?package_id={pkg_id}", "type": "html"},
        {"url": f"/music/ui/playlists?package_id={pkg_id}", "type": "html"},
        {"url": f"/music/api/playlists?package_id={pkg_id}", "type": "json"},
        {"url": f"/music/api/playlists/{playlist_id}/songs?package_id={pkg_id}", "type": "json"},
    ]
    if playlist.cover_path:
        resources.append({"url": f"/music/playlists/{playlist_id}/cover", "type": "image"})
    for song in songs:
        resources.append(_song_audio_resource(song))
        if song.cover_file_id:
            resources.append({"url": f"/music/cover/{song.id}", "type": "image"})

    playlist_title = f"Music Playlist: {playlist.name}"
    from app.core.packages_router import make_package_manifest

    manifest = make_package_manifest(
        module_id="music",
        package_id=pkg_id,
        package_title=playlist_title,
        root_url=f"/music/dashboard?package_id={pkg_id}",
        resources=resources,
    )
    if hybrid:
        from app.core.packages_router import make_hybrid_manifest

        return make_hybrid_manifest(pkg_id, manifest)
    return manifest


# ── Shared Media Endpoints ───────────────────────────────


@router.get("/audio/{song_id}")
async def get_audio(
    request: Request, song_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    """Stream audio file from storage (supports cookie and bearer token)."""
    song = await db.get(Song, song_id)
    if not song or not song.audio_file_id:
        raise HTTPException(status_code=404, detail="Audio not found")

    from app.core.responses import serve_media_stream

    return await serve_media_stream(request, song.audio_file_id)


@router.get("/cover/{song_id}")
async def get_cover(song_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)):
    """Serve cover image from storage."""
    song = await db.get(Song, song_id)
    if not song or not song.cover_file_id:
        raise HTTPException(status_code=404, detail="Cover not found")

    from app.core.responses import serve_storage_file_chunked

    return await serve_storage_file_chunked(song.cover_file_id)


@router.get("/playlists/{playlist_id}/cover")
async def get_playlist_cover(
    playlist_id: int, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    """Serve the generated playlist cover from storage."""
    playlist = await db.get(Playlist, playlist_id)
    if not playlist or not playlist.cover_path:
        raise HTTPException(status_code=404, detail="Playlist cover not found")

    from app.core.responses import serve_storage_file_chunked

    return await serve_storage_file_chunked(playlist.cover_path)
