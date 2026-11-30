"""NSP v2 format — comprehensive roundtrip, range, tamper, DoS and rekey tests.

Coverage:
- unsealed roundtrip (zstd + none + dedup + empty blob, padded on and off)
- sealed roundtrip (Argon2id + HKDF + chunked ChaCha20 + default padding)
- empty sealed blob (0 raw bytes, 16-byte tag-only chunk) and its tamper check
- sealed Range reads starting inside a chunk, across 0→1→2, and the tail
- tamper tests: header / footer / flags / index / data chunk / chunk swap /
  truncated chunk / KeySlots — every one must fail closed
- DoS: m_cost_kib = 4 000 000 → instant refusal BEFORE Argon2id
- rekey(): new passphrase works (including Range), old one fails, footer at EOF
- HTTP Range: 206 with exactly the requested bytes and Content-Range
- Golden fixtures under ``tests/fixtures/nsp2/``
"""

import hashlib
import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from starlette.requests import Request

from app.core.nsp2 import (
    CHUNK_SIZE_SEALED,
    FLAG_PADDED,
    FLAG_SEALED,
    FOOTER_SIZE,
    FORMAT_VERSION,
    HEADER_SIZE,
    MAGIC_FOOTER,
    NSP2Error,
    NSP2RekeyError,
    NSP2SealedError,
    NspWriter,
    create_package,
    inspect_nsp2,
    parse_footer,
    parse_header,
    rekey_nsp2,
    rekey_nsp2_file,
    unwrap_dek_from_keyslots,
)
from app.core.nsp2_reader import NSP2Container, open_nsp2, read_blob
from app.core.packages_router import download_package_nsp

FIXTURES = Path(__file__).parent / "fixtures" / "nsp2"
PASSPHRASE = "test-passphrase-nsp2"
KDF_PARAMS_SEALED = {"m_cost_kib": 16384, "t_cost": 1, "p_cost": 1}

_LARGE_BIN = bytes((i * 37 + 11) % 256 for i in range(160 * 1024 + 123))
_LARGE_HTML = b"<html><head><title>Test</title></head><body>" + b"xyz" * (60 * 1024) + b"</body></html>"
_SMALL_CSS = b"body{margin:0;padding:0;font-family:sans-serif;}"
_SMALL_JS = b"const Miku=()=>{console.log('hello')}"
_SMALL_JSON = json.dumps({"schema_version": 2, "package": {"id": "test"}}).encode("utf-8")
_EMPTY_BIN = b""


def _make_resources() -> list[dict]:
    return [
        {"url": "/index.html", "content": _LARGE_HTML, "mime": "text/html; charset=utf-8", "type": "html"},
        {"url": "/static/style.css", "content": _SMALL_CSS, "mime": "text/css; charset=utf-8", "type": "css"},
        {"url": "/static/app.js", "content": _SMALL_JS, "mime": "application/javascript", "type": "js"},
        {"url": "/meta.json", "content": _SMALL_JSON, "mime": "application/json", "type": "json"},
        {"url": "/big.bin", "content": _LARGE_BIN, "mime": "application/octet-stream", "type": "binary"},
        {"url": "/empty.bin", "content": _EMPTY_BIN, "mime": "application/octet-stream", "type": "binary"},
        {"url": "/dup.css", "content": _SMALL_CSS, "mime": "text/css", "type": "css"},
    ]


def _package_info() -> dict:
    return {
        "schema_version": 2,
        "package": {
            "id": "test_pkg",
            "title": "Test Package",
            "revision": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "origin": "https://test.local",
            "root_url": "/dashboard?package_id=test_pkg",
            "module": {"id": "test", "title": "Test", "root_url": "/test"},
        },
        "runtime": {"embedded": True, "sha256": ""},
    }


def _entry(container: NSP2Container, url: str) -> dict:
    return next(e for e in container.index["entries"] if e["url"] == url)


def _read_all(container: NSP2Container, payload: bytes) -> dict[str, bytes]:
    result = {}
    fobj = io.BytesIO(payload)
    for entry in container.index["entries"]:
        blob_meta = container.blob_metas[entry["blob_id"]]
        result[entry["url"]] = read_blob(fobj, blob_meta, container.container_id, dek=container.dek)
    return result


def _assert_all_readable(test: unittest.TestCase, payload: bytes, passphrase: str | None) -> NSP2Container:
    container = open_nsp2(io.BytesIO(payload), passphrase=passphrase)
    recovered = _read_all(container, payload)
    for resource in _make_resources():
        test.assertEqual(resource["content"], recovered[resource["url"]], resource["url"])
    return container


# ---------------------------------------------------------------------------
# Unsealed
# ---------------------------------------------------------------------------


