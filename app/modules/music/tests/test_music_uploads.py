import asyncio
import io
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import UploadFile

from app.modules.music import router, tasks, uploads
from app.modules.music.models import Playlist, PlaylistSong, Song


class MemoryStorage:
    def __init__(self, files=None):
        self.files = dict(files or {})
        self.deleted = []

    def file_exists(self, path):
        return path in self.files

    def get_file_stream(self, path):
        if path not in self.files:
            raise FileNotFoundError(path)
        return io.BytesIO(self.files[path])

    def save_file(self, data, path):
        self.files[path] = bytes(data)
        return path

    def save_stream(self, stream, path):
        return self.save_file(stream.read(), path)

    def save_file_from_path(self, source_path, path):
        return self.save_file(Path(source_path).read_bytes(), path)

    def delete_file(self, path):
        self.deleted.append(path)
        return self.files.pop(path, None) is not None


def probe(*streams, tags=None):
    return {"format": {"tags": tags or {}, "duration": "3.5"}, "streams": list(streams)}


def audio(codec, tags=None):
    return {"index": 0, "codec_type": "audio", "codec_name": codec, "tags": tags or {}}


def picture(index=1, attached=True):
    return {
        "index": index,
        "codec_type": "video",
        "codec_name": "mjpeg",
        "disposition": {"attached_pic": int(attached)},
    }


class UploadInspectionTests(unittest.TestCase):
    def test_extension_is_taken_from_the_last_path_segment_and_checked(self):
        self.assertEqual("track.FLAC", uploads.display_name("C:\\Music\\track.FLAC"))
        self.assertEqual(".flac", uploads.upload_extension("C:\\Music\\track.FLAC"))
        self.assertEqual(".mp4", uploads.upload_extension("../clip.mp4"))
        for name in ("setup.exe", "notes", "", None, "cover.jpg"):
            with self.subTest(name=name), self.assertRaises(uploads.UploadRejectedError):
                uploads.upload_extension(name)

    def test_only_a_browser_codec_in_its_own_container_is_stored_as_it_is(self):
        self.assertTrue(uploads.plays_in_browser(".mp3", probe(audio("mp3"), picture())))
        self.assertTrue(uploads.plays_in_browser(".ogg", probe(audio("opus"))))
        self.assertTrue(uploads.plays_in_browser(".wav", probe(audio("pcm_s16le"))))
        self.assertFalse(uploads.plays_in_browser(".m4a", probe(audio("alac"))))
        self.assertFalse(uploads.plays_in_browser(".wma", probe(audio("wmav2"))))
        self.assertFalse(uploads.plays_in_browser(".m4a", probe(audio("aac"), picture(attached=False))))
        with self.assertRaises(uploads.UploadRejectedError):
            uploads.plays_in_browser(".mp3", probe(picture(0)))

    def test_cover_stream_is_the_attached_picture_only(self):
        self.assertEqual(1, uploads.cover_stream_index(probe(audio("mp3"), picture(1))))
        self.assertIsNone(uploads.cover_stream_index(probe(audio("aac"), picture(1, attached=False))))

    def test_metadata_comes_from_tags_then_the_file_name(self):
        tagged = probe(audio("vorbis", {"TITLE": "Stream Title", "ARTIST": "Stream Artist"}))
        self.assertEqual(("Stream Title", "Stream Artist"), uploads.song_metadata(tagged, "x.ogg"))

        container = probe(audio("mp3"), tags={"title": "Song", "album_artist": "Band"})
        self.assertEqual(("Song", "Band"), uploads.song_metadata(container, "x.mp3"))

        self.assertEqual(
            ("Title", "Artist"), uploads.song_metadata(probe(audio("mp3")), "Artist - Title.mp3")
        )
        self.assertEqual(("track", "Unknown"), uploads.song_metadata(probe(audio("mp3")), "track.mp3"))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs FFmpeg")
class UploadImportTaskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        engine = create_engine(f"sqlite:///{self.temp / 'music.db'}")
        self.addCleanup(engine.dispose)
        for model in (Song, Playlist, PlaylistSong):
            model.__table__.create(engine)
        self.Session = sessionmaker(bind=engine, expire_on_commit=False)
        self.storage = MemoryStorage()
        self.statuses = []

        def workdir(prefix):
            path = Path(tempfile.mkdtemp(prefix=prefix, dir=self.temp))
            return path

        def record(task_id, **payload):
            self.statuses.append(payload)

        for patcher in (
            patch.object(tasks, "SyncSessionLocal", self.Session),
            patch.object(tasks, "get_storage", return_value=self.storage),
            patch("app.modules.music.covers.get_storage", return_value=self.storage),
            patch("app.core.staging.staging_workdir", side_effect=workdir),
            patch.object(tasks, "_set_conversion_status", side_effect=record),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def media(self, name, *args):
        path = self.temp / name
        subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", *args, str(path)],
            check=True,
        )
        return path

    def run_import(self, source, filename, playlist_id=None, task_id="task-1"):
        incoming = f"music/incoming/{task_id}{source.suffix}"
        self.storage.files[incoming] = source.read_bytes()
        result = tasks.import_uploaded_audio_task.apply(
            kwargs={"incoming_path": incoming, "filename": filename, "playlist_id": playlist_id},
            task_id=task_id,
        ).get()
        self.assertNotIn(incoming, self.storage.files)
        return result

    def test_mp3_is_kept_with_its_tags_and_embedded_cover(self):
        cover = self.media("cover.png", "-f", "lavfi", "-i", "color=c=red:s=32x32", "-frames:v", "1")
        source = self.media(
            "tagged.mp3",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-i", str(cover),
            "-map", "0:a", "-map", "1:v", "-c:a", "libmp3lame", "-c:v", "png",
            "-disposition:v", "attached_pic",
            "-metadata", "title=Tagged Song", "-metadata", "artist=Tagged Artist",
        )  # fmt: skip
        with self.Session() as session:
            playlist = Playlist(name="Uploads")
            session.add(playlist)
            session.commit()
            playlist_id = playlist.id

        self.run_import(source, "whatever.mp3", playlist_id=playlist_id)

        with self.Session() as session:
            song = session.scalar(select(Song))
            self.assertEqual(("Tagged Song", "Tagged Artist"), (song.title, song.author))
            self.assertEqual("music/audio/upload-task-1.mp3", song.audio_file_id)
            self.assertEqual(source.read_bytes(), self.storage.files[song.audio_file_id])
            self.assertEqual("music/covers/upload-task-1.jpg", song.cover_file_id)
            self.assertIn(song.cover_file_id, self.storage.files)
            self.assertIsNone(song.youtube_url)
            link = session.scalar(select(PlaylistSong))
            self.assertEqual((playlist_id, song.id, 0), (link.playlist_id, link.song_id, link.position))
            self.assertIsNotNone(session.get(Playlist, playlist_id).cover_path)
        self.assertEqual("completed", self.statuses[-1]["state"])

    def test_other_formats_are_converted_to_mp3_and_duplicates_are_not_stored_twice(self):
        source = self.media(
            "clip.mkv",
            "-f", "lavfi", "-i", "sine=frequency=220:duration=1",
            "-f", "lavfi", "-i", "color=c=blue:s=64x64:d=1",
            "-c:a", "flac", "-c:v", "mpeg4", "-shortest",
        )  # fmt: skip
        self.run_import(source, "Some Band - Live Take.mkv")

        with self.Session() as session:
            song = session.scalar(select(Song))
            self.assertEqual(("Live Take", "Some Band"), (song.title, song.author))
            self.assertTrue(song.audio_file_id.endswith(".mp3"))
            self.assertIsNone(song.cover_file_id)
            stored = self.storage.files[song.audio_file_id]

        kept = self.media(
            "kept.mp3", "-f", "lavfi", "-i", "sine=frequency=330:duration=1", "-c:a", "libmp3lame"
        )
        self.run_import(kept, "kept.mp3", task_id="task-2")
        self.run_import(kept, "kept again.mp3", task_id="task-3")
        with self.Session() as session:
            self.assertEqual(2, len(session.scalars(select(Song)).all()))
        self.assertEqual("Already available", self.statuses[-1]["status"])
        self.assertNotIn("music/audio/upload-task-3.mp3", self.storage.files)
        self.assertTrue(stored)

    def test_a_file_without_audio_fails_and_leaves_nothing_behind(self):
        source = self.media("silent.mp4", "-f", "lavfi", "-i", "color=c=green:s=64x64:d=1", "-c:v", "mpeg4")
        result = self.run_import(source, "silent.mp4")

        self.assertIn("no audio track", result)
        self.assertEqual("failed", self.statuses[-1]["state"])
        self.assertEqual([], [path for path in self.storage.files if path.startswith("music/audio/")])
        with self.Session() as session:
            self.assertIsNone(session.scalar(select(Song)))

    def test_paths_outside_the_incoming_folder_are_refused(self):
        self.storage.files["music/audio/1.mp3"] = b"keep"
        tasks.import_uploaded_audio_task.apply(
            kwargs={"incoming_path": "music/audio/1.mp3", "filename": "x.mp3"}, task_id="task-x"
        ).get()

        self.assertEqual(b"keep", self.storage.files["music/audio/1.mp3"])
        self.assertEqual("failed", self.statuses[-1]["state"])


