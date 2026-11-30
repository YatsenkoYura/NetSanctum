"""NSP v2 (NSP2) — единый самодостаточный контейнер пакета модулей.

Потоковая архитектура: сборка ведёт **на диск** чанками по 64 KiB через
tempfile + fsync + os.replace — ни один собранный контейнер не держится
целиком в RAM. Чтение поддерживает `seek()` и HTTP Range-запросы.

Формат поддерживает два режима в одном файле:
- **unsealed** — открытые данные, сжатие текстовых блобов Zstd.
- **sealed** — Argon2id → HKDF-SHA256 → Chunked ChaCha20-Poly1305.

Clean break: обратная совместимость со старым NSPK (v1) **не нужна**.
Криптография Vault (envelope.py, asymmetric.py, DEK_BYTES,
inbox_private_key) и drive_sync **не трогаются**.

Lives in core: формат — общий для всех модулей. Продуктовая логика
(какие ресурсы пакетировать, какая парольная фраза) остаётся с модулем;
NSP2 знает только raw-байты и URL.

## Crypto contract (Python ↔ Rust byte-for-byte)

All integers are **Little-Endian** (`<` in `struct.pack`).

### slot_aad — строго 82 байта
``Header[0:32] + b"nsp2:slot:argon2id" + struct.pack("<IIII", version, m_cost, t_cost, p_cost) + salt(16)``
= 32 + 18 + 16 + 16 = **82 bytes** (НЕ JSON-байты!).

### index_aad — строго 104 байта
``Header[0:32] + Footer[0:72]`` (включая footer CRC32 и b"NSP!").

### chunk_aad — строго 33 байта
``container_id(16) + struct.pack("<QQB", blob_id, chunk_index, is_last)``
= 16 + 8 + 8 + 1 = **33 bytes**.

### nonce — строго 12 байт
``b"\\x00\\x00\\x00\\x00" + struct.pack("<Q", chunk_index)``

### Пустой блоб (raw_len == 0)
Ровно 1 чанок: ``ChaCha20(key, nonce, b"", aad)`` → **16 bytes on disk**
(один тег Poly1305 для пустого plaintext, ``chunk_index=0, is_last=1``).
Nonce (12 байт) **НЕ** записывается на диск — вычисляется детерминированно.
Читается обратно как пустой bytes.

### rekey()
Смена passphrase без перешифрования Data Region:
1. Прочитать KeySlots, unwrap DEK старым паролем.
2. Сгенерировать новый KeySlot с новым паролем (новый salt + nonce).
3. Записать Header + Data Region (без изменений) → новый Index (зашифрован).
4. Записать новый KeySlot → Footer (последние 72 байта файла).
"""

import hashlib
import json
import math
import os
import struct
import tempfile
import unicodedata
import zlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import argon2
import zstandard as zstd
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.crypto.codec import decode_b64, encode_b64

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

MAGIC_WRITE: bytes = b"NSP2"
MAGIC_FOOTER: bytes = b"NSP!"
HEADER_SIZE: int = 32
FOOTER_SIZE: int = 72
FOOTER_FORMAT: str = "<QQQIHH32sI4s"

FORMAT_VERSION: int = 2

FLAG_SEALED: int = 0x0001
FLAG_PADDED: int = 0x0002

CONTAINER_ID_BYTES: int = 16
SALT_BYTES: int = 16
INDEX_SALT_BYTES: int = 32
NONCE_SIZE: int = 12
DEK_BYTES: int = 32
INDEX_NONCE: bytes = b"\x00" * 12
CHUNK_SIZE_SEALED: int = 65536  # 64 KiB
PADDED_ALIGNMENT: int = 262144  # 256 KiB
STREAM_CHUNK_SIZE: int = 65536  # 64 KiB disk read/write buffer

INDEX_MAX_LEN: int = 64 * 1024 * 1024  # 64 MiB
KEYSLOTS_MAX_LEN: int = 65536  # 64 KiB

COMPRESSION_ZSTD: str = "zstd"
COMPRESSION_NONE: str = "none"

ZSTD_PREFIXES: tuple[str, ...] = (
    "text/",
    "application/json",
    "application/javascript",
    "image/svg+xml",
)

# Anti-DoS limits for KeySlots parameters (checked BEFORE Argon2id call)
M_COST_MIN: int = 16384
M_COST_MAX: int = 524288
T_COST_MIN: int = 1
T_COST_MAX: int = 16
P_COST_MIN: int = 1
P_COST_MAX: int = 8

# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class NSP2Error(RuntimeError):
    """Base error for NSP2 operations."""


class NSP2UnsealedError(NSP2Error):
    """Requested sealed content from an unsealed container."""


class NSP2SealedError(NSP2Error):
    """Wrong passphrase or key for a sealed container."""


class NSP2RekeyError(NSP2Error):
    """A container cannot be rekeyed (unsealed, malformed, or wrong passphrase)."""


# ---------------------------------------------------------------------------
# Compression helpers
# ---------------------------------------------------------------------------

_ZSTD_COMPRESSOR = zstd.ZstdCompressor()
_ZSTD_DECOMPRESSOR = zstd.ZstdDecompressor()


def _should_compress(mime: str) -> bool:
    """Should *mime* be compressed with Zstd?"""
    mime_lower = (mime or "").split(";")[0].strip().lower()
    return any(mime_lower.startswith(p) for p in ZSTD_PREFIXES)


def _compress(data: bytes, kind: str) -> bytes:
    if kind == COMPRESSION_ZSTD:
        return _ZSTD_COMPRESSOR.compress(data)
    return data


# ---------------------------------------------------------------------------
# HKDF helpers
# ---------------------------------------------------------------------------


def _hkdf_blob_key(dek: bytes, container_id: bytes, blob_id: int) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=DEK_BYTES,
        salt=container_id,
        info=b"nsp2:blob:" + struct.pack("<Q", blob_id),
    ).derive(dek)


def _hkdf_index_key(dek: bytes, container_id: bytes, index_salt: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=DEK_BYTES,
        salt=container_id,
        info=b"nsp2:index:" + index_salt,
    ).derive(dek)


# ---------------------------------------------------------------------------
# Header / Footer
# ---------------------------------------------------------------------------