class UnsealedRoundtripTests(unittest.TestCase):
    def test_roundtrip_padded_and_unpadded(self):
        for padded in (False, True):
            with self.subTest(padded=padded):
                payload = create_package(_make_resources(), _package_info(), sealed=False, padded=padded)
                fmt_ver, flags, _cid = parse_header(payload[:HEADER_SIZE])
                self.assertEqual(FORMAT_VERSION, fmt_ver)
                self.assertEqual(FLAG_PADDED if padded else 0, flags)

                footer = parse_footer(payload[-FOOTER_SIZE:])
                self.assertEqual(flags, footer["flags"])
                self.assertEqual(0, footer["keyslots_offset"])
                self.assertEqual(0, footer["keyslots_len"])
                self.assertEqual(len(payload), footer["index_offset"] + footer["index_len"] + FOOTER_SIZE)
                if padded:
                    self.assertEqual(0, footer["index_offset"] % 262144)
                self.assertEqual(MAGIC_FOOTER, payload[-4:])
                _assert_all_readable(self, payload, None)

    def test_compression_and_dedup(self):
        payload = create_package(_make_resources(), _package_info(), sealed=False, padded=False)
        container = open_nsp2(io.BytesIO(payload))
        html = container.blob_metas[_entry(container, "/index.html")["blob_id"]]
        binary = container.blob_metas[_entry(container, "/big.bin")["blob_id"]]
        self.assertEqual("zstd", html["compression"])
        self.assertEqual("none", binary["compression"])
        self.assertLess(html["stored_len"], html["raw_len"])
        self.assertEqual(binary["raw_len"], binary["encoded_len"])

        css_id = _entry(container, "/static/style.css")["blob_id"]
        dup_id = _entry(container, "/dup.css")["blob_id"]
        self.assertEqual(css_id, dup_id)

    def test_empty_blob(self):
        resources = [
            {"url": "/empty.bin", "content": b"", "mime": "application/octet-stream", "type": "binary"}
        ]
        payload = create_package(resources, _package_info(), sealed=False, padded=False)
        container = open_nsp2(io.BytesIO(payload))
        blob_meta = container.blob_metas[0]
        self.assertEqual(0, blob_meta["stored_len"])
        self.assertEqual(b"", read_blob(io.BytesIO(payload), blob_meta, container.container_id))


# ---------------------------------------------------------------------------
# Sealed
# ---------------------------------------------------------------------------


