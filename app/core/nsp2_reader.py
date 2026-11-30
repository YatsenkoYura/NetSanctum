"""NSP2 reader — decoding sealed and unsealed containers.

Responsibilities:
- Parse Header, Footer, Index Block, KeySlots Block.
- For **unsealed** containers: verify the Index SHA-256, decompress (Zstd),
  return raw bytes.
- For **sealed** containers: unwrap DEK from KeySlots via Argon2id,
  derive blob keys via HKDF, decrypt ChaCha20-Poly1305 chunks.
- Range reads for sealed media: O(1) chunk decode without reading the blob.

The reader is deliberately modular: callers pass a `passphrase_fn` callback
that resolves the passphrase for a given container_id. This keeps the reader
free of vault-specific logic (inbox_private_key, collection passphrase, etc.).

Lives in core: any module that needs to read an NSP2 package uses this.
"""

import hashlib
import json
import math
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import BinaryIO

import zstandard as zstd
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.nsp2 import (
    CHUNK_SIZE_SEALED,
    DEK_BYTES,
    FLAG_PADDED,
    FLAG_SEALED,
    FOOTER_SIZE,
    FORMAT_VERSION,
    HEADER_SIZE,
    INDEX_MAX_LEN,
    INDEX_NONCE,
    KEYSLOTS_MAX_LEN,
    NSP2Error,
    NSP2SealedError,
    NSP2UnsealedError,
    inspect_nsp2 as inspect_nsp2,
    parse_footer,
    parse_header,
    unwrap_dek_from_keyslots as unwrap_dek_from_keyslots,
    validate_keyslots as _validate_slot_list,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ZSTD_DECOMPRESSOR = zstd.ZstdDecompressor()
_READ_CHUNK = 65536


# ---------------------------------------------------------------------------
# Validation helpers (anti-DoS before Argon2id)
# ---------------------------------------------------------------------------


def _validate_keyslots(json_str: str, keyslots_len: int) -> dict:
    """Validate KeySlots limits before any expensive KDF calls.

    Compatibility wrapper around :func:`app.core.nsp2.validate_keyslots`;
    returns the parsed JSON dict.
    """
    try:
        raw = json_str.encode("utf-8") if isinstance(json_str, str) else json_str
    except UnicodeEncodeError as exc:
        raise NSP2SealedError("Invalid KeySlots encoding") from exc
    if keyslots_len > KEYSLOTS_MAX_LEN:
        raise NSP2SealedError(f"KeySlots too large: {keyslots_len}")
    _validate_slot_list(raw)
    try:
        return json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NSP2SealedError("Invalid KeySlots JSON") from exc


# ---------------------------------------------------------------------------
# Index reading
# ---------------------------------------------------------------------------


def _hkdf_index_key(dek: bytes, container_id: bytes, index_salt: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=DEK_BYTES,
        salt=container_id,
        info=b"nsp2:index:" + index_salt,
    ).derive(dek)


def _make_chunk_nonce(chunk_index: int) -> bytes:
    """Reconstruct nonce deterministically — NOT read from disk."""
    return b"\x00\x00\x00\x00" + struct.pack("<Q", chunk_index)


def _make_chunk_aad(container_id: bytes, blob_id: int, chunk_index: int, is_last: bool) -> bytes:
    """Reconstruct AAD for a chunk — NOT read from disk."""
    return container_id + struct.pack("<QQB", blob_id, chunk_index, int(is_last))


def _container_size(file_obj: BinaryIO) -> int:
    current = file_obj.tell()
    file_obj.seek(0, 2)
    total = file_obj.tell()
    file_obj.seek(current)
    return total


def _check_bounds(footer: dict, total_size: int) -> None:
    """Refuse a footer whose blocks do not fit inside the file."""
    index_offset = footer["index_offset"]
    index_len = footer["index_len"]
    keyslots_offset = footer["keyslots_offset"]
    keyslots_len = footer["keyslots_len"]
    content_end = total_size - FOOTER_SIZE

    if index_offset < HEADER_SIZE:
        raise NSP2Error(f"Index offset {index_offset} points into the header")
    if index_len > INDEX_MAX_LEN:
        raise NSP2Error(f"Index too large: {index_len}")
    if index_offset + index_len > content_end:
        raise NSP2Error("Index Block extends past the footer")

    if footer["flags"] & FLAG_SEALED:
        if keyslots_offset < index_offset + index_len:
            raise NSP2Error("KeySlots overlap the Index Block")
        if keyslots_len > KEYSLOTS_MAX_LEN:
            raise NSP2Error(f"KeySlots too large: {keyslots_len}")
        if keyslots_offset + keyslots_len > content_end:
            raise NSP2Error("KeySlots extend past the footer")
    else:
        if keyslots_offset != 0 or keyslots_len != 0:
            raise NSP2Error("Unsealed container must not carry KeySlots")


def read_index_block(
    file_obj: BinaryIO,
    footer: dict,
    container_id: bytes,
    dek: bytes | None = None,
    header_bytes: bytes | None = None,
    *,
    file_size: int | None = None,
) -> dict:
    """Read and (if sealed) decrypt the Index Block.

    Parameters
    ----------
    header_bytes:
        The full 32-byte Header. Required for sealed containers to
        compute the ChaCha20-Poly1305 AAD (header[:32] + footer[:72]) and to
        cross-check ``footer.flags``.
    file_size:
        Total file size, when the caller already knows it.
    """
    total_size = _container_size(file_obj) if file_size is None else file_size

    if header_bytes is not None:
        fmt_ver, header_flags, header_container_id = parse_header(header_bytes)
        if header_container_id != container_id:
            raise NSP2Error("Header container_id mismatch")
        if fmt_ver != FORMAT_VERSION:
            raise NSP2Error(f"Unsupported format version: {fmt_ver}")
        if header_flags != footer["flags"]:
            raise NSP2Error(
                f"Header/Footer flags disagreement: {header_flags:#06x} != {footer['flags']:#06x}"
            )

    if footer["format_version"] != FORMAT_VERSION:
        raise NSP2Error(f"Unsupported footer format version: {footer['format_version']}")
    _check_bounds(footer, total_size)

    index_offset = footer["index_offset"]
    index_len = footer["index_len"]
    file_obj.seek(index_offset)
    raw_index = file_obj.read(index_len)
    if len(raw_index) != index_len:
        raise NSP2Error("Truncated Index Block")

    is_sealed = bool(footer["flags"] & FLAG_SEALED)
    if is_sealed:
        if dek is None:
            raise NSP2UnsealedError("Sealed container requires DEK")
        footer_raw = footer.get("_footer_raw")
        if not isinstance(footer_raw, bytes) or len(footer_raw) != FOOTER_SIZE:
            raise NSP2SealedError("Footer bytes required for sealed index decryption")
        if header_bytes is None:
            raise NSP2SealedError("Header bytes required for sealed index decryption")
        index_key = _hkdf_index_key(dek, container_id, footer["index_hash_or_salt"])
        try:
            raw_index = ChaCha20Poly1305(index_key).decrypt(
                INDEX_NONCE, raw_index, header_bytes[:HEADER_SIZE] + footer_raw
            )
        except InvalidTag as exc:
            raise NSP2SealedError("Index block authentication failed") from exc
    else:
        if hashlib.sha256(raw_index).digest() != footer["index_hash_or_salt"]:
            raise NSP2Error("Unsealed Index Block SHA-256 mismatch")

    try:
        index_bytes = _ZSTD_DECOMPRESSOR.decompress(raw_index)
    except zstd.ZstdError as exc:
        raise NSP2Error(f"Index decompression failed: {exc}") from exc

    try:
        index = json.loads(index_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NSP2Error(f"Index parsing failed: {exc}") from exc
    if not isinstance(index, dict):
        raise NSP2Error("Index must be a JSON object")
    return index


# ---------------------------------------------------------------------------
# Blob reading
# ---------------------------------------------------------------------------


def _hkdf_blob_key(dek: bytes, container_id: bytes, blob_id: int) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=DEK_BYTES,
        salt=container_id,
        info=b"nsp2:blob:" + struct.pack("<Q", blob_id),
    ).derive(dek)


def _decrypt_sealed_chunk(
    file_obj: BinaryIO,
    blob_key: bytes,
    container_id: bytes,
    blob_id: int,
    chunk_index: int,
    plaintext_len: int,
    is_last: bool,
) -> bytes:
    """Read exactly one stored chunk (pt_len + 16) and authenticate it."""
    ciphertext = file_obj.read(plaintext_len + 16)
    if len(ciphertext) != plaintext_len + 16:
        raise NSP2SealedError(
            f"Truncated sealed chunk {chunk_index}: expected {plaintext_len + 16}, got {len(ciphertext)}"
        )
    try:
        return ChaCha20Poly1305(blob_key).decrypt(
            _make_chunk_nonce(chunk_index),
            ciphertext,
            _make_chunk_aad(container_id, blob_id, chunk_index, is_last),
        )
    except InvalidTag as exc:
        raise NSP2SealedError(f"Chunk {chunk_index} authentication failed") from exc


def read_blob(
    file_obj: BinaryIO,
    blob_meta: dict,
    container_id: bytes,
    dek: bytes | None = None,
    start: int = 0,
    length: int | None = None,
) -> bytes:
    """Read (and optionally decrypt/decompress) a blob.

    For sealed containers only the chunks covering the requested range are
    read and authenticated. For unsealed no-compression blobs the read seeks
    directly to the byte range; an unsealed Zstd blob is decompressed whole
    (a compressed frame is not seekable).

    Parameters
    ----------
    file_obj: seekable file object
    blob_meta: entry from ``index["blobs"]``
    container_id: from header
    dek: already-unwrapped DEK (None for unsealed)
    start: byte offset within the **raw** (decompressed) blob
    length: bytes to read (None = entire blob)
    """
    is_sealed = dek is not None
    stored_offset = blob_meta["offset"]
    stored_len = blob_meta["stored_len"]
    encoded_len = blob_meta["encoded_len"]
    raw_len = blob_meta["raw_len"]
    compression = blob_meta.get("compression", "none")

    start = max(0, int(start))
    end = raw_len if length is None else min(start + max(0, int(length)), raw_len)
    if start > raw_len:
        return b""

    if not is_sealed:
        if compression == "zstd":
            file_obj.seek(stored_offset)
            stored = file_obj.read(stored_len)
            if len(stored) != stored_len:
                raise NSP2Error("Truncated blob")
            try:
                raw = _ZSTD_DECOMPRESSOR.decompress(stored)
            except zstd.ZstdError as exc:
                raise NSP2Error(f"Blob decompression failed: {exc}") from exc
            if len(raw) != raw_len:
                raise NSP2Error(f"Blob length mismatch: {len(raw)} != {raw_len}")
            return raw[start:end]

        if start >= end:
            return b""
        file_obj.seek(stored_offset + start)
        chunk = file_obj.read(end - start)
        if len(chunk) != end - start:
            raise NSP2Error("Truncated blob")
        return chunk

    # ── sealed ────────────────────────────────────────────────────────
    if not (blob_meta.get("chunk_size") or CHUNK_SIZE_SEALED):
        raise NSP2Error("Sealed blob has no chunk size")
    chunk_size = int(blob_meta.get("chunk_size") or CHUNK_SIZE_SEALED)
    blob_id = int(blob_meta["id"])
    blob_key = _hkdf_blob_key(dek, container_id, blob_id)

    if encoded_len == 0:
        # An empty blob is exactly one tag-only chunk (16 bytes on disk).
        # Authenticate it even though the answer is empty.
        file_obj.seek(stored_offset)
        _decrypt_sealed_chunk(file_obj, blob_key, container_id, blob_id, 0, 0, True)
        return b""

    num_chunks = math.ceil(encoded_len / chunk_size)

    def pt_len(chunk_index: int) -> int:
        if chunk_index == num_chunks - 1:
            return encoded_len - chunk_index * chunk_size
        return chunk_size

    if compression == "none":
        if start >= end:
            return b""
        first_chunk = start // chunk_size
        last_chunk = (end - 1) // chunk_size
        file_obj.seek(stored_offset + first_chunk * (chunk_size + 16))
        buffer = bytearray()
        for ci in range(first_chunk, last_chunk + 1):
            buffer += _decrypt_sealed_chunk(
                file_obj,
                blob_key,
                container_id,
                blob_id,
                ci,
                pt_len(ci),
                ci == num_chunks - 1,
            )
        base = first_chunk * chunk_size
        return bytes(buffer[start - base : end - base])

    # Zstd is not seekable: decrypt the chunks in one sequential pass, then
    # decompress the frame once and slice the requested raw range. Missing
    # integrity or decompression failures are hard errors, never swallowed.
    file_obj.seek(stored_offset)
    plaintext = bytearray()
    for ci in range(num_chunks):
        plaintext += _decrypt_sealed_chunk(
            file_obj,
            blob_key,
            container_id,
            blob_id,
            ci,
            pt_len(ci),
            ci == num_chunks - 1,
        )
    try:
        raw = _ZSTD_DECOMPRESSOR.decompress(bytes(plaintext))
    except zstd.ZstdError as exc:
        raise NSP2Error(f"Blob decompression failed: {exc}") from exc
    if len(raw) != raw_len:
        raise NSP2Error(f"Blob length mismatch: {len(raw)} != {raw_len}")
    return raw[start:end]


# ---------------------------------------------------------------------------
# High-level reader
# ---------------------------------------------------------------------------


@dataclass
class NSP2Container:
    """Parsed NSP2 container metadata and index."""

    format_version: int
    flags: int
    container_id: bytes
    is_sealed: bool
    is_padded: bool
    index: dict
    blob_metas: dict[int, dict]  # blob_id → blob_meta dict
    dek: bytes | None = None
    footer: dict = field(default_factory=dict)


def open_nsp2(
    file_obj: BinaryIO,
    passphrase: str | None = None,
    passphrase_fn: Callable[[bytes], str] | None = None,
) -> NSP2Container:
    """Open and parse an NSP2 container.

    Reads exactly the Header (32 bytes), the Footer (last 72 bytes), the
    KeySlots (sealed only) and the Index Block — never the whole file.

    Parameters
    ----------
    file_obj:
        Seekable binary file object pointing to the ``.nsp`` file.
    passphrase:
        Direct passphrase string (shorthand).
    passphrase_fn:
        Callback ``container_id → passphrase``. Overrides *passphrase*.

    To read blob data, use :func:`read_blob` with
    ``container.blob_metas[bid]``; the unwrapped DEK is on ``container.dek``.
    """
    file_obj.seek(0)
    header = file_obj.read(HEADER_SIZE)
    if len(header) != HEADER_SIZE:
        raise NSP2Error("File too short for an NSP2 header")
    fmt_ver, flags, container_id = parse_header(header)
    if fmt_ver != FORMAT_VERSION:
        raise NSP2Error(f"Unsupported format version: {fmt_ver}")

    file_obj.seek(0, 2)
    total_size = file_obj.tell()
    if total_size < HEADER_SIZE + FOOTER_SIZE:
        raise NSP2Error("File too short for an NSP2 footer")
    file_obj.seek(total_size - FOOTER_SIZE)
    footer_raw = file_obj.read(FOOTER_SIZE)
    if len(footer_raw) != FOOTER_SIZE:
        raise NSP2Error("Could not read the NSP2 footer")
    footer = parse_footer(footer_raw)

    if footer["format_version"] != fmt_ver:
        raise NSP2Error(f"Header/Footer format disagreement: {fmt_ver} != {footer['format_version']}")
    if footer["flags"] != flags:
        raise NSP2Error(f"Header/Footer flags disagreement: {flags:#06x} != {footer['flags']:#06x}")
    _check_bounds(footer, total_size)

    is_sealed = bool(flags & FLAG_SEALED)
    is_padded = bool(flags & FLAG_PADDED)

    dek: bytes | None = None
    if is_sealed:
        actual_passphrase = passphrase_fn(container_id) if passphrase_fn else passphrase
        if not actual_passphrase:
            raise NSP2SealedError("Sealed container requires a passphrase")
        keyslots_offset = footer["keyslots_offset"]
        keyslots_len = footer["keyslots_len"]
        if keyslots_offset == 0 or keyslots_len == 0:
            raise NSP2Error("Sealed container has no KeySlots block")
        file_obj.seek(keyslots_offset)
        keyslots_bytes = file_obj.read(keyslots_len)
        if len(keyslots_bytes) != keyslots_len:
            raise NSP2Error("Truncated KeySlots block")
        dek = unwrap_dek_from_keyslots(keyslots_bytes, header, actual_passphrase)

    # The footer's raw bytes are the AEAD AAD for a sealed index.
    footer = {**footer, "_footer_raw": footer_raw}
    index = read_index_block(
        file_obj,
        footer,
        container_id,
        dek,
        header_bytes=header,
        file_size=total_size,
    )

    blob_metas = {b["id"]: b for b in index.get("blobs", [])}

    return NSP2Container(
        format_version=footer["format_version"],
        flags=flags,
        container_id=container_id,
        is_sealed=is_sealed,
        is_padded=is_padded,
        index=index,
        blob_metas=blob_metas,
        dek=dek,
        footer=footer,
    )


def resolve_url(container: NSP2Container, url: str) -> tuple[dict, bytes | None]:
    """Resolve a URL to its blob metadata and (sealed only) the DEK.

    Returns ``(blob_meta, dek)`` where ``dek`` is ``container.dek``.
    """
    entry = next((e for e in container.index.get("entries", []) if e["url"] == url), None)
    if entry is None:
        raise NSP2Error(f"URL not found in container: {url}")

    blob_id = entry["blob_id"]
    blob_meta = container.blob_metas.get(blob_id)
    if blob_meta is None:
        raise NSP2Error(f"Blob {blob_id} not found for URL {url}")

    return blob_meta, container.dek if container.is_sealed else None


__all__ = [
    "NSP2Container",
    "inspect_nsp2",
    "open_nsp2",
    "read_blob",
    "read_index_block",
    "resolve_url",
    "unwrap_dek_from_keyslots",
]
