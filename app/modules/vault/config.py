from functools import lru_cache

from app.core.config import ModuleSettings


class VaultSettings(ModuleSettings):
    # Ceiling for a Vault video, in bytes. A download is staged in the worker's
    # /tmp before it is moved into storage, so the worker's tmpfs must be larger
    # than this or a file at the limit dies with ENOSPC instead of a clear refusal.
    VAULT_MAX_VIDEO_BYTES: int = 4 * 1024 * 1024 * 1024
    # A sealed card whose video has not been downloaded — a capture from the
    # extension, which holds no passphrase and cannot lend a worker a vault key.
    # The download starts when the owner asks from an unlocked tab. Turning the
    # ask into an automatic one is allowed and bounded: at most this many cards
    # per unlock, never more, because an unlock is expected to be instant and
    # local and a gigabyte download inside it is a surprise with a bandwidth
    # bill. Off by default for that reason; the retry button works either way.
    VAULT_PENDING_AUTOSTART: bool = False
    VAULT_PENDING_AUTOSTART_LIMIT: int = 3


@lru_cache(maxsize=1)
def get_vault_settings() -> VaultSettings:
    return VaultSettings()