def build_header(flags: int, container_id: bytes | None = None) -> bytes:
    """Build a 32-byte NSP2 header."""
    if container_id is None:
        container_id = os.urandom(CONTAINER_ID_BYTES)
    if len(container_id) != CONTAINER_ID_BYTES:
        raise ValueError(f"container_id must be {CONTAINER_ID_BYTES} bytes")
    return struct.pack(
        "<4sHH16s8s",
        MAGIC_WRITE,
        FORMAT_VERSION,
        flags,
        container_id,
        b"\x00" * 8,
    )


def parse_header(raw: bytes) -> tuple[int, int, bytes]:
    """Return ``(format_version, flags, container_id)``."""
    if len(raw) != HEADER_SIZE:
        raise NSP2Error(f"Header must be exactly {HEADER_SIZE} bytes, got {len(raw)}")
    magic, fmt_ver, flags, container_id, _reserved = struct.unpack("<4sHH16s8s", raw)
    if magic != MAGIC_WRITE:
        raise NSP2Error(f"Bad magic: {magic!r}")
    return fmt_ver, flags, container_id


def build_footer(
    index_offset: int,
    index_len: int,
    keyslots_offset: int,
    keyslots_len: int,
    flags: int,
    index_hash_or_salt: bytes,
) -> bytes:
    """Build a 72-byte NSP2 footer with CRC32."""
    crc = (
        zlib.crc32(
            struct.pack(
                "<QQQIHH32s",
                index_offset,
                index_len,
                keyslots_offset,
                keyslots_len,
                flags,
                FORMAT_VERSION,
                index_hash_or_salt,
            )
        )
        & 0xFFFFFFFF
    )
    return struct.pack(
        FOOTER_FORMAT,
        index_offset,
        index_len,
        keyslots_offset,
        keyslots_len,
        flags,
        FORMAT_VERSION,
        index_hash_or_salt,
        crc,
        MAGIC_FOOTER,
    )


def parse_footer(footer_bytes: bytes) -> dict:
    """Parse exactly 72 bytes of footer.

    *footer_bytes* must be exactly FOOTER_SIZE bytes — the caller reads the
    tail of the file, never the whole file.
    """
    if len(footer_bytes) != FOOTER_SIZE:
        raise NSP2Error(f"Footer must be {FOOTER_SIZE} bytes, got {len(footer_bytes)}")
    if footer_bytes[-4:] != MAGIC_FOOTER:
        raise NSP2Error(f"Bad footer magic: {footer_bytes[-4:]!r}")
    (
        index_offset,
        index_len,
        keyslots_offset,
        keyslots_len,
        flags,
        fmt_ver,
        index_hash_or_salt,
        crc_stored,
        _magic,
    ) = struct.unpack(FOOTER_FORMAT, footer_bytes)
    crc_check = zlib.crc32(footer_bytes[:64]) & 0xFFFFFFFF
    if crc_check != crc_stored:
        raise NSP2Error(f"CRC mismatch: {crc_check:#010x} != {crc_stored:#010x}")
    return {
        "format_version": fmt_ver,
        "flags": flags,
        "index_offset": index_offset,
        "index_len": index_len,
        "keyslots_offset": keyslots_offset,
        "keyslots_len": keyslots_len,
        "index_hash_or_salt": index_hash_or_salt,
    }


# ---------------------------------------------------------------------------
# Sealed blob chunks — AAD is exactly 33 bytes
# ---------------------------------------------------------------------------


def _seal_chunk(
    key: bytes,
    chunk_index: int,
    plaintext: bytes,
    container_id: bytes,
    blob_id: int,
    is_last: bool,
) -> bytes:
    """Seal a single chunk → ciphertext(plain+16) ONLY.

    Returns ct_only: ``plain_len + 16`` bytes (ChaCha20-Poly1305 IETF ciphertext+tag).
    For an empty plaintext this is exactly 16 bytes.
    """
    nonce = b"\x00\x00\x00\x00" + struct.pack("<Q", chunk_index)
    aad = container_id + struct.pack("<QQB", blob_id, chunk_index, int(is_last))
    assert len(nonce) == 12, f"nonce len {len(nonce)} != 12"
    assert len(aad) == 33, f"AAD len {len(aad)} != 33"
    return ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad)


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------


@dataclass
class _BlobMeta:
    id: int
    offset: int
    stored_len: int
    encoded_len: int
    raw_len: int
    compression: str
    chunk_size: int
    sha256: str


@dataclass
class _EntryMeta:
    url: str
    blob_id: int
    mime: str
    type: str
    layer: str


# ---------------------------------------------------------------------------
# Index JSON builder
# ---------------------------------------------------------------------------


def _build_index_json(
    package_info: dict,
    blob_metas: list[_BlobMeta],
    entries: list[_EntryMeta],
) -> dict:
    blobs_array = [
        {
            "id": bm.id,
            "offset": bm.offset,
            "stored_len": bm.stored_len,
            "encoded_len": bm.encoded_len,
            "raw_len": bm.raw_len,
            "compression": bm.compression,
            "chunk_size": bm.chunk_size,
            "sha256": bm.sha256,
        }
        for bm in blob_metas
    ]
    entries_array = [
        {
            "url": e.url,
            "blob_id": e.blob_id,
            "mime": e.mime,
            "type": e.type,
            "layer": e.layer,
        }
        for e in entries
    ]

    # Runtime hash — one "url,sha256" line per runtime entry, joined with \n
    # (see spec §1.4.5). The trailing newline is intentionally absent.
    runtime_entries = sorted(
        [e for e in entries if e.layer == "runtime"],
        key=lambda e: e.url,
    )
    sha_map = {bm.id: bm.sha256 for bm in blob_metas}
    runtime_parts = [f"{e.url},{sha_map[e.blob_id]}" for e in runtime_entries]
    runtime_sha = hashlib.sha256("\n".join(runtime_parts).encode("utf-8")).hexdigest()

    result = {**package_info, "blobs": blobs_array, "entries": entries_array}
    rt = result.get("runtime", {})
    if not isinstance(rt, dict):
        rt = {}
    rt["embedded"] = True
    rt["sha256"] = runtime_sha
    result["runtime"] = rt
    return result