class SealedRoundtripTests(unittest.TestCase):
    def test_roundtrip_defaults_to_padded(self):
        payload = create_package(
            _make_resources(),
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            **KDF_PARAMS_SEALED,
        )
        flags = parse_header(payload[:HEADER_SIZE])[1]
        self.assertEqual(FLAG_SEALED | FLAG_PADDED, flags)
        footer = parse_footer(payload[-FOOTER_SIZE:])
        self.assertEqual(flags, footer["flags"])
        self.assertEqual(0, footer["index_offset"] % 262144)
        self.assertGreater(footer["keyslots_len"], 0)
        self.assertGreaterEqual(footer["keyslots_offset"], footer["index_offset"] + footer["index_len"])
        self.assertEqual(len(payload), footer["keyslots_offset"] + footer["keyslots_len"] + FOOTER_SIZE)
        container = _assert_all_readable(self, payload, PASSPHRASE)
        self.assertTrue(container.is_sealed)
        self.assertTrue(container.is_padded)
        self.assertEqual(32, len(container.dek or b""))

    def test_padding_can_be_disabled(self):
        payload = create_package(
            [{"url": "/x.html", "content": b"<html>", "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        self.assertEqual(FLAG_SEALED, parse_header(payload[:HEADER_SIZE])[1])

    def test_empty_blob_is_one_authenticated_tag(self):
        resources = [
            {"url": "/empty.bin", "content": b"", "mime": "application/octet-stream", "type": "binary"}
        ]
        payload = create_package(
            resources,
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        container = open_nsp2(io.BytesIO(payload), passphrase=PASSPHRASE)
        blob_meta = container.blob_metas[0]
        self.assertEqual(0, blob_meta["raw_len"])
        self.assertEqual(0, blob_meta["encoded_len"])
        self.assertEqual(16, blob_meta["stored_len"])
        self.assertEqual(
            b"", read_blob(io.BytesIO(payload), blob_meta, container.container_id, dek=container.dek)
        )

        tampered = bytearray(payload)
        tampered[blob_meta["offset"]] ^= 0x01  # the Poly1305 tag of the empty chunk
        with self.assertRaises(NSP2SealedError):
            read_blob(
                io.BytesIO(bytes(tampered)),
                blob_meta,
                container.container_id,
                dek=container.dek,
            )

    def test_wrong_passphrase(self):
        payload = create_package(
            [{"url": "/x.html", "content": b"<html>", "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            **KDF_PARAMS_SEALED,
        )
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(payload), passphrase="wrong-pass")
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(payload))

    def test_inspect_returns_verified_unsealed_index(self):
        payload = create_package(_make_resources(), _package_info(), sealed=False)
        info = inspect_nsp2(io.BytesIO(payload))
        self.assertIn("index", info)
        self.assertTrue(info["index"]["entries"])
        self.assertNotIn("error", info)

    def test_inspect_returns_metadata_without_passphrase(self):
        payload = create_package(
            _make_resources(),
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        info = inspect_nsp2(io.BytesIO(payload))
        self.assertTrue(info["is_sealed"])
        self.assertEqual(FLAG_SEALED, info["flags"])
        self.assertEqual(16384, info["kdf_params"]["m_cost_kib"])
        self.assertNotIn("entries", info)
        self.assertNotIn("index", info)


# ---------------------------------------------------------------------------
# Sealed Range reads
# ---------------------------------------------------------------------------


class SealedRangeReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.resources = [
            {"url": "/big.bin", "content": _LARGE_BIN, "mime": "application/octet-stream", "type": "binary"},
        ]
        cls.payload = create_package(
            cls.resources,
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        cls.container = open_nsp2(io.BytesIO(cls.payload), passphrase=PASSPHRASE)
        cls.blob_meta = cls.container.blob_metas[0]

    def _read(self, start: int, length: int | None) -> bytes:
        return read_blob(
            io.BytesIO(self.payload),
            self.blob_meta,
            self.container.container_id,
            dek=self.container.dek,
            start=start,
            length=length,
        )

    def test_inside_first_chunk(self):
        self.assertEqual(_LARGE_BIN[1000:1100], self._read(1000, 100))

    def test_crossing_chunk_zero_to_two(self):
        start = CHUNK_SIZE_SEALED - 100
        length = 2 * CHUNK_SIZE_SEALED + 200
        self.assertEqual(_LARGE_BIN[start : start + length], self._read(start, length))

    def test_exact_chunk_boundary(self):
        start = CHUNK_SIZE_SEALED
        self.assertEqual(_LARGE_BIN[start : start + CHUNK_SIZE_SEALED], self._read(start, CHUNK_SIZE_SEALED))

    def test_last_ten_bytes(self):
        start = len(_LARGE_BIN) - 10
        self.assertEqual(_LARGE_BIN[-10:], self._read(start, 10))
        self.assertEqual(_LARGE_BIN[-10:], self._read(start, None))

    def test_range_past_end_is_clamped(self):
        self.assertEqual(_LARGE_BIN[-5:], self._read(len(_LARGE_BIN) - 5, 9999))
        self.assertEqual(b"", self._read(len(_LARGE_BIN), 10))

    def test_full_blob(self):
        self.assertEqual(_LARGE_BIN, self._read(0, None))

    def test_zstd_range(self):
        payload = create_package(
            [{"url": "/t.html", "content": _LARGE_HTML, "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        container = open_nsp2(io.BytesIO(payload), passphrase=PASSPHRASE)
        blob_meta = container.blob_metas[0]
        chunk = read_blob(
            io.BytesIO(payload),
            blob_meta,
            container.container_id,
            dek=container.dek,
            start=65500,
            length=3000,
        )
        self.assertEqual(_LARGE_HTML[65500:68500], chunk)


# ---------------------------------------------------------------------------
# Tamper detection
# ---------------------------------------------------------------------------


class TamperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = create_package(
            [
                {
                    "url": "/big.bin",
                    "content": _LARGE_BIN,
                    "mime": "application/octet-stream",
                    "type": "binary",
                },
                {
                    "url": "/x.html",
                    "content": b"<html>" + b"q" * 5000 + b"</html>",
                    "mime": "text/html",
                    "type": "html",
                },
                {"url": "/empty.bin", "content": b"", "mime": "application/octet-stream", "type": "binary"},
            ],
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        cls.container = open_nsp2(io.BytesIO(cls.payload), passphrase=PASSPHRASE)
        cls.footer = parse_footer(cls.payload[-FOOTER_SIZE:])

    def _copy(self) -> bytearray:
        return bytearray(self.payload)

    def test_tamper_header(self):
        payload = self._copy()
        payload[0] ^= 0xFF
        with self.assertRaises(NSP2Error):
            open_nsp2(io.BytesIO(bytes(payload)), passphrase=PASSPHRASE)

    def test_tamper_footer(self):
        payload = self._copy()
        payload[-FOOTER_SIZE + 8] ^= 0x01
        with self.assertRaises(NSP2Error):
            parse_footer(bytes(payload[-FOOTER_SIZE:]))
        with self.assertRaises(NSP2Error):
            open_nsp2(io.BytesIO(bytes(payload)), passphrase=PASSPHRASE)

    def test_flags_changed_only_in_header(self):
        payload = self._copy()
        # Header flags live at bytes 6..8; clear FLAG_SEALED (footer still says sealed).
        payload[6] ^= FLAG_SEALED
        with self.assertRaises(NSP2Error):
            open_nsp2(io.BytesIO(bytes(payload)), passphrase=PASSPHRASE)

    def test_tamper_sealed_index(self):
        payload = self._copy()
        payload[self.footer["index_offset"] + 3] ^= 0x01
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(bytes(payload)), passphrase=PASSPHRASE)

    def test_tamper_unsealed_index_sha(self):
        payload = create_package(
            [{"url": "/x.html", "content": b"<html>" * 100, "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=False,
            padded=False,
        )
        footer = parse_footer(payload[-FOOTER_SIZE:])
        tampered = bytearray(payload)
        tampered[footer["index_offset"] + 2] ^= 0x01
        with self.assertRaises(NSP2Error):
            open_nsp2(io.BytesIO(bytes(tampered)))

    def test_tamper_data_chunk(self):
        payload = self._copy()
        payload[self.container.blob_metas[0]["offset"] + 5] ^= 0x01
        with self.assertRaises(NSP2SealedError):
            read_blob(
                io.BytesIO(bytes(payload)),
                self.container.blob_metas[0],
                self.container.container_id,
                dek=self.container.dek,
            )

    def test_swap_two_chunks(self):
        payload = self._copy()
        blob = self.container.blob_metas[0]
        step = CHUNK_SIZE_SEALED + 16
        first = payload[blob["offset"] : blob["offset"] + step]
        second = payload[blob["offset"] + step : blob["offset"] + 2 * step]
        payload[blob["offset"] : blob["offset"] + step] = second
        payload[blob["offset"] + step : blob["offset"] + 2 * step] = first
        with self.assertRaises(NSP2SealedError):
            read_blob(
                io.BytesIO(bytes(payload)),
                blob,
                self.container.container_id,
                dek=self.container.dek,
                start=0,
                length=CHUNK_SIZE_SEALED * 2,
            )

    def test_truncated_last_chunk(self):
        payload = self._copy()
        # Drop the last byte of the padding-free data region.
        del payload[self.footer["index_offset"] - 1]
        with self.assertRaises(NSP2Error):
            open_nsp2(io.BytesIO(bytes(payload)), passphrase=PASSPHRASE)

    def test_tamper_keyslots(self):
        payload = self._copy()
        slot_byte = self.footer["keyslots_offset"] + self.footer["keyslots_len"] // 2
        payload[slot_byte] ^= 0x01
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(bytes(payload)), passphrase=PASSPHRASE)


# ---------------------------------------------------------------------------
# DoS protection
# ---------------------------------------------------------------------------


class DoSTests(unittest.TestCase):
    def test_massive_m_cost_rejected_before_argon2(self):
        payload = create_package(
            [{"url": "/x.html", "content": b"<html>", "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        header = payload[:HEADER_SIZE]
        footer = parse_footer(payload[-FOOTER_SIZE:])
        keyslots = json.loads(
            payload[footer["keyslots_offset"] : footer["keyslots_offset"] + footer["keyslots_len"]]
        )
        keyslots["slots"][0]["kdf"]["m_cost_kib"] = 4_000_000
        crafted = json.dumps(keyslots, separators=(",", ":")).encode("utf-8")

        started = time.monotonic()
        with self.assertRaises(NSP2SealedError):
            unwrap_dek_from_keyslots(crafted, header, PASSPHRASE)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_invalid_second_slot_rejected_before_argon2(self):
        payload = create_package(
            [{"url": "/x.html", "content": b"<html>", "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=True,
            passphrase=PASSPHRASE,
            padded=False,
            **KDF_PARAMS_SEALED,
        )
        header = payload[:HEADER_SIZE]
        footer = parse_footer(payload[-FOOTER_SIZE:])
        keyslots = json.loads(
            payload[footer["keyslots_offset"] : footer["keyslots_offset"] + footer["keyslots_len"]]
        )
        bad = json.loads(json.dumps(keyslots["slots"][0]))
        bad["kdf"]["t_cost"] = 100
        keyslots["slots"].append(bad)
        crafted = json.dumps(keyslots, separators=(",", ":")).encode("utf-8")
        started = time.monotonic()
        with self.assertRaises(NSP2SealedError):
            unwrap_dek_from_keyslots(crafted, header, PASSPHRASE)
        self.assertLess(time.monotonic() - started, 1.0)


# ---------------------------------------------------------------------------
# rekey
# ---------------------------------------------------------------------------


class RekeyTests(unittest.TestCase):
    OLD = PASSPHRASE
    NEW = "new-passphrase-nsp2"

    @classmethod
    def setUpClass(cls):
        cls.payload = create_package(
            [
                {
                    "url": "/big.bin",
                    "content": _LARGE_BIN,
                    "mime": "application/octet-stream",
                    "type": "binary",
                },
                {"url": "/x.html", "content": b"<html>test</html>", "mime": "text/html", "type": "html"},
                {"url": "/empty.bin", "content": b"", "mime": "application/octet-stream", "type": "binary"},
            ],
            _package_info(),
            sealed=True,
            passphrase=cls.OLD,
            padded=False,
            **KDF_PARAMS_SEALED,
        )

    def _rekey(self) -> tuple[bytes, int]:
        out = io.BytesIO()
        size = rekey_nsp2(io.BytesIO(self.payload), out, self.OLD, self.NEW)
        return out.getvalue(), size

    def test_new_passphrase_opens_and_reads_everything(self):
        payload, size = self._rekey()
        self.assertEqual(size, len(payload))
        container = open_nsp2(io.BytesIO(payload), passphrase=self.NEW)
        self.assertEqual(
            b"<html>test</html>",
            read_blob(
                io.BytesIO(payload), container.blob_metas[1], container.container_id, dek=container.dek
            ),
        )
        self.assertEqual(
            b"",
            read_blob(
                io.BytesIO(payload), container.blob_metas[2], container.container_id, dek=container.dek
            ),
        )
        big = container.blob_metas[0]
        self.assertEqual(
            _LARGE_BIN[65500:70000],
            read_blob(
                io.BytesIO(payload), big, container.container_id, dek=container.dek, start=65500, length=4500
            ),
        )
        self.assertEqual(
            _LARGE_BIN[-10:],
            read_blob(
                io.BytesIO(payload),
                big,
                container.container_id,
                dek=container.dek,
                start=len(_LARGE_BIN) - 10,
                length=10,
            ),
        )
        self.assertEqual(
            _LARGE_BIN, read_blob(io.BytesIO(payload), big, container.container_id, dek=container.dek)
        )

    def test_old_passphrase_rejected(self):
        payload, _ = self._rekey()
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(payload), passphrase=self.OLD)

    def test_footer_is_last_72_bytes_and_data_untouched(self):
        payload, _ = self._rekey()
        old_footer = parse_footer(self.payload[-FOOTER_SIZE:])
        new_footer = parse_footer(payload[-FOOTER_SIZE:])
        self.assertEqual(MAGIC_FOOTER, payload[-4:])
        self.assertEqual(
            FOOTER_SIZE, len(payload) - (new_footer["keyslots_offset"] + new_footer["keyslots_len"])
        )
        self.assertEqual(old_footer["index_offset"], new_footer["index_offset"])
        self.assertEqual(self.payload[: old_footer["index_offset"]], payload[: new_footer["index_offset"]])
        self.assertNotEqual(old_footer["index_hash_or_salt"], new_footer["index_hash_or_salt"])

    def test_rekey_overrides_kdf_params(self):
        out = io.BytesIO()
        rekey_nsp2(
            io.BytesIO(self.payload),
            out,
            self.OLD,
            self.NEW,
            m_cost_kib=32768,
            t_cost=2,
            p_cost=1,
        )
        info = inspect_nsp2(io.BytesIO(out.getvalue()))
        self.assertEqual(32768, info["kdf_params"]["m_cost_kib"])
        self.assertEqual(2, info["kdf_params"]["t_cost"])
        open_nsp2(io.BytesIO(out.getvalue()), passphrase=self.NEW)

    def test_rekey_unsealed_raises(self):
        payload = create_package(
            [{"url": "/x.html", "content": b"<html>", "mime": "text/html", "type": "html"}],
            _package_info(),
            sealed=False,
        )
        with self.assertRaises(NSP2RekeyError):
            rekey_nsp2(io.BytesIO(payload), io.BytesIO(), self.OLD, self.NEW)

    def test_rekey_file_in_place(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample.nsp"
            path.write_bytes(self.payload)
            size = rekey_nsp2_file(path, self.OLD, self.NEW)
            self.assertEqual(size, path.stat().st_size)
            data = path.read_bytes()
            container = open_nsp2(io.BytesIO(data), passphrase=self.NEW)
            self.assertTrue(container.is_sealed)
            self.assertEqual(MAGIC_FOOTER, data[-4:])


# ---------------------------------------------------------------------------
# HTTP Range
# ---------------------------------------------------------------------------


def _request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": "/api/packages/song_1/nsp",
            "query_string": b"",
            "headers": [(b"host", b"localhost"), *(headers or [])],
            "server": ("localhost", 80),
            "client": ("127.0.0.1", 1234),
        }
    )


class HttpRangeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.payload = create_package(_make_resources(), _package_info(), sealed=False, padded=False)

    def _download(self, headers=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "song_1.nsp"
        path.write_bytes(self.payload)
        artifact = {
            "path": path,
            "size": len(self.payload),
            "sha256": hashlib.sha256(self.payload).hexdigest(),
        }

        async def run():
            with (
                patch(
                    "app.core.packages_router.get_resources_for_package",
                    AsyncMock(return_value=[{"url": "/static/placeholder.svg", "type": "image"}]),
                ),
                patch("app.core.packages_router.load_cached_nsp", return_value=None),
                patch(
                    "app.core.packages_router.build_nsp_cached",
                    AsyncMock(return_value=artifact),
                ),
            ):
                response = await download_package_nsp("song_1", _request(headers), user=object())
                body = b"".join([chunk async for chunk in response.body_iterator])
                return response, body

        import asyncio

        return asyncio.run(run())

    @property
    def _digest(self):
        return hashlib.sha256(self.payload).hexdigest()

    def test_206_returns_exact_slice(self):
        response, body = self._download([(b"range", b"bytes=100-199")])
        self.assertEqual(206, response.status_code)
        self.assertEqual(self.payload[100:200], body)
        self.assertEqual(100, len(body))
        self.assertEqual(f"bytes 100-199/{len(self.payload)}", response.headers["content-range"])
        self.assertEqual("100", response.headers["content-length"])
        self.assertEqual("bytes", response.headers["accept-ranges"])
        self.assertEqual(f'"{self._digest}"', response.headers["etag"])
        self.assertEqual(self._digest, response.headers["x-nsp-sha256"])

    def test_full_download(self):
        response, body = self._download()
        self.assertEqual(200, response.status_code)
        self.assertEqual(self.payload, body)
        self.assertEqual(str(len(self.payload)), response.headers["content-length"])
        self.assertEqual(f'"{self._digest}"', response.headers["etag"])
        self.assertEqual(self._digest, response.headers["x-nsp-sha256"])

    def test_if_range_with_the_current_etag_resumes(self):
        response, body = self._download(
            [
                (b"range", b"bytes=100-199"),
                (b"if-range", f'"{self._digest}"'.encode()),
            ]
        )
        self.assertEqual(206, response.status_code)
        self.assertEqual(self.payload[100:200], body)

    def test_if_range_from_an_older_build_returns_the_full_body(self):
        response, body = self._download(
            [
                (b"range", b"bytes=100-199"),
                (b"if-range", b'"a-different-build"'),
            ]
        )
        self.assertEqual(200, response.status_code)
        self.assertEqual(self.payload, body)
        self.assertEqual(str(len(self.payload)), response.headers["content-length"])
        self.assertNotIn("content-range", response.headers)

    def test_unsatisfiable_range_is_416(self):
        with self.assertRaises(HTTPException) as caught:
            self._download([(b"range", f"bytes={len(self.payload)}-".encode())])
        self.assertEqual(416, caught.exception.status_code)
        self.assertEqual(f"bytes */{len(self.payload)}", caught.exception.headers["Content-Range"])


# ---------------------------------------------------------------------------
# Golden fixtures
# ---------------------------------------------------------------------------


class DeterminismTests(unittest.TestCase):
    def test_golden_inputs_reproduce_identical_bytes(self):
        """Every random input is injectable, so goldens must be reproducible."""

        def build() -> bytes:
            buffer = io.BytesIO()
            writer = NspWriter(
                buffer,
                sealed=True,
                passphrase=PASSPHRASE,
                padded=True,
                m_cost_kib=16384,
                t_cost=1,
                p_cost=1,
                container_id=bytes(range(16)),
                dek=bytes(range(32)),
                index_salt=bytes(range(32)),
                slot_salt=bytes(range(16)),
                slot_nonce=bytes(range(12)),
                padding_source=lambda n: bytes((i * 131 + 17) % 256 for i in range(n)),
            )
            writer.add_blob("/x.html", b"<html>hi</html>", mime="text/html", rtype="html")
            writer.finish(_package_info())
            return buffer.getvalue()

        self.assertEqual(build(), build())


class GoldenFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vectors = json.loads((FIXTURES / "nsp2_vectors.json").read_text())
        cls.unsealed = (FIXTURES / cls.vectors["unsealed_file"]).read_bytes()
        cls.sealed = (FIXTURES / cls.vectors["sealed_file"]).read_bytes()

    def test_fixture_hashes(self):
        self.assertEqual(self.vectors["unsealed_sha256"], hashlib.sha256(self.unsealed).hexdigest())
        self.assertEqual(self.vectors["sealed_sha256"], hashlib.sha256(self.sealed).hexdigest())

    def test_container_identity_and_entries(self):
        for payload, passphrase in (
            (self.unsealed, None),
            (self.sealed, self.vectors["passphrase"]),
        ):
            container = open_nsp2(io.BytesIO(payload), passphrase=passphrase)
            self.assertEqual(self.vectors["container_id_hex"], container.container_id.hex())
            for entry in self.vectors["entries"]:
                index_entry = _entry(container, entry["url"])
                blob = container.blob_metas[index_entry["blob_id"]]
                self.assertEqual(entry["raw_sha256"], blob["sha256"])
                self.assertEqual(entry["raw_len"], blob["raw_len"])

    def test_golden_ranges(self):
        for key, passphrase in (("unsealed", None), ("sealed", self.vectors["passphrase"])):
            payload = self.unsealed if key == "unsealed" else self.sealed
            container = open_nsp2(io.BytesIO(payload), passphrase=passphrase)
            entry = _entry(container, self.vectors["range_url"])
            blob = container.blob_metas[entry["blob_id"]]
            for probe in self.vectors["ranges"]:
                with self.subTest(mode=key, start=probe["start"]):
                    data = read_blob(
                        io.BytesIO(payload),
                        blob,
                        container.container_id,
                        dek=container.dek,
                        start=probe["start"],
                        length=probe["length"],
                    )
                    self.assertEqual(probe["sha256"], hashlib.sha256(data).hexdigest())
                    self.assertEqual(probe["hex_preview"], data[:32].hex())
                    self.assertEqual(probe["length"], len(data))


class _ShortReadStream(io.RawIOBase):
    """A binary stream that answers every ``read(n)`` with fewer than *n* bytes.

    The sizes cycle through a fixed pattern so a failure reproduces, and a
    ``read`` never returns empty until the data is exhausted (real EOF).
    """

    PATTERN = (1, 4999, 17, 65535, 333, 2, 40000, 1024)

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0
        self._call = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:  # type: ignore[override]
        if size is None or size < 0:
            size = len(self._data)
        step = min(size, self.PATTERN[self._call % len(self.PATTERN)])
        self._call += 1
        chunk = self._data[self._pos : self._pos + step]
        self._pos += len(chunk)
        return chunk


class ShortReadStreamTests(unittest.TestCase):
    """A stream that returns short reads must still produce a valid container."""

    SIZES = (0, 1, 65535, 65536, 65537, 131072, 150 * 1024 + 7)

    def _build(self, data: bytes, *, sealed: bool) -> bytes:
        with tempfile.SpooledTemporaryFile(max_size=1 << 24) as sink:
            writer = NspWriter(
                sink,
                sealed=sealed,
                passphrase=PASSPHRASE if sealed else None,
                **(KDF_PARAMS_SEALED if sealed else {}),
            )
            writer.add_blob(
                "/blob.bin", _ShortReadStream(data), mime="application/octet-stream", rtype="binary"
            )
            writer.finish(_package_info())
            sink.seek(0)
            return sink.read()

    def test_sealed_stream_chunks_are_full_except_the_last(self):
        for size in self.SIZES:
            with self.subTest(size=size):
                data = bytes((i * 31 + 7) % 256 for i in range(size))
                payload = self._build(data, sealed=True)
                container = open_nsp2(io.BytesIO(payload), passphrase=PASSPHRASE)
                blob = container.blob_metas[_entry(container, "/blob.bin")["blob_id"]]
                chunks = max(1, -(-size // CHUNK_SIZE_SEALED))
                self.assertEqual(size, blob["raw_len"])
                self.assertEqual(size + 16 * chunks, blob["stored_len"])
                self.assertEqual(
                    data,
                    read_blob(io.BytesIO(payload), blob, container.container_id, dek=container.dek),
                )
                self.assertEqual(hashlib.sha256(data).hexdigest(), blob["sha256"])

    def test_sealed_stream_ranges_across_chunk_boundaries(self):
        data = bytes((i * 13 + 5) % 256 for i in range(3 * CHUNK_SIZE_SEALED + 211))
        payload = self._build(data, sealed=True)
        container = open_nsp2(io.BytesIO(payload), passphrase=PASSPHRASE)
        blob = container.blob_metas[_entry(container, "/blob.bin")["blob_id"]]
        for start, length in (
            (0, 10),
            (CHUNK_SIZE_SEALED - 5, 20),
            (CHUNK_SIZE_SEALED + 3, 2 * CHUNK_SIZE_SEALED),
            (len(data) - 10, 10),
        ):
            with self.subTest(start=start, length=length):
                got = read_blob(
                    io.BytesIO(payload),
                    blob,
                    container.container_id,
                    dek=container.dek,
                    start=start,
                    length=length,
                )
                self.assertEqual(data[start : start + length], got)

    def test_unsealed_stream_roundtrip(self):
        for size in self.SIZES:
            with self.subTest(size=size):
                data = bytes((i * 3 + 1) % 256 for i in range(size))
                payload = self._build(data, sealed=False)
                container = open_nsp2(io.BytesIO(payload))
                blob = container.blob_metas[_entry(container, "/blob.bin")["blob_id"]]
                self.assertEqual(data, read_blob(io.BytesIO(payload), blob, container.container_id))

    def test_short_reads_match_the_in_memory_blob_metadata(self):
        data = bytes((i * 11 + 2) % 256 for i in range(2 * CHUNK_SIZE_SEALED + 99))
        streamed = open_nsp2(io.BytesIO(self._build(data, sealed=True)), passphrase=PASSPHRASE)
        in_memory = open_nsp2(
            io.BytesIO(
                create_package(
                    [
                        {
                            "url": "/blob.bin",
                            "content": data,
                            "mime": "application/octet-stream",
                            "type": "binary",
                        }
                    ],
                    _package_info(),
                    sealed=True,
                    passphrase=PASSPHRASE,
                    **KDF_PARAMS_SEALED,
                )
            ),
            passphrase=PASSPHRASE,
        )
        keys = ("stored_len", "encoded_len", "raw_len", "chunk_size", "compression", "sha256")
        a = streamed.blob_metas[_entry(streamed, "/blob.bin")["blob_id"]]
        b = in_memory.blob_metas[_entry(in_memory, "/blob.bin")["blob_id"]]
        self.assertEqual({k: b[k] for k in keys}, {k: a[k] for k in keys})


class VaultFixtureTests(unittest.TestCase):
    """The Vault-shaped golden: what a sealed Vault download must look like."""

    @classmethod
    def setUpClass(cls):
        cls.v = json.loads((FIXTURES / "nsp2_vectors.json").read_text())["vault"]
        cls.payload = (FIXTURES / cls.v["file"]).read_bytes()
        cls.container = open_nsp2(io.BytesIO(cls.payload), passphrase=cls.v["passphrase"])

    def _read(self, url: str, **kwargs) -> bytes:
        entry = _entry(self.container, url)
        blob = self.container.blob_metas[entry["blob_id"]]
        return read_blob(
            io.BytesIO(self.payload), blob, self.container.container_id, dek=self.container.dek, **kwargs
        )

    def test_file_hash_and_flags(self):
        self.assertEqual(self.v["sha256"], hashlib.sha256(self.payload).hexdigest())
        self.assertEqual(FLAG_SEALED | FLAG_PADDED, self.container.flags)

    def test_root_url_is_the_ordinary_dashboard_in_package_mode(self):
        root = self.container.index["package"]["root_url"]
        self.assertEqual(self.v["root_url"], root)
        self.assertTrue(root.startswith("/vault/dashboard?package_id=vault_sealed_"))
        self.assertEqual("text/html", _entry(self.container, root)["mime"])
        self.assertEqual(self.v["dashboard_sha256"], hashlib.sha256(self._read(root)).hexdigest())
        for url, digest in self.v["static"].items():
            with self.subTest(asset=url):
                self.assertEqual(digest, hashlib.sha256(self._read(url)).hexdigest())

    def test_the_dashboards_data_urls_are_entries(self):
        # These are the exact addresses the dashboard builds with packageUrl().
        for key in ("stats_url", "collections_url", "items_url"):
            with self.subTest(key=key):
                self.assertEqual("application/json", _entry(self.container, self.v[key])["mime"])
                json.loads(self._read(self.v[key]))

    def test_every_file_a_card_claims_is_an_entry(self):
        cards = json.loads(self._read(self.v["items_url"]))
        self.assertEqual(self.v["items_sha256"], hashlib.sha256(self._read(self.v["items_url"])).hexdigest())
        urls = {e["url"] for e in self.container.index["entries"]}
        claimed = [c for c in cards if c["has_image"] or c["has_media"]]
        self.assertEqual([40], [c["id"] for c in claimed])
        self.assertIn(self.v["media_url"], urls)
        self.assertTrue(all(not c["is_locked"] for c in cards))
        blind = next(c for c in cards if c["id"] == 42)
        self.assertFalse(blind["has_image"] or blind["has_media"])

    def test_media_blob_and_ranges(self):
        media = self._read(self.v["media_url"])
        self.assertEqual(self.v["media_len"], len(media))
        self.assertEqual(self.v["media_sha256"], hashlib.sha256(media).hexdigest())
        for probe in self.v["ranges"]:
            with self.subTest(start=probe["start"]):
                got = self._read(self.v["media_url"], start=probe["start"], length=probe["length"])
                self.assertEqual(probe["sha256"], hashlib.sha256(got).hexdigest())

    def test_no_plain_markers_leak_into_the_file(self):
        # The sealed file must not contain readable card text or the viewer.
        for needle in ("Секретная".encode(), b"<!doctype", b"fixture dashboard", b"vault_sealed_5"):
            self.assertNotIn(needle, self.payload)


class PassphraseNormalizationTests(unittest.TestCase):
    """NSP2 derives its KEK from the NFC form of the passphrase."""

    @classmethod
    def setUpClass(cls):
        vectors = json.loads((FIXTURES / "nsp2_vectors.json").read_text())
        cls.nfc = vectors["nfc"]
        cls.canonical = (FIXTURES / cls.nfc["canonical_file"]).read_bytes()
        cls.legacy = (FIXTURES / cls.nfc["legacy_nfd_file"]).read_bytes()

    def _read_all(self, payload: bytes, passphrase: str) -> None:
        container = open_nsp2(io.BytesIO(payload), passphrase=passphrase)
        for entry in self.nfc["entries"]:
            index_entry = _entry(container, entry["url"])
            blob = container.blob_metas[index_entry["blob_id"]]
            data = read_blob(io.BytesIO(payload), blob, container.container_id, dek=container.dek)
            self.assertEqual(entry["raw_sha256"], hashlib.sha256(data).hexdigest())

    def test_the_two_spellings_really_differ(self):
        self.assertNotEqual(self.nfc["passphrase_nfc"], self.nfc["passphrase_nfd"])

    def test_fixture_hashes(self):
        self.assertEqual(self.nfc["canonical_sha256"], hashlib.sha256(self.canonical).hexdigest())
        self.assertEqual(self.nfc["legacy_nfd_sha256"], hashlib.sha256(self.legacy).hexdigest())

    def test_canonical_container_opens_with_either_spelling(self):
        for key in ("passphrase_nfc", "passphrase_nfd"):
            with self.subTest(spelling=key):
                self._read_all(self.canonical, self.nfc[key])

    def test_writer_normalizes_whatever_spelling_it_is_given(self):
        resources = [{"url": "/a.txt", "content": b"hello", "mime": "text/plain"}]
        for typed in (self.nfc["passphrase_nfc"], self.nfc["passphrase_nfd"]):
            payload = create_package(
                resources, {"package": {"id": "x"}}, sealed=True, passphrase=typed, m_cost_kib=16384, t_cost=1
            )
            for opener in (self.nfc["passphrase_nfc"], self.nfc["passphrase_nfd"]):
                container = open_nsp2(io.BytesIO(payload), passphrase=opener)
                self.assertIsNotNone(container.dek)

    def test_legacy_raw_nfd_container_still_opens(self):
        # Made by a writer that hashed the exact typed bytes.
        self._read_all(self.legacy, self.nfc["passphrase_nfd"])

    def test_legacy_container_does_not_open_with_the_other_spelling(self):
        # The legacy KEK came from NFD bytes; the NFC spelling is a different
        # secret there and must not open it (no accidental equivalence).
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(self.legacy), passphrase=self.nfc["passphrase_nfc"])

    def test_wrong_passphrase_still_fails(self):
        with self.assertRaises(NSP2SealedError):
            open_nsp2(io.BytesIO(self.canonical), passphrase=self.nfc["passphrase_nfc"] + "x")

    def test_marker_sits_exactly_where_the_rule_was_applied(self):
        # KeySlots JSON is the plaintext block just before the 72-byte footer.
        self.assertIn(b'"pass_norm":"nfc"', self.canonical[-1200:])
        self.assertNotIn(b"pass_norm", self.legacy[-1200:])

    def test_marked_container_costs_one_argon2_run_whatever_was_typed(self):
        import app.core.nsp2 as nsp2

        original = nsp2._derive_kek_bytes
        calls = []

        def counting(secret, slot):
            calls.append(secret)
            return original(secret, slot)

        with patch.object(nsp2, "_derive_kek_bytes", counting):
            open_nsp2(io.BytesIO(self.canonical), passphrase=self.nfc["passphrase_nfd"])
            marked_runs = len(calls)
            calls.clear()
            # A legacy file has no marker: NFC fails, then the raw bytes open it.
            open_nsp2(io.BytesIO(self.legacy), passphrase=self.nfc["passphrase_nfd"])
            legacy_runs = len(calls)
        self.assertEqual(1, marked_runs)
        self.assertEqual(2, legacy_runs)

    def test_unknown_pass_norm_is_refused_before_any_kdf(self):
        from app.core.nsp2 import validate_keyslots

        slot = {
            "type": "argon2id",
            "kdf": {"version": 19, "m_cost_kib": 16384, "t_cost": 1, "p_cost": 1},
            "salt_b64": "A" * 22,
            "nonce_b64": "A" * 16,
            "wrapped_dek_b64": "A" * 64,
        }
        for rule, ok in (("nfc", True), (None, True), ("nfkc", False), (7, False)):
            body = json.dumps({"slots": [{**slot, "pass_norm": rule}]}).encode()
            with self.subTest(rule=rule):
                if ok:
                    validate_keyslots(body)
                else:
                    with self.assertRaises(NSP2SealedError):
                        validate_keyslots(body)

    def test_ascii_takes_a_single_kdf_candidate(self):
        from app.core.nsp2 import _passphrase_candidates

        self.assertEqual(1, len(_passphrase_candidates("plain-ascii")))
        self.assertEqual(2, len(_passphrase_candidates(self.nfc["passphrase_nfd"])))
        self.assertEqual(1, len(_passphrase_candidates(self.nfc["passphrase_nfc"])))

    def test_vault_cache_key_is_spelling_independent(self):
        from app.modules.vault.sealed_package import sealed_nsp_cache_key

        self.assertEqual(
            sealed_nsp_cache_key(5, self.nfc["passphrase_nfc"]),
            sealed_nsp_cache_key(5, self.nfc["passphrase_nfd"]),
        )


if __name__ == "__main__":
    unittest.main()
