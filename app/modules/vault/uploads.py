"""Files the owner uploads from the dashboard: pictures, videos, voice and audio.

Until now a card could only get media from the browser extension (a picture in
the request, a video fetched by the worker). An upload is the third way in, and
it takes the same roads once the bytes are here:

* a picture becomes the card's image, through the same data-URL intake a pasted
  screenshot uses — so plain, sealed-and-open and sealed-and-locked (blind)
  collections behave exactly as they already do for images;
* a video or an audio file becomes the card's media file, written as a chunked,
  seekable envelope so the player can seek: under the application key in a
  plain collection, under the collection's file key in an open sealed one, and
  under a one-off item key wrapped to the collection's inbox in a locked one (a
  blind write, re-sealed by the same finalize the worker's downloads use).

The type is decided from the file's own first bytes. The browser's declared
type only breaks ties the bytes cannot (a WebM or MP4 that is audio only); it is
never allowed to turn one family into another.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import BinaryIO

from app.modules.vault.node_types import NodeType

# How much of the file the sniffer looks at.
SNIFF_BYTES = 64

# ISO-BMFF brands that are sound only.
_AUDIO_BRANDS = {b"M4A ", b"M4B ", b"M4P ", b"F4A ", b"F4B "}


class UploadRejectedError(ValueError):
    """The file cannot become a card. The message is for the person uploading."""


@dataclass(frozen=True)
class UploadKind:
    node_type: str
    mime: str
    # Storage suffix, without the `.enc` the envelope adds.
    ext: str

    @property
    def is_image(self) -> bool:
        return self.node_type == NodeType.IMAGE


def _declared_family(declared: str | None) -> str:
    value = (declared or "").split(";", 1)[0].strip().lower()
    return value.split("/", 1)[0] if "/" in value else ""


def classify_upload(head: bytes, declared: str | None = None) -> UploadKind:
    """What a file is, from its first bytes. Raises `UploadRejectedError` otherwise."""
    family = _declared_family(declared)

    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return UploadKind(NodeType.IMAGE, "image/png", "png")
    if head.startswith(b"\xff\xd8\xff"):
        return UploadKind(NodeType.IMAGE, "image/jpeg", "jpg")
    if head.startswith((b"GIF87a", b"GIF89a")):
        return UploadKind(NodeType.IMAGE, "image/gif", "gif")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return UploadKind(NodeType.IMAGE, "image/webp", "webp")

    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return UploadKind(NodeType.AUDIO, "audio/wav", "wav")
    if head.startswith(b"fLaC"):
        return UploadKind(NodeType.AUDIO, "audio/flac", "flac")
    if head.startswith(b"OggS"):
        # Voice messages (Opus) and Vorbis. Ogg video exists but is rare enough
        # that only an explicit declaration makes it one.
        if family == "video":
            return UploadKind(NodeType.VIDEO, "video/ogg", "ogv")
        return UploadKind(NodeType.AUDIO, "audio/ogg", "ogg")
    if head.startswith(b"ID3") or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return UploadKind(NodeType.AUDIO, "audio/mpeg", "mp3")

    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in _AUDIO_BRANDS or family == "audio":
            return UploadKind(NodeType.AUDIO, "audio/mp4", "m4a")
        if brand == b"qt  ":
            return UploadKind(NodeType.VIDEO, "video/quicktime", "mov")
        return UploadKind(NodeType.VIDEO, "video/mp4", "mp4")

    if head.startswith(b"\x1a\x45\xdf\xa3"):
        # EBML: WebM or Matroska. A recording made in the browser is
        # `audio/webm`, and nothing in the first bytes says it has no picture.
        if family == "audio":
            return UploadKind(NodeType.AUDIO, "audio/webm", "webm")
        if b"matroska" in head:
            return UploadKind(NodeType.VIDEO, "video/x-matroska", "mkv")
        return UploadKind(NodeType.VIDEO, "video/webm", "webm")

    raise UploadRejectedError(
        "Этот тип файла пока не поддерживается. Можно загрузить картинку (PNG, JPEG, GIF, WebP), "
        "видео (MP4, MOV, WebM, MKV) или звук (MP3, M4A, OGG/Opus, WAV, FLAC, WebM)."
    )


def read_head(stream: BinaryIO) -> bytes:
    """The sniffing window, with the stream rewound for whoever reads it next."""
    stream.seek(0)
    head = stream.read(SNIFF_BYTES)
    stream.seek(0)
    return head


def stream_length(stream: BinaryIO, limit: int) -> int:
    """The size of a spooled upload, refusing anything over `limit` or empty."""
    stream.seek(0, 2)
    size = stream.tell()
    stream.seek(0)
    if size <= 0:
        raise UploadRejectedError("Файл пустой.")
    if size > limit:
        raise UploadRejectedError(
            f"Файл слишком большой: {size / 1024 / 1024:.1f} МиБ, можно не больше "
            f"{limit / 1024 / 1024:.0f} МиБ."
        )
    return size


def image_data_url(stream: BinaryIO, kind: UploadKind) -> str:
    """A picture as the data URL the existing image intake takes."""
    stream.seek(0)
    return f"data:{kind.mime};base64,{base64.b64encode(stream.read()).decode('ascii')}"


def plain_media_path(item_id: int, kind: UploadKind, token: str) -> str:
    """Storage path for an uploaded file in a plain collection.

    Three segments, so `sealed_media_owner` reads it as an application-key
    object, which is what it is. The token keeps two uploads to the same card
    from ever sharing a name.
    """
    return f"vault/media/{int(item_id)}-{token}.{kind.ext}.enc"


DEFAULT_MEDIA_MIME = {
    NodeType.VIDEO: "video/mp4",
    NodeType.AUDIO: "audio/mpeg",
}


def served_media_mime(item) -> str:
    """The Content-Type a card's media file is served with.

    A sealed card's MIME type is sealed with its content, so the row at rest has
    none; the card type is structural and says at least which player it needs.
    """
    mime = getattr(item, "media_mime", None)
    if mime:
        return mime
    return DEFAULT_MEDIA_MIME.get(str(getattr(item, "node_type", "") or ""), "video/mp4")


__all__ = [
    "DEFAULT_MEDIA_MIME",
    "SNIFF_BYTES",
    "UploadKind",
    "UploadRejectedError",
    "classify_upload",
    "image_data_url",
    "plain_media_path",
    "read_head",
    "served_media_mime",
    "stream_length",
]
