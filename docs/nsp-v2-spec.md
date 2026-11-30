# NSP v2 (NSP2): interoperability notes

This document records the byte-level rules needed by independent readers and writers. All integer fields use little-endian encoding. Header size is 32 bytes; Footer size is exactly 72 bytes and the Footer is always the final 72 bytes of the file.

## 1.3.4 Data-region padding

When `FLAG_PADDED` (`0x0002`) is set, padding bytes are inserted after the Data Region and before the Index Block. The writer rounds the current file offset **up** to the next multiple of 262144 bytes (256 KiB); that aligned offset is `index_offset`. If the offset is already aligned, no padding is required. Header and Footer flags must match exactly.

## Runtime SHA-256

The `runtime.sha256` value is the lowercase hexadecimal SHA-256 of the UTF-8 bytes of the runtime-entry records joined with a single LF (`\n`), with no trailing LF. Each record is `URL,raw_sha256`; entries use the same deterministic ordering as the writer's `runtime_entries` list. Rust implementations must hash these joined bytes, not JSON serialization and not platform-native line endings.

## Index, KeySlots, Footer order

Unsealed layout: Header, Data Region, optional padding, compressed Index Block, Footer. Unsealed Footer fields `keyslots_offset` and `keyslots_len` are zero, and `index_hash_or_salt` is SHA-256 of the stored compressed Index Block.

Sealed layout: Header, encrypted Data Region, optional padding, encrypted Index Block, KeySlots JSON, Footer. The Footer's `index_len` includes the 16-byte AEAD tag. Sealed Index AAD is the exact 32-byte Header concatenated with the exact 72-byte Footer. The Footer must be written last.

## Empty sealed blobs

A sealed empty blob is represented by one authenticated empty chunk: 16 bytes containing only its Poly1305 tag. It uses chunk index 0 and `is_last = 1`; its nonce is derived, not stored. Readers must authenticate the tag before returning an empty byte string.

## Passphrase normalization

Sealed containers derive the KEK from the passphrase in **Unicode NFC**, encoded as UTF-8: `Argon2id(NFC(passphrase).utf8, salt, ...)`. This matches Vault's own unlock, so the phrase a user proved to the server is the phrase that opens the file offline, whichever keyboard (macOS NFD, Windows NFC) typed it. Writers MUST normalize; the `slot_aad` is unchanged.

Each sealed KeySlot says which rule it was written under with an optional string field `"pass_norm"`, next to `kdf` and outside the slot AAD (it only chooses which spelling to derive from, so a wrong value just fails to open):

- `"pass_norm": "nfc"`: the KEK came from the NFC form. Readers derive from NFC only, so exactly one Argon2id run per slot whatever was typed.
- field absent (or `null`): a container written before the rule existed, whose KEK may have come from the exact typed bytes. Readers try NFC first and, only if the typed passphrase is not already NFC, its exact UTF-8 bytes second.
- any other value: the reader MUST refuse the container before running any KDF (fail closed).

Writers MUST write `"pass_norm": "nfc"`. A reader never normalizes the other way (NFC to NFD), so the two spellings are equivalent only for containers that carry the marker.

Golden vectors: `nsp2_vectors.json` key `nfc` points at `sealed_nfc.nsp` (marked; opens with both spellings, one Argon2id run) and `sealed_nfd_legacy.nsp` (unmarked, raw-NFD KEK; opens only with the NFD spelling).
