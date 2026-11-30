"""Golden NSP2 fixtures (one unsealed, one sealed) and their vector file.

Everything random is a published constant here: container id, package DEK,
index salt and slot salt/nonce. Regenerate only when the v2 format intentionally
changes; a changed byte in the writer, padding rule, index JSON, or chunk
framing must fail ``tests/test_nsp2_format.py::GoldenFixtureTests`` instead of
silently invalidating an offline package.

Run from the repo root:

    uv run python tests/fixtures/write_nsp2_vectors.py
"""

import hashlib
import json
import sys
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from app.core.nsp2 import (
    FLAG_PADDED,
    FLAG_SEALED,
    NspWriter,
    parse_footer,
    parse_header,
)

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = Path(__file__).parent / "nsp2"
PASSPHRASE = "test-passphrase-nsp2"
CONTAINER_ID = bytes(range(16))
DEK = bytes(range(32))
INDEX_SALT = bytes(range(32))
SLOT_SALT = bytes(range(16))
SLOT_NONCE = bytes(range(12))


def _padding(length: int) -> bytes:
    """Deterministic padding so fixture bytes (and their hashes) reproduce."""
    return bytes((i * 131 + 17) % 256 for i in range(length))


LARGE_BIN = bytes((i * 37 + 11) % 256 for i in range(160 * 1024 + 123))
HTML = b"<html><head><title>Fixture</title></head><body>" + b"<p>golden</p>" * 2048 + b"</body></html>"
CSS = (ROOT / "static" / "tailwind.css").read_bytes()
JS = b"export const fixture = (n) => n * 2;"
EMPTY = b""

RESOURCES = [
    {"url": "/fixture/index.html", "content": HTML, "mime": "text/html; charset=utf-8", "type": "html"},
    {"url": "/static/tailwind.css", "content": CSS, "mime": "text/css; charset=utf-8", "type": "css"},
    {"url": "/fixture/app.js", "content": JS, "mime": "application/javascript", "type": "js"},
    {"url": "/fixture/duplicate.css", "content": CSS, "mime": "text/css; charset=utf-8", "type": "css"},
    {"url": "/fixture/big.bin", "content": LARGE_BIN, "mime": "application/octet-stream", "type": "binary"},
    {"url": "/fixture/empty.bin", "content": EMPTY, "mime": "application/octet-stream", "type": "binary"},
]

PACKAGE_INFO = {
    "schema_version": 2,
    "package": {
        "id": "fixture_pkg",
        "title": "NSP2 golden fixture",
        "revision": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "origin": "https://fixture.local",
        "root_url": "/fixture/dashboard?package_id=fixture_pkg",
        "module": {"id": "fixture", "title": "Fixture", "root_url": "/fixture"},
    },
    "runtime": {"embedded": True, "sha256": ""},
}


def _build(path: Path, *, sealed: bool) -> None:
    with path.open("wb") as handle:
        writer = NspWriter(
            handle,
            sealed=sealed,
            passphrase=PASSPHRASE if sealed else None,
            padded=True,
            m_cost_kib=16384,
            t_cost=1,
            p_cost=1,
            container_id=CONTAINER_ID,
            dek=DEK if sealed else None,
            index_salt=INDEX_SALT if sealed else None,
            slot_salt=SLOT_SALT if sealed else None,
            slot_nonce=SLOT_NONCE if sealed else None,
            padding_source=_padding,
        )
        for resource in RESOURCES:
            writer.add_blob(
                resource["url"],
                resource["content"],
                mime=resource["mime"],
                rtype=resource["type"],
            )
        writer.finish(PACKAGE_INFO)
        handle.flush()


# A passphrase whose NFC and NFD spellings differ (Latin, Cyrillic) — the case a
# macOS keyboard and a Windows keyboard disagree on.
NFC_PASSPHRASE = unicodedata.normalize("NFC", "Café-Йод-ключ")
NFD_PASSPHRASE = unicodedata.normalize("NFD", NFC_PASSPHRASE)
NFC_BIN = bytes((i * 29 + 5) % 256 for i in range(70_000))
NFC_RESOURCES = [
    {"url": "/nfc/index.html", "content": b"<p>nfc</p>", "mime": "text/html", "type": "html"},
    {"url": "/nfc/blob.bin", "content": NFC_BIN, "mime": "application/octet-stream", "type": "binary"},
]