class UploadEndpointTests(unittest.TestCase):
    def upload(self, name, content):
        return UploadFile(io.BytesIO(content), size=len(content), filename=name)

    def test_accepted_files_are_parked_and_queued_and_refusals_are_reported(self):
        storage = MemoryStorage()
        dispatch = AsyncMock(return_value=SimpleNamespace(id="abc"))
        db = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(id=4)))
        files = [
            self.upload("dir/song.mp3", b"audio"),
            self.upload("virus.exe", b"MZ"),
            self.upload("e.mp3", b""),
        ]

        with (
            patch.object(router, "get_storage", return_value=storage),
            patch.object(router, "dispatch_tracked_async", dispatch),
        ):
            result = asyncio.run(router.api_upload(files=files, playlist_id=4, db=db, user=None))

        accepted, refused, empty = result["uploads"]
        self.assertEqual(
            {"filename": "song.mp3", "task_id": "abc", "status_url": "/music/api/conversions/abc"}, accepted
        )
        self.assertIn("Unsupported file type", refused["error"])
        self.assertEqual("The file is empty", empty["error"])
        [(incoming, content)] = storage.files.items()
        self.assertTrue(incoming.startswith("music/incoming/") and incoming.endswith(".mp3"))
        self.assertEqual(b"audio", content)
        kwargs = dispatch.await_args.kwargs["kwargs"]
        self.assertEqual({"incoming_path": incoming, "filename": "song.mp3", "playlist_id": 4}, kwargs)
        self.assertEqual("music_convert", dispatch.await_args.args[2])

    def test_nothing_accepted_is_an_error_and_a_failed_dispatch_removes_the_file(self):
        storage = MemoryStorage()
        db = SimpleNamespace(get=AsyncMock(return_value=None))
        with self.assertRaises(router.HTTPException) as refused:
            asyncio.run(
                router.api_upload(files=[self.upload("a.txt", b"x")], playlist_id=None, db=db, user=None)
            )
        self.assertEqual(415, refused.exception.status_code)

        with self.assertRaises(router.HTTPException) as missing:
            asyncio.run(
                router.api_upload(files=[self.upload("a.mp3", b"x")], playlist_id=9, db=db, user=None)
            )
        self.assertEqual(404, missing.exception.status_code)

        with (
            patch.object(router, "get_storage", return_value=storage),
            patch.object(
                router, "dispatch_tracked_async", AsyncMock(side_effect=RuntimeError("broker down"))
            ),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(
                router.api_upload(files=[self.upload("a.mp3", b"x")], playlist_id=None, db=db, user=None)
            )
        self.assertEqual({}, storage.files)

    def test_status_row_polls_while_running_and_reloads_the_grid_when_done(self):
        running = router._upload_row(
            "t1", "a.mp3", {"state": "running", "status": "Converting", "progress": "40%"}
        )
        self.assertIn('hx-get="/music/ui/conversions/t1"', running)
        self.assertIn("40%", running)

        done = router._upload_row("t1", "a.mp3", {"state": "completed", "status": "Added to library"})
        failed = router._upload_row("t1", "a.mp3", {"state": "failed", "status": "Failed: <b>"})
        self.assertNotIn("hx-get", done + failed)
        self.assertIn("&lt;b&gt;", failed)

        redis = SimpleNamespace(get=AsyncMock(return_value='{"state": "completed", "status": "Added"}'))
        with patch.object(router, "redis_client", redis):
            response = asyncio.run(router.conversion_status_ui("t1", user=None))
        self.assertEqual("reloadSongLibrary", response.headers["HX-Trigger"])


if __name__ == "__main__":
    unittest.main()
