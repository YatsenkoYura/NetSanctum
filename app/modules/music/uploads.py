"""Audio files the owner uploads into the Music library.

The web process only checks the name and size and parks the bytes under
``music/incoming/``; the worker probes them with FFprobe, keeps a file a browser
plays as it is, re-encodes anything else to MP3 and reads title, artist and the
embedded cover from the file's own tags.
"""

import json
import re
import subprocess
from pathlib import Path

INCOMING_PREFIX = "music/incoming/"
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024
MAX_UPLOAD_FILES = 50

# Containers an <audio> element plays as they are, with the codecs that make them
# so. An .m4a holding ALAC, or a .wav holding ADPCM, is re-encoded like a .wma.
BROWSER_AUDIO_CODECS: dict[str, frozenset[str]] = {
    ".mp3": frozenset({"mp3"}),
    ".m4a": frozenset({"aac"}),
    ".aac": frozenset({"aac"}),
    ".flac": frozenset({"flac"}),
    ".ogg": frozenset({"vorbis", "opus"}),
    ".oga": frozenset({"vorbis", "opus"}),
    ".opus": frozenset({"opus"}),
    ".wav": frozenset({"pcm_s16le", "pcm_s24le", "pcm_f32le", "pcm_u8"}),
}
# Accepted, then re-encoded: other audio containers and video whose sound track
# is what the owner wants in the library.
TRANSCODED_EXTENSIONS = frozenset(
    {".wma", ".aif", ".aiff", ".ape", ".wv", ".mka", ".alac", ".webm", ".mp4", ".mkv", ".mov", ".avi"}
)
UPLOAD_EXTENSIONS = frozenset(BROWSER_AUDIO_CODECS) | TRANSCODED_EXTENSIONS


class UploadRejectedError(ValueError):
    """The uploaded file is not audio the library can take."""


def display_name(filename: str | None) -> str:
    """The last path segment of a client-supplied name, from either kind of slash."""
    return re.split(r"[\\/]", filename or "")[-1].strip()


def upload_extension(filename: str | None) -> str:
    suffix = Path(display_name(filename)).suffix.lower()
    if suffix not in UPLOAD_EXTENSIONS:
        allowed = ", ".join(sorted(UPLOAD_EXTENSIONS))
        raise UploadRejectedError(f"Unsupported file type {suffix or '(none)'}; allowed: {allowed}")
    return suffix


def probe_media(path: Path) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        raise UploadRejectedError("The file is not media FFmpeg can read")
    try:
        return json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise UploadRejectedError("The file is not media FFmpeg can read") from exc


def audio_stream(probe: dict) -> dict:
    for stream in probe.get("streams") or []:
        if stream.get("codec_type") == "audio":
            return stream
    raise UploadRejectedError("The file has no audio track")


def cover_stream_index(probe: dict) -> int | None:
    """The index of an embedded cover picture, as MP3, FLAC and M4A files carry one."""
    for stream in probe.get("streams") or []:
        if stream.get("codec_type") == "video" and (stream.get("disposition") or {}).get("attached_pic"):
            return int(stream["index"])
    return None


def plays_in_browser(extension: str, probe: dict) -> bool:
    """Whether the file can be stored as it is: a known container, codec, and no picture track."""
    codec = str(audio_stream(probe).get("codec_name") or "")
    if codec not in BROWSER_AUDIO_CODECS.get(extension, frozenset()):
        return False
    return all(
        stream.get("codec_type") != "video" or (stream.get("disposition") or {}).get("attached_pic")
        for stream in probe.get("streams") or []
    )


def media_tag(probe: dict, *names: str) -> str | None:
    """A tag from the container or, as Ogg keeps them, the audio stream, any letter case."""
    sources = [probe.get("format") or {}]
    sources.extend(stream for stream in probe.get("streams") or [] if stream.get("codec_type") == "audio")
    for name in names:
        for source in sources:
            for key, value in (source.get("tags") or {}).items():
                if key.lower() == name and str(value).strip():
                    return str(value).strip()[:255]
    return None


def media_duration(probe: dict) -> float:
    try:
        return float((probe.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return 0.0


def song_metadata(probe: dict, filename: str) -> tuple[str, str]:
    """Title and artist from the tags, else from an ``Artist - Title`` file name."""
    stem = Path(display_name(filename)).stem.strip() or "Uploaded track"
    title = media_tag(probe, "title")
    artist = media_tag(probe, "artist", "album_artist", "performer")
    if not title and not artist and " - " in stem:
        artist, title = (part.strip() for part in stem.split(" - ", 1))
    return (title or stem)[:255], (artist or "Unknown")[:255]