@contextmanager
def _legacy_passphrase_bytes():
    """Write like a pre-normalization writer: KEK from the exact typed bytes."""
    import app.core.nsp2 as nsp2

    original = nsp2.passphrase_bytes, nsp2.PASS_NORM_NFC
    nsp2.passphrase_bytes = lambda value: value.encode("utf-8")
    # No marker either: that is what tells a reader to try the raw bytes too.
    nsp2.PASS_NORM_NFC = None
    try:
        yield
    finally:
        nsp2.passphrase_bytes, nsp2.PASS_NORM_NFC = original


def _build_nfc(path: Path, passphrase: str) -> None:
    with path.open("wb") as handle:
        writer = NspWriter(
            handle,
            sealed=True,
            passphrase=passphrase,
            padded=True,
            m_cost_kib=16384,
            t_cost=1,
            p_cost=1,
            container_id=CONTAINER_ID,
            dek=DEK,
            index_salt=INDEX_SALT,
            slot_salt=SLOT_SALT,
            slot_nonce=SLOT_NONCE,
            padding_source=_padding,
        )
        for resource in NFC_RESOURCES:
            writer.add_blob(
                resource["url"], resource["content"], mime=resource["mime"], rtype=resource["type"]
            )
        writer.finish(PACKAGE_INFO)


def build_nfc_fixtures() -> dict:
    """Two small sealed files: the canonical one, and a legacy raw-NFD one.

    ``sealed_nfc.nsp`` must open with BOTH spellings of the passphrase;
    ``sealed_nfd_legacy.nsp`` (KEK from raw NFD bytes, as old writers did) must
    still open with the NFD spelling it was made with.
    """
    assert NFC_PASSPHRASE != NFD_PASSPHRASE
    canonical = OUT_DIR / "sealed_nfc.nsp"
    legacy = OUT_DIR / "sealed_nfd_legacy.nsp"
    _build_nfc(canonical, NFD_PASSPHRASE)  # typed as NFD, derived from NFC
    with _legacy_passphrase_bytes():
        _build_nfc(legacy, NFD_PASSPHRASE)
    return {
        "passphrase_nfc": NFC_PASSPHRASE,
        "passphrase_nfd": NFD_PASSPHRASE,
        "canonical_file": canonical.name,
        "canonical_sha256": hashlib.sha256(canonical.read_bytes()).hexdigest(),
        "legacy_nfd_file": legacy.name,
        "legacy_nfd_sha256": hashlib.sha256(legacy.read_bytes()).hexdigest(),
        "entries": [
            {
                "url": r["url"],
                "raw_sha256": hashlib.sha256(r["content"]).hexdigest(),
                "raw_len": len(r["content"]),
            }
            for r in NFC_RESOURCES
        ],
    }


VAULT_PASSPHRASE = "vault-fixture-passphrase"
VAULT_COLLECTION_ID = 5
VAULT_IMAGE = bytes((i * 53 + 19) % 256 for i in range(150 * 1024 + 41))


VAULT_DASHBOARD = (
    b"<!doctype html><html><head><title>Vault fixture</title></head>"
    b'<body><div id="vault-app">fixture dashboard</div></body></html>'
)