# ---------------------------------------------------------------------------
# KeySlots — validation, wrapping, unwrapping
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _KeySlot:
    slot_id: int
    version: int
    m_cost_kib: int
    t_cost: int
    p_cost: int
    salt: bytes
    nonce: bytes
    wrapped: bytes
    # How the KEK's passphrase was spelled. ``"nfc"``: written under the NFC
    # rule, so exactly one candidate. ``None``: a container from before the rule
    # existed, which may have used the raw typed bytes — both are tried.
    pass_norm: str | None = None


PASS_NORM_NFC = "nfc"


def _b64url_decode(value: object, field: str) -> bytes:
    """Decode unpadded base64url. ``'=' * (-len(s) % 4)`` is the only correct pad."""
    if not isinstance(value, str):
        raise NSP2SealedError(f"KeySlots: {field} must be a string")
    try:
        return decode_b64(value + "=" * (-len(value) % 4))
    except ValueError as exc:
        raise NSP2SealedError(f"KeySlots: invalid {field}") from exc


def _require_int(value: object, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise NSP2SealedError(f"KeySlots: {field} must be an integer")
    return value


def validate_keyslots(keyslots_bytes: bytes) -> list[_KeySlot]:
    """Validate every KeySlot BEFORE any expensive KDF work.

    All slots are validated (not just the first), so a malformed second slot
    cannot hide behind a valid first one. Only after this returns may the
    caller invoke Argon2id.
    """
    if len(keyslots_bytes) > KEYSLOTS_MAX_LEN:
        raise NSP2SealedError(f"KeySlots too large: {len(keyslots_bytes)}")
    try:
        data = json.loads(keyslots_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise NSP2SealedError("Invalid KeySlots JSON") from exc
    if not isinstance(data, dict):
        raise NSP2SealedError("KeySlots: object expected")
    slots = data.get("slots")
    if not isinstance(slots, list) or not (1 <= len(slots) <= 8):
        raise NSP2SealedError("KeySlots: 1..8 slots expected")

    parsed: list[_KeySlot] = []
    for raw_slot in slots:
        if not isinstance(raw_slot, dict):
            raise NSP2SealedError("KeySlots: slot must be an object")
        if raw_slot.get("type") != "argon2id":
            raise NSP2SealedError(f"KeySlots: unsupported slot type {raw_slot.get('type')!r}")
        kdf = raw_slot.get("kdf")
        if not isinstance(kdf, dict):
            raise NSP2SealedError("KeySlots: kdf object expected")
        version = _require_int(kdf.get("version"), "kdf.version")
        m_cost = _require_int(kdf.get("m_cost_kib"), "kdf.m_cost_kib")
        t_cost = _require_int(kdf.get("t_cost"), "kdf.t_cost")
        p_cost = _require_int(kdf.get("p_cost"), "kdf.p_cost")
        if version != 19:
            raise NSP2SealedError(f"Unsupported KDF version: {version}")
        if not (M_COST_MIN <= m_cost <= M_COST_MAX):
            raise NSP2SealedError(f"Unsafe m_cost: {m_cost}")
        if not (T_COST_MIN <= t_cost <= T_COST_MAX):
            raise NSP2SealedError(f"Unsafe t_cost: {t_cost}")
        if not (P_COST_MIN <= p_cost <= P_COST_MAX):
            raise NSP2SealedError(f"Unsafe p_cost: {p_cost}")

        salt = _b64url_decode(raw_slot.get("salt_b64"), "salt_b64")
        nonce = _b64url_decode(raw_slot.get("nonce_b64"), "nonce_b64")
        wrapped = _b64url_decode(raw_slot.get("wrapped_dek_b64"), "wrapped_dek_b64")
        if len(salt) != SALT_BYTES:
            raise NSP2SealedError(f"Bad salt length: {len(salt)}")
        if len(nonce) != NONCE_SIZE:
            raise NSP2SealedError(f"Bad nonce length: {len(nonce)}")
        if len(wrapped) != DEK_BYTES + 16:  # DEK + Poly1305 tag
            raise NSP2SealedError(f"Bad wrapped_DEK length: {len(wrapped)}")
        pass_norm = raw_slot.get("pass_norm")
        if pass_norm is not None and pass_norm != PASS_NORM_NFC:
            # Fail closed: a rule this reader does not know derives a key it
            # cannot reproduce, and trying the known ones would only burn Argon2.
            raise NSP2SealedError(f"KeySlots: unsupported pass_norm {pass_norm!r}")
        slot_id = raw_slot.get("slot_id", len(parsed))
        if isinstance(slot_id, bool) or not isinstance(slot_id, int):
            raise NSP2SealedError("KeySlots: slot_id must be an integer")
        parsed.append(
            _KeySlot(
                slot_id=slot_id,
                version=version,
                m_cost_kib=m_cost,
                t_cost=t_cost,
                p_cost=p_cost,
                salt=salt,
                nonce=nonce,
                wrapped=wrapped,
                pass_norm=pass_norm,
            )
        )
    return parsed


def _slot_aad(header_bytes: bytes, slot: _KeySlot) -> bytes:
    if len(header_bytes) != HEADER_SIZE:
        raise NSP2SealedError("Header bytes must be exactly 32 bytes")
    aad = (
        header_bytes[:HEADER_SIZE]
        + b"nsp2:slot:argon2id"
        + struct.pack("<IIII", slot.version, slot.m_cost_kib, slot.t_cost, slot.p_cost)
        + slot.salt
    )
    assert len(aad) == 82
    return aad


def passphrase_bytes(passphrase: str) -> bytes:
    """The one spelling of a passphrase NSP2 derives keys from: NFC, then UTF-8.

    Vault already unlocks with NFC, so the passphrase the user proved to the
    server and the one that must open the file offline have to normalize alike
    (macOS and Windows keyboards type the same word as different code points).
    """
    return unicodedata.normalize("NFC", passphrase).encode("utf-8")


def _passphrase_candidates(passphrase: str, pass_norm: str | None = None) -> list[bytes]:
    """The spellings to try for one slot, cheapest-and-likeliest first.

    A slot marked ``pass_norm = "nfc"`` was written under the NFC rule: one
    candidate, one Argon2 run, whatever was typed. An unmarked slot predates the
    rule and may have derived its KEK from the exact bytes typed, so a non-NFC
    passphrase gets NFC first and the raw bytes second. ASCII and already-NFC
    input has a single candidate either way.
    """
    canonical = passphrase_bytes(passphrase)
    raw = passphrase.encode("utf-8")
    if pass_norm == PASS_NORM_NFC or raw == canonical:
        return [canonical]
    return [canonical, raw]


def _derive_kek_bytes(secret: bytes, slot: _KeySlot) -> bytes:
    return argon2.low_level.hash_secret_raw(
        secret,
        slot.salt,
        time_cost=slot.t_cost,
        memory_cost=slot.m_cost_kib,
        parallelism=slot.p_cost,
        hash_len=DEK_BYTES,
        type=argon2.low_level.Type.ID,
        version=slot.version,
    )


def _derive_kek(passphrase: str, slot: _KeySlot) -> bytes:
    return _derive_kek_bytes(passphrase_bytes(passphrase), slot)


def unwrap_dek_from_keyslots(
    keyslots_bytes: bytes,
    header_bytes: bytes,
    passphrase: str,
) -> bytes:
    """Unwrap the package DEK from KeySlots.

    Every slot is structurally validated first; then each argon2id slot is
    tried in order. A wrong passphrase is reported only after all slots fail.
    """
    slots = validate_keyslots(keyslots_bytes)
    last_exc: Exception | None = None
    for slot in slots:
        for secret in _passphrase_candidates(passphrase, slot.pass_norm):
            kek = _derive_kek_bytes(secret, slot)
            try:
                dek = ChaCha20Poly1305(kek).decrypt(slot.nonce, slot.wrapped, _slot_aad(header_bytes, slot))
            except InvalidTag as exc:
                last_exc = exc
                continue
            if len(dek) != DEK_BYTES:
                raise NSP2SealedError("Unwrapped DEK has wrong length")
            return dek
    raise NSP2SealedError("Wrong passphrase for this sealed container") from last_exc


def _build_keyslots_json(
    dek: bytes,
    header_bytes: bytes,
    passphrase: str,
    *,
    m_cost_kib: int = 65536,
    t_cost: int = 3,
    p_cost: int = 1,
    version: int = 19,
    salt: bytes | None = None,
    nonce: bytes | None = None,
) -> tuple[bytes, dict]:
    """Build the KeySlots JSON and return ``(slot_aad_bytes, slot_data)``."""
    salt = os.urandom(SALT_BYTES) if salt is None else salt
    nonce = os.urandom(NONCE_SIZE) if nonce is None else nonce
    if len(salt) != SALT_BYTES or len(nonce) != NONCE_SIZE:
        raise ValueError("Bad KeySlot salt/nonce length")

    kek = argon2.low_level.hash_secret_raw(
        passphrase_bytes(passphrase),
        salt,
        time_cost=t_cost,
        memory_cost=m_cost_kib,
        parallelism=p_cost,
        hash_len=DEK_BYTES,
        type=argon2.low_level.Type.ID,
        version=version,
    )

    # Slot AAD — strictly 82 bytes
    slot_aad = (
        header_bytes[:HEADER_SIZE]
        + b"nsp2:slot:argon2id"
        + struct.pack("<IIII", version, m_cost_kib, t_cost, p_cost)
        + salt
    )
    assert len(slot_aad) == 82, f"slot_aad len {len(slot_aad)} != 82"

    ct_and_tag = ChaCha20Poly1305(kek).encrypt(nonce, dek, slot_aad)
    assert len(ct_and_tag) == 48, f"ct+tag len {len(ct_and_tag)} != 48"

    slots_json = json.dumps(
        {
            "version": 1,
            "slots": [
                {
                    "slot_id": 0,
                    "type": "argon2id",
                    "kdf": {
                        "version": version,
                        "m_cost_kib": m_cost_kib,
                        "t_cost": t_cost,
                        "p_cost": p_cost,
                    },
                    # Outside `kdf` and the slot AAD on purpose: it only picks which
                    # spelling to derive from, and a wrong value just fails to open.
                    **({"pass_norm": PASS_NORM_NFC} if PASS_NORM_NFC else {}),
                    "salt_b64": encode_b64(salt).rstrip("="),
                    "nonce_b64": encode_b64(nonce).rstrip("="),
                    "wrapped_dek_b64": encode_b64(ct_and_tag).rstrip("="),
                }
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")

    return slot_aad, slots_json


# ---------------------------------------------------------------------------
# Streaming writer — NspWriter
# ---------------------------------------------------------------------------

_CHUNK_WRITE = STREAM_CHUNK_SIZE

# A zstd-compressed blob must be deduplicated by raw SHA-256, which means the
# whole *text* resource is read before it is written. Text is small by nature;
# this ceiling keeps a pathological HTML/JSON response from becoming the OOM.
_TEXT_MAX_BYTES: int = 256 * 1024 * 1024


def _read_stream_all(stream: BinaryIO) -> bytes:
    """Read a text stream into RAM, refusing a pathologically large one."""
    buf = bytearray()
    while True:
        chunk = stream.read(_CHUNK_WRITE)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > _TEXT_MAX_BYTES:
            raise NSP2Error(f"Compressed resource exceeds {_TEXT_MAX_BYTES} bytes")
    return bytes(buf)


def _read_full(stream: BinaryIO, size: int) -> bytes:
    """Read exactly *size* bytes, or fewer only at end of stream.

    ``read(n)`` may legally return less than *n* (sockets, pipes, buffered
    adapters). A sealed blob's chunks sit at a fixed ``chunk_size + 16`` stride
    on disk, so every chunk except the last must be full: a short read sealed as
    a chunk would shift every later offset and fail authentication in readers.
    """
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        piece = stream.read(remaining)
        if not piece:
            break
        parts.append(piece)
        remaining -= len(piece)
    return parts[0] if len(parts) == 1 else b"".join(parts)


class NspWriter:
    """Streaming NSP2 writer — writes directly to a file-like object on disk.

    Parameters
    ----------
    file_obj : BinaryIO
        A seekable file object (typically a tempfile) open for writing.
    sealed : bool
        If ``True`` use sealed mode (Argon2id + ChaCha20-Poly1305).
    passphrase : str, optional
        Required when ``sealed=True``.
    padded : bool | None
        If ``True``, pad the Data Region to 256 KiB alignment. Defaults to
        ``True`` for sealed containers (maximum privacy) and ``False`` otherwise.
    m_cost_kib, t_cost, p_cost : int
        Argon2id parameters (sealed only).
    container_id : bytes | None
        Fixed 16-byte container ID (for rekey / golden vectors). Auto-generated
        if ``None``.
    dek, index_salt, slot_salt, slot_nonce : bytes | None
        Deterministic inputs for golden vectors. Production callers leave them
        unset so every container gets fresh randomness.
    padding_source : Callable[[int], bytes] | None
        Padding-byte generator. Defaults to :func:`os.urandom`; golden fixtures
        inject a deterministic function so regenerating them is reproducible.
    """

    def __init__(
        self,
        file_obj: BinaryIO,
        sealed: bool = False,
        passphrase: str | None = None,
        padded: bool | None = None,
        m_cost_kib: int = 65536,
        t_cost: int = 3,
        p_cost: int = 1,
        container_id: bytes | None = None,
        *,
        dek: bytes | None = None,
        index_salt: bytes | None = None,
        slot_salt: bytes | None = None,
        slot_nonce: bytes | None = None,
        padding_source: Callable[[int], bytes] | None = None,
    ) -> None:
        self._f = file_obj
        self._sealed = sealed
        self._passphrase = passphrase
        self._padded = sealed if padded is None else padded
        self._m_cost_kib = m_cost_kib
        self._t_cost = t_cost
        self._p_cost = p_cost

        if sealed and not passphrase:
            raise ValueError("passphrase is required for sealed mode")

        self._container_id = container_id or os.urandom(CONTAINER_ID_BYTES)
        if len(self._container_id) != CONTAINER_ID_BYTES:
            raise ValueError(f"container_id must be {CONTAINER_ID_BYTES} bytes")
        self._blob_counter: int = 0
        self._blob_metas: list[_BlobMeta] = []
        self._entries: list[_EntryMeta] = []
        self._sha_to_id: dict[str, int] = {}
        self._pos: int = HEADER_SIZE

        self._index_salt = index_salt
        self._slot_salt = slot_salt
        self._slot_nonce = slot_nonce
        self._padding_source = padding_source or os.urandom

        flags = FLAG_SEALED if sealed else 0
        if self._padded:
            flags |= FLAG_PADDED
        self._flags = flags

        self._header = build_header(flags, self._container_id)
        self._f.write(self._header)

        self._dek: bytes | None = None
        if sealed:
            self._dek = dek or os.urandom(DEK_BYTES)
            if len(self._dek) != DEK_BYTES:
                raise ValueError(f"dek must be {DEK_BYTES} bytes")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def add_blob(
        self,
        url: str,
        stream_or_bytes: bytes | bytearray | memoryview | BinaryIO | Iterable[bytes],
        mime: str = "application/octet-stream",
        rtype: str = "text",
    ) -> None:
        """Add one resource to the container.

        ``compression == "none"`` resources are read in 64 KiB chunks and
        written (or sealed) immediately; the raw SHA-256 is computed on the
        fly, so a multi-gigabyte video never enters RAM. Deduplication by
        content applies to in-memory bytes; a stream is written once.

        ``compression == "zstd"`` resources (text) are read whole so their raw
        SHA-256 can key the dedup map before anything is written.
        """
        if not isinstance(url, str) or not url:
            raise ValueError("NSP2 resource URL must be a non-empty string")
        compression = COMPRESSION_ZSTD if _should_compress(mime) else COMPRESSION_NONE
        layer = "runtime" if url.startswith("/static/") else "content"

        if isinstance(stream_or_bytes, (bytes, bytearray, memoryview)):
            data = bytes(stream_or_bytes)
            self._add_bytes(url, data, mime, rtype, layer, compression)
            return

        if compression == COMPRESSION_ZSTD:
            data = _read_stream_all(stream_or_bytes)  # type: ignore[arg-type]
            self._add_bytes(url, data, mime, rtype, layer, compression)
            return

        self._add_uncompressed_stream(url, stream_or_bytes, mime, rtype, layer)

    def finish(self, package_info: dict) -> int:
        """Finalize the NSP2 container and return total file size.

        Writes: padding (if padded) → Index Block → KeySlots (if sealed) → Footer.
        Footer is always the last 72 bytes.
        """
        index_json = _build_index_json(package_info, self._blob_metas, self._entries)
        index_bytes = json.dumps(index_json, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        index_compressed = _ZSTD_COMPRESSOR.compress(index_bytes)

        # Padding first: index_offset must be the aligned *file offset*.
        if self._padded:
            target = math.ceil(self._pos / PADDED_ALIGNMENT) * PADDED_ALIGNMENT
            if target > self._pos:
                pad_len = target - self._pos
                padding = self._padding_source(pad_len)
                if len(padding) != pad_len:
                    raise NSP2Error(f"padding_source returned {len(padding)} bytes, expected {pad_len}")
                self._write(padding)

        index_offset = self._pos
        index_len = len(index_compressed)

        if self._sealed:
            assert self._dek is not None and self._passphrase is not None
            index_salt = self._index_salt or os.urandom(INDEX_SALT_BYTES)
            _, keyslots_bytes = _build_keyslots_json(
                self._dek,
                self._header,
                self._passphrase,
                m_cost_kib=self._m_cost_kib,
                t_cost=self._t_cost,
                p_cost=self._p_cost,
                salt=self._slot_salt,
                nonce=self._slot_nonce,
            )
            keyslots_len = len(keyslots_bytes)
            index_enc_len = index_len + 16  # AEAD tag
            keyslots_offset = index_offset + index_enc_len

            footer = build_footer(
                index_offset=index_offset,
                index_len=index_enc_len,
                keyslots_offset=keyslots_offset,
                keyslots_len=keyslots_len,
                flags=self._flags,
                index_hash_or_salt=index_salt,
            )
            index_key = _hkdf_index_key(self._dek, self._container_id, index_salt)
            aad = self._header + footer
            assert len(aad) == 104
            index_encrypted = ChaCha20Poly1305(index_key).encrypt(INDEX_NONCE, index_compressed, aad)

            self._write(index_encrypted)
            self._write(keyslots_bytes)
            self._write(footer)
            total = keyslots_offset + keyslots_len + FOOTER_SIZE
        else:
            footer = build_footer(
                index_offset=index_offset,
                index_len=index_len,
                keyslots_offset=0,
                keyslots_len=0,
                flags=self._flags,
                index_hash_or_salt=hashlib.sha256(index_compressed).digest(),
            )
            self._write(index_compressed)
            self._write(footer)
            total = index_offset + index_len + FOOTER_SIZE

        self._f.flush()
        if self._f.tell() != total:
            raise NSP2Error(f"Container size mismatch: wrote {self._f.tell()}, expected {total}")
        return total

    # ------------------------------------------------------------------
    # Internal writing
    # ------------------------------------------------------------------

    def _write(self, data: bytes) -> None:
        self._f.write(data)
        self._pos += len(data)

    def _alloc_blob(self, raw_sha: str) -> int:
        blob_id = self._blob_counter
        self._blob_counter += 1
        self._sha_to_id[raw_sha] = blob_id
        return blob_id

    def _record_entry(self, url: str, blob_id: int, mime: str, rtype: str, layer: str) -> None:
        self._entries.append(_EntryMeta(url, blob_id, mime, rtype, layer))

    def _add_bytes(
        self,
        url: str,
        data: bytes,
        mime: str,
        rtype: str,
        layer: str,
        compression: str,
    ) -> None:
        raw_sha = hashlib.sha256(data).hexdigest()
        existing = self._sha_to_id.get(raw_sha)
        if existing is not None:
            self._record_entry(url, existing, mime, rtype, layer)
            return

        blob_id = self._alloc_blob(raw_sha)
        offset = self._pos
        encoded = _compress(data, compression) if compression == COMPRESSION_ZSTD else data
        if self._sealed:
            self._write_sealed_bytes(blob_id, encoded)
        else:
            self._write_unsealed_bytes(encoded)
        self._blob_metas.append(
            _BlobMeta(
                id=blob_id,
                offset=offset,
                stored_len=self._pos - offset,
                encoded_len=len(encoded),
                raw_len=len(data),
                compression=compression,
                chunk_size=CHUNK_SIZE_SEALED if self._sealed else 0,
                sha256=raw_sha,
            )
        )
        self._record_entry(url, blob_id, mime, rtype, layer)

    def _add_uncompressed_stream(
        self,
        url: str,
        stream: BinaryIO | Iterable[bytes],
        mime: str,
        rtype: str,
        layer: str,
    ) -> None:
        """Stream an uncompressible resource without buffering it in RAM."""
        blob_id = self._blob_counter
        self._blob_counter += 1
        offset = self._pos
        hasher = hashlib.sha256()
        raw_len = 0

        if self._sealed:
            if not hasattr(stream, "read"):
                raise NSP2Error("A sealed streaming blob requires a readable binary stream")
            key = self._blob_key(blob_id)
            chunk_index = 0
            current = _read_full(stream, CHUNK_SIZE_SEALED)
            while True:
                nxt = _read_full(stream, CHUNK_SIZE_SEALED)
                if not nxt:
                    self._write(_seal_chunk(key, chunk_index, current, self._container_id, blob_id, True))
                    hasher.update(current)
                    raw_len += len(current)
                    break
                self._write(_seal_chunk(key, chunk_index, current, self._container_id, blob_id, False))
                hasher.update(current)
                raw_len += len(current)
                chunk_index += 1
                current = nxt
        elif hasattr(stream, "read"):
            while True:
                chunk = stream.read(_CHUNK_WRITE)
                if not chunk:
                    break
                self._write(chunk)
                hasher.update(chunk)
                raw_len += len(chunk)
        else:
            for chunk in stream:  # type: ignore[union-attr]
                if not chunk:
                    continue
                self._write(chunk)
                hasher.update(chunk)
                raw_len += len(chunk)

        encoded_len = raw_len  # compression == "none"
        self._blob_metas.append(
            _BlobMeta(
                id=blob_id,
                offset=offset,
                stored_len=self._pos - offset,
                encoded_len=encoded_len,
                raw_len=raw_len,
                compression=COMPRESSION_NONE,
                chunk_size=CHUNK_SIZE_SEALED if self._sealed else 0,
                sha256=hasher.hexdigest(),
            )
        )
        self._record_entry(url, blob_id, mime, rtype, layer)

    def _write_unsealed_bytes(self, data: bytes) -> None:
        view = memoryview(data)
        for start in range(0, len(view), _CHUNK_WRITE):
            self._write(bytes(view[start : start + _CHUNK_WRITE]))

    def _write_sealed_bytes(self, blob_id: int, data: bytes) -> None:
        key = self._blob_key(blob_id)
        num_chunks = math.ceil(len(data) / CHUNK_SIZE_SEALED) if data else 1
        for ci in range(num_chunks):
            start = ci * CHUNK_SIZE_SEALED
            pt = data[start : start + CHUNK_SIZE_SEALED] if data else b""
            self._write(_seal_chunk(key, ci, pt, self._container_id, blob_id, ci == num_chunks - 1))

    def _blob_key(self, blob_id: int) -> bytes:
        if self._dek is None:
            raise NSP2Error("Not a sealed container")
        return _hkdf_blob_key(self._dek, self._container_id, blob_id)


# ---------------------------------------------------------------------------
# Public API — convenience wrappers
# ---------------------------------------------------------------------------


def _writer_options(
    sealed: bool,
    padded: bool | None,
    m_cost_kib: int,
    t_cost: int,
    p_cost: int,
) -> dict:
    return {
        "sealed": sealed,
        "padded": sealed if padded is None else padded,
        "m_cost_kib": m_cost_kib,
        "t_cost": t_cost,
        "p_cost": p_cost,
    }


def create_package(
    resources: list[dict],
    package_info: dict,
    sealed: bool = False,
    passphrase: str | None = None,
    padded: bool | None = None,
    m_cost_kib: int = 65536,
    t_cost: int = 3,
    p_cost: int = 1,
) -> bytes:
    """High-level entry point: build an NSP2 container in memory.

    A thin wrapper over :class:`NspWriter` for tests and small packages; the
    production path builds straight to a tempfile (``create_package_streaming``).
    """
    if sealed and not passphrase:
        raise ValueError("passphrase is required for sealed mode")

    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as tf:
        writer = NspWriter(
            tf,
            passphrase=passphrase,
            **_writer_options(sealed, padded, m_cost_kib, t_cost, p_cost),
        )
        for res in resources:
            writer.add_blob(
                url=res["url"],
                stream_or_bytes=res["content"],
                mime=res.get("mime", "application/octet-stream"),
                rtype=res.get("type", "text"),
            )
        writer.finish(package_info)
        tf.seek(0)
        return tf.read()


def create_package_streaming(
    resources: list[dict],
    package_info: dict,
    sealed: bool = False,
    passphrase: str | None = None,
    padded: bool | None = None,
    m_cost_kib: int = 65536,
    t_cost: int = 3,
    p_cost: int = 1,
) -> BinaryIO:
    """Build NSP2 and stream it to a real tempfile on disk.

    Returns a seekable binary file positioned at byte 0. Caller must
    ``.close()`` when done.
    """
    if sealed and not passphrase:
        raise ValueError("passphrase is required for sealed mode")

    tf = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    try:
        writer = NspWriter(
            tf,
            passphrase=passphrase,
            **_writer_options(sealed, padded, m_cost_kib, t_cost, p_cost),
        )
        for res in resources:
            writer.add_blob(
                url=res["url"],
                stream_or_bytes=res["content"],
                mime=res.get("mime", "application/octet-stream"),
                rtype=res.get("type", "text"),
            )
        writer.finish(package_info)
        tf.seek(0)
        return tf
    except Exception:
        tf.close()
        raise


# ---------------------------------------------------------------------------
# rekey_nsp2 — re-wrap the DEK and re-encrypt the Index Block
# ---------------------------------------------------------------------------


def _read_footer_at(source: BinaryIO, total_size: int) -> tuple[bytes, dict]:
    if total_size < HEADER_SIZE + FOOTER_SIZE:
        raise NSP2RekeyError("Source is too short to be an NSP2 container")
    source.seek(total_size - FOOTER_SIZE)
    footer_raw = source.read(FOOTER_SIZE)
    if len(footer_raw) != FOOTER_SIZE:
        raise NSP2RekeyError("Could not read the footer")
    try:
        return footer_raw, parse_footer(footer_raw)
    except NSP2Error as exc:
        raise NSP2RekeyError(str(exc)) from exc


def rekey_nsp2(
    source: BinaryIO,
    destination: BinaryIO,
    old_passphrase: str,
    new_passphrase: str,
    *,
    m_cost_kib: int | None = None,
    t_cost: int | None = None,
    p_cost: int | None = None,
) -> int:
    """Re-wrap the DEK and re-encrypt the Index Block with a new passphrase.

    The Data Region is copied verbatim (no re-encryption). File layout is
    untouched up to ``index_offset``; the new KeySlots and Footer follow a
    freshly encrypted Index Block, with the Footer always at EOF - 72.

    Returns the new total size.
    """
    header = source.read(HEADER_SIZE)
    if len(header) != HEADER_SIZE:
        raise NSP2RekeyError("Source too short for header")
    try:
        fmt_ver, flags, container_id = parse_header(header)
    except NSP2Error as exc:
        raise NSP2RekeyError(str(exc)) from exc
    if fmt_ver != FORMAT_VERSION:
        raise NSP2RekeyError(f"Unsupported format version: {fmt_ver}")
    if not (flags & FLAG_SEALED):
        raise NSP2RekeyError("Can only rekey sealed containers")

    source.seek(0, os.SEEK_END)
    total_size = source.tell()
    old_footer_raw, old_footer = _read_footer_at(source, total_size)
    if old_footer["format_version"] != fmt_ver or old_footer["flags"] != flags:
        raise NSP2RekeyError("Header/Footer disagreement")

    index_offset = old_footer["index_offset"]
    index_len = old_footer["index_len"]
    keyslots_offset = old_footer["keyslots_offset"]
    keyslots_len = old_footer["keyslots_len"]
    if not (HEADER_SIZE <= index_offset and index_offset + index_len <= total_size - FOOTER_SIZE):
        raise NSP2RekeyError("Index Block is outside the file")
    if not (
        index_offset + index_len <= keyslots_offset
        and keyslots_offset + keyslots_len <= total_size - FOOTER_SIZE
    ):
        raise NSP2RekeyError("KeySlots are outside the file")

    source.seek(keyslots_offset)
    old_keyslots = source.read(keyslots_len)
    if len(old_keyslots) != keyslots_len:
        raise NSP2RekeyError("Could not read KeySlots")
    try:
        old_slots = validate_keyslots(old_keyslots)
        old_slot = old_slots[0]
        dek = unwrap_dek_from_keyslots(old_keyslots, header, old_passphrase)
    except NSP2SealedError as exc:
        raise NSP2RekeyError(str(exc)) from exc

    new_m = old_slot.m_cost_kib if m_cost_kib is None else m_cost_kib
    new_t = old_slot.t_cost if t_cost is None else t_cost
    new_p = old_slot.p_cost if p_cost is None else p_cost

    # Read and decrypt the old Index Block. It is already zstd-compressed;
    # rekey only re-encrypts it (no decompression/recompression).
    source.seek(index_offset)
    old_index_encrypted = source.read(index_len)
    if len(old_index_encrypted) != index_len:
        raise NSP2RekeyError("Could not read the Index Block")
    old_index_key = _hkdf_index_key(dek, container_id, old_footer["index_hash_or_salt"])
    try:
        zstd_index = ChaCha20Poly1305(old_index_key).decrypt(
            INDEX_NONCE,
            old_index_encrypted,
            header + old_footer_raw,
        )
    except InvalidTag as exc:
        raise NSP2RekeyError("Index block decryption failed during rekey") from exc

    # Header + Data Region are copied byte-for-byte.
    source.seek(0)
    remaining = index_offset
    while remaining > 0:
        chunk = source.read(min(_CHUNK_WRITE, remaining))
        if not chunk:
            raise NSP2RekeyError("Source truncated while copying the Data Region")
        destination.write(chunk)
        remaining -= len(chunk)
    if destination.tell() != index_offset:
        raise NSP2RekeyError("Destination did not start at the container beginning")

    _, new_keyslots = _build_keyslots_json(
        dek,
        header,
        new_passphrase,
        m_cost_kib=new_m,
        t_cost=new_t,
        p_cost=new_p,
    )
    new_index_salt = os.urandom(INDEX_SALT_BYTES)
    new_index_len = len(zstd_index) + 16
    new_keyslots_offset = index_offset + new_index_len
    new_keyslots_len = len(new_keyslots)

    new_footer = build_footer(
        index_offset=index_offset,
        index_len=new_index_len,
        keyslots_offset=new_keyslots_offset,
        keyslots_len=new_keyslots_len,
        flags=flags,
        index_hash_or_salt=new_index_salt,
    )
    new_index_key = _hkdf_index_key(dek, container_id, new_index_salt)
    new_index_encrypted = ChaCha20Poly1305(new_index_key).encrypt(
        INDEX_NONCE,
        zstd_index,
        header + new_footer,
    )

    # Spec order: Index → KeySlots → Footer (the Footer is literally last).
    destination.write(new_index_encrypted)
    destination.write(new_keyslots)
    destination.write(new_footer)
    destination.flush()
    return new_keyslots_offset + new_keyslots_len + FOOTER_SIZE


def rekey_nsp2_file(
    path: str | os.PathLike[str],
    old_passphrase: str,
    new_passphrase: str,
    *,
    m_cost_kib: int | None = None,
    t_cost: int | None = None,
    p_cost: int | None = None,
) -> int:
    """Rekey an NSP2 file in-place (tmp in the same directory + fsync + replace)."""
    target = Path(path)
    tmp_path = target.with_name(target.name + ".tmp")
    try:
        with target.open("rb") as src, tmp_path.open("wb") as dst:
            total = rekey_nsp2(
                src,
                dst,
                old_passphrase,
                new_passphrase,
                m_cost_kib=m_cost_kib,
                t_cost=t_cost,
                p_cost=p_cost,
            )
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp_path, target)
        _fsync_directory(target.parent)
        return total
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _fsync_directory(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Inspect (sealed: metadata only, no passphrase)
# ---------------------------------------------------------------------------


def inspect_nsp2(file_obj: BinaryIO) -> dict:
    """Inspect an NSP2 file without reading it all into RAM.

    For sealed: returns ``container_id``, ``flags``, ``file_size`` and
    ``kdf_params`` — never the passphrase or the index.
    For unsealed: those plus ``blob_count`` and ``entry_count``.

    Returns a plain dict (never raises on bad data — returns ``{"error": ...}``).
    """
    try:
        file_obj.seek(0)
        header = file_obj.read(HEADER_SIZE)
        if len(header) != HEADER_SIZE:
            return {"error": "file too short"}
        fmt_ver, flags, container_id = parse_header(header)
        if fmt_ver != FORMAT_VERSION:
            return {"error": f"unsupported format version: {fmt_ver}"}

        file_obj.seek(0, os.SEEK_END)
        total_size = file_obj.tell()
        _, footer = _read_footer_at(file_obj, total_size)
        if footer["format_version"] != fmt_ver or footer["flags"] != flags:
            return {"error": "header/footer disagreement"}

        result: dict = {
            "format_version": fmt_ver,
            "container_id": container_id.hex(),
            "flags": flags,
            "file_size": total_size,
            "is_sealed": bool(flags & FLAG_SEALED),
        }

        if flags & FLAG_SEALED:
            ks_offset = footer["keyslots_offset"]
            ks_len = footer["keyslots_len"]
            if ks_len > 0 and ks_len <= KEYSLOTS_MAX_LEN:
                file_obj.seek(ks_offset)
                slots = validate_keyslots(file_obj.read(ks_len))
                first = slots[0]
                result["kdf_params"] = {
                    "version": first.version,
                    "m_cost_kib": first.m_cost_kib,
                    "t_cost": first.t_cost,
                    "p_cost": first.p_cost,
                }
                result["slot_count"] = len(slots)
        else:
            idx_off = footer["index_offset"]
            idx_len = footer["index_len"]
            if idx_len > 0 and idx_len <= INDEX_MAX_LEN:
                file_obj.seek(idx_off)
                raw_idx = file_obj.read(idx_len)
                if hashlib.sha256(raw_idx).digest() == footer["index_hash_or_salt"]:
                    decompressed = _ZSTD_DECOMPRESSOR.decompress(raw_idx)
                    idx_json = json.loads(decompressed.decode("utf-8"))
                    if not isinstance(idx_json, dict):
                        return {"error": "unsealed Index must be a JSON object"}
                    # Unsealed containers can be inspected without a secret;
                    # expose their verified Index as specified. Sealed Index
                    # contents are deliberately never returned by inspect.
                    result["index"] = idx_json
                    result["blob_count"] = len(idx_json.get("blobs", []))
                    result["entry_count"] = len(idx_json.get("entries", []))
        return result

    except Exception as exc:
        return {"error": str(exc)}


__all__ = [
    "CHUNK_SIZE_SEALED",
    "COMPRESSION_NONE",
    "COMPRESSION_ZSTD",
    "CONTAINER_ID_BYTES",
    "DEK_BYTES",
    "FLAG_PADDED",
    "FLAG_SEALED",
    "FOOTER_SIZE",
    "FORMAT_VERSION",
    "HEADER_SIZE",
    "INDEX_MAX_LEN",
    "KEYSLOTS_MAX_LEN",
    "MAGIC_FOOTER",
    "MAGIC_WRITE",
    "NONCE_SIZE",
    "PADDED_ALIGNMENT",
    "SALT_BYTES",
    "NSP2Error",
    "NSP2RekeyError",
    "NSP2SealedError",
    "NSP2UnsealedError",
    "NspWriter",
    "build_footer",
    "build_header",
    "create_package",
    "create_package_streaming",
    "inspect_nsp2",
    "parse_footer",
    "parse_header",
    "passphrase_bytes",
    "rekey_nsp2",
    "rekey_nsp2_file",
    "unwrap_dek_from_keyslots",
    "validate_keyslots",
]