def build_vault_fixture() -> dict:
    """A sealed container shaped exactly like a Vault download.

    Written through the producer's own `write_sealed_entries`, with its writer
    settings (sealed + padded), URL helpers and package info, so the layout
    cannot drift from production: the dashboard page at `root_url`, its stats /
    collections / items data, the two static assets, and one image larger than
    two chunks. The dashboard and assets are small stand-ins (the real template
    needs a running app; the producer test renders it). A card whose media is
    blind has no file and claims none.
    """
    import datetime
    from types import SimpleNamespace

    from app.modules.vault.package_snapshot import package_file_url, serialize_package_item
    from app.modules.vault.sealed_package import (
        SealedSnapshot,
        sealed_nsp_package_info,
        sealed_package_json_urls,
        write_sealed_entries,
    )
    from app.modules.vault.sealing import sealed_package_id

    package_id = sealed_package_id(VAULT_COLLECTION_ID)
    collection = SimpleNamespace(id=VAULT_COLLECTION_ID, public_name="Fixture")
    info = sealed_nsp_package_info(collection)
    root_url = info["package"]["root_url"]
    assert root_url == f"/vault/dashboard?package_id={package_id}"
    image_url = package_file_url(40, "image", package_id)
    json_urls = sealed_package_json_urls(package_id)

    def card(item_id, title, content=None, **extra):
        now = datetime.datetime(2026, 1, 1)
        fields = {
            "id": item_id,
            "entry_type": "bookmark",
            "title": title,
            "content": content,
            "url": None,
            "og_title": None,
            "og_description": None,
            "og_image": None,
            "score": None,
            "status": None,
            "progress_current": 0,
            "progress_total": None,
            "rewatch_count": 0,
            "category": None,
            "tags": [],
            "is_pinned": False,
            "is_archived": False,
            "collection_id": VAULT_COLLECTION_ID,
            "collection_name": "Fixture",
            "related_entity_type": None,
            "related_entity_id": None,
            "parent_id": None,
            "is_folder": False,
            "node_type": "note",
            "canvas_data": {},
            "created_at": now,
            "updated_at": now,
            "media_status": None,
            "media_duration": None,
        }
        fields.update(extra)
        return SimpleNamespace(**fields)

    cards = [
        serialize_package_item(card(40, "Секретная заметка", "Текст карточки"), package_id, {"image"}),
        serialize_package_item(card(41, "Text only"), package_id, set()),
        serialize_package_item(card(42, "Blind video", media_status="blind"), package_id, set()),
    ]
    snapshot = SealedSnapshot(
        package_id=package_id,
        items=cards,
        collections=[
            {
                "id": VAULT_COLLECTION_ID,
                "name": "Fixture",
                "is_encrypted": False,
                "is_locked": False,
                "parent_id": None,
                "items_count": len(cards),
            }
        ],
        stats={"total_items": len(cards), "avg_score": 0.0},
        files=[(image_url, "fixture/40.png", "image/png")],
    )
    assets = {
        "tailwind.css": b"/* fixture css */ body{margin:0}",
        "htmx.min.js": b"/* fixture js */",
        "netsanctum-calendar.js": b"/* fixture calendar */",
    }

    path = OUT_DIR / "sealed_vault.nsp"
    with path.open("wb") as handle:
        writer = NspWriter(
            handle,
            sealed=True,
            passphrase=VAULT_PASSPHRASE,
            padded=True,
            m_cost_kib=16384,
            t_cost=1,
            p_cost=1,
            container_id=CONTAINER_ID,
            dek=DEK,
            index_salt=INDEX_SALT,
            slot_salt=SLOT_SALT,
            slot_nonce=SLOT_NONCE,
            padding_source=_padding,
        )
        write_sealed_entries(
            writer,
            snapshot,
            VAULT_DASHBOARD,
            lambda _path: iter((VAULT_IMAGE,)),
            static_asset=assets.__getitem__,
        )
        writer.finish(info)

    def sha(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    ranges = []
    for start, length in ((0, 64), (65536 - 7, 30), (65536 * 2 - 3, 200), (len(VAULT_IMAGE) - 10, 10)):
        ranges.append({"start": start, "length": length, "sha256": sha(VAULT_IMAGE[start : start + length])})
    items_bytes = json.dumps(cards, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    return {
        "file": path.name,
        "sha256": sha(path.read_bytes()),
        "passphrase": VAULT_PASSPHRASE,
        "root_url": root_url,
        "dashboard_sha256": sha(VAULT_DASHBOARD),
        "stats_url": json_urls["stats"],
        "collections_url": json_urls["collections"],
        "items_url": json_urls["items"],
        "items_sha256": sha(items_bytes),
        "static": {f"/static/{name}": sha(data) for name, data in assets.items()},
        "media_url": image_url,
        "media_len": len(VAULT_IMAGE),
        "media_sha256": sha(VAULT_IMAGE),
        "ranges": ranges,
    }


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if "--vault-only" in sys.argv:
        vectors_path = OUT_DIR / "nsp2_vectors.json"
        vectors = json.loads(vectors_path.read_text())
        vectors["vault"] = build_vault_fixture()
        vectors_path.write_text(json.dumps(vectors, indent=2) + "\n")
        print("wrote Vault fixture")
        return
    if "--nfc-only" in sys.argv:
        # Adds the NFC vectors without regenerating the ASCII goldens, whose
        # bytes also depend on the current static/tailwind.css.
        vectors_path = OUT_DIR / "nsp2_vectors.json"
        vectors = json.loads(vectors_path.read_text())
        vectors["nfc"] = build_nfc_fixtures()
        vectors_path.write_text(json.dumps(vectors, indent=2) + "\n")
        print("wrote NFC fixtures")
        return
    unsealed_path = OUT_DIR / "unsealed_sample.nsp"
    sealed_path = OUT_DIR / "sealed_sample.nsp"
    _build(unsealed_path, sealed=False)
    _build(sealed_path, sealed=True)

    unsealed = unsealed_path.read_bytes()
    sealed = sealed_path.read_bytes()

    # Verify the fixtures through the reader before publishing their vectors.
    import io

    from app.core.nsp2_reader import open_nsp2, read_blob

    for payload, passphrase in ((unsealed, None), (sealed, PASSPHRASE)):
        container = open_nsp2(io.BytesIO(payload), passphrase=passphrase)
        assert container.container_id == CONTAINER_ID
        for resource in RESOURCES:
            entry = next(e for e in container.index["entries"] if e["url"] == resource["url"])
            blob = container.blob_metas[entry["blob_id"]]
            assert blob["sha256"] == hashlib.sha256(resource["content"]).hexdigest()
            assert (
                read_blob(io.BytesIO(payload), blob, container.container_id, dek=container.dek)
                == resource["content"]
            )

    flags_u = parse_header(unsealed[:32])[1]
    flags_s = parse_header(sealed[:32])[1]
    assert flags_u == FLAG_PADDED
    assert flags_s == FLAG_SEALED | FLAG_PADDED
    for payload in (unsealed, sealed):
        footer = parse_footer(payload[-72:])
        assert footer["index_offset"] % 262144 == 0

    ranges = []
    for start, length in (
        (0, 100),
        (65536 - 10, 40),
        (131072 - 5, 200),
        (len(LARGE_BIN) - 10, 10),
    ):
        data = LARGE_BIN[start : start + length]
        ranges.append(
            {
                "start": start,
                "length": length,
                "sha256": hashlib.sha256(data).hexdigest(),
                "hex_preview": data[:32].hex(),
            }
        )

    vectors = {
        "_comment": (
            "Golden NSP2 fixtures. All randomness is a published constant, so the "
            "file hashes below are stable. Rust reads this file too — field names "
            "are the contract."
        ),
        "format_version": 2,
        "container_id_hex": CONTAINER_ID.hex(),
        "passphrase": PASSPHRASE,
        "kdf_params": {"version": 19, "m_cost_kib": 16384, "t_cost": 1, "p_cost": 1},
        "unsealed_file": unsealed_path.name,
        "unsealed_sha256": hashlib.sha256(unsealed).hexdigest(),
        "sealed_file": sealed_path.name,
        "sealed_sha256": hashlib.sha256(sealed).hexdigest(),
        "flags": {"unsealed": flags_u, "sealed": flags_s},
        "entries": [
            {
                "url": resource["url"],
                "raw_sha256": hashlib.sha256(resource["content"]).hexdigest(),
                "raw_len": len(resource["content"]),
            }
            for resource in RESOURCES
        ],
        "range_url": "/fixture/big.bin",
        "ranges": ranges,
        "nfc": build_nfc_fixtures(),
        "vault": build_vault_fixture(),
    }
    vectors_path = OUT_DIR / "nsp2_vectors.json"
    vectors_path.write_text(json.dumps(vectors, indent=2) + "\n")
    print(f"wrote {unsealed_path.name} ({len(unsealed)} bytes), {sealed_path.name} ({len(sealed)} bytes)")


if __name__ == "__main__":
    main()
