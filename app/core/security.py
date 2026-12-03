"""
Security layer: session authentication and API-key validation.

Exposes two FastAPI dependencies:
- `get_current_user`  — validates a browser or API session, returns the authenticated User.
- `verify_api_key`    — validates an X-API-Key header for external integrations.
"""

import hashlib
import hmac
import secrets
from datetime import UTC, datetime

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
from fastapi import Header, HTTPException, Request, status
from starlette.requests import HTTPConnection

from app.core.config import get_settings
from app.core.http_security import EXTENSION_ORIGIN_SCHEMES

settings = get_settings()

# ── Password hashing (Argon2id) ──────────────────────────
# PasswordHasher uses the recommended defaults (t=2, m=65536, p=1) which
# are suitable for interactive login (≈250 ms per check). The vault uses
# a separate KDF module with higher cost (m=65536, t=3, p=4) because
# each unlock is expected far less often.
_pwd_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=65536,
    parallelism=1,
    hash_len=32,
    salt_len=16,
    type=Type.ID,
)


def hash_password(password: str) -> str:
    """Return an Argon2id hash of the given plaintext password."""
    return _pwd_hasher.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    """Verify a plaintext password against its Argon2id hash.

    Returns False for any error (malformed hash, wrong algorithm, etc.)
    rather than raising, so caller code stays simple.
    """
    try:
        _pwd_hasher.verify(hashed, plain)
        return True
    except VerifyMismatchError:
        return False
    except Exception:
        return False


from pathlib import Path

TOKEN_FILE_PATH = Path(settings.ACCESS_TOKEN_HASH_PATH)

# Async Redis for non-blocking session lookups in async request handlers
import redis.asyncio as aioredis

redis_client = aioredis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
API_SESSION_TTL_SECONDS = 86400
OPERATOR_SHARE_COOKIE = "netsanctum_operator_share"


def _api_session_key(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"api-session:{digest}"


async def create_api_session() -> str:
    token = secrets.token_urlsafe(32)
    await redis_client.setex(_api_session_key(token), API_SESSION_TTL_SECONDS, "1")
    return token


async def delete_bootstrap_plaintext() -> None:
    path = Path(settings.ACCESS_TOKEN_PLAINTEXT_PATH)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def verify_access_token(token: str) -> bool:
    """Hash the input token and compare it with the stored hash using constant-time comparison."""
    if not token:
        return False
    try:
        if TOKEN_FILE_PATH.is_file():
            stored_hash = TOKEN_FILE_PATH.read_text().strip()
            input_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            return hmac.compare_digest(input_hash, stored_hash)
    except Exception:
        pass
    return False


class OwnerUser:
    """Statically defined Owner user representing the single occupant of this app."""

    id = 1
    username = "owner"
    email = "owner@netsanctum.local"
    is_active = True
    is_superuser = True

    @classmethod
    def model_validate(cls, obj):
        # Compatibility helper for Pydantic serialization
        return {
            "id": 1,
            "username": "owner",
            "email": "owner@netsanctum.local",
            "is_active": True,
            "is_superuser": True,
            "created_at": datetime.now(UTC),
        }


# ── FastAPI dependencies ─────────────────────────────────
async def get_current_user(request: Request):
    """
    Validate the session cookie or the Bearer token.
    Returns OwnerUser() if valid, otherwise raises HTTPException.
    """
    # 1. Check Bearer token (API)
    auth_header = request.headers.get("Authorization")
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.removeprefix("Bearer ").strip()
        if await redis_client.get(_api_session_key(token)) == "1":
            return OwnerUser()

    # 2. Check Session Cookie (UI). A packaged extension is bearer-only: a request
    # that names an extension origin never borrows the browser's session.
    origin_scheme = request.headers.get("origin", "").split("://", 1)[0]
    session_id = None if origin_scheme in EXTENSION_ORIGIN_SCHEMES else request.cookies.get("access_token")
    if session_id:
        user_data = await redis_client.get(f"session:{session_id}")
        if user_data == "1":
            return OwnerUser()

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid access token or session",
    )


async def get_current_bearer_user(request: Request):
    """Authenticate a non-browser client that may only present a bearer token.

    A packaged extension is trusted with the owner's token but must not be able
    to ride the browser session cookie, otherwise any page able to reach the
    capture endpoint would inherit the owner's authenticated session.
    """
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This endpoint requires a bearer token",
        )
    return await get_current_user(request)


async def get_operator_share_id(connection: HTTPConnection, module_id: str) -> str | None:
    session_id = connection.cookies.get(OPERATOR_SHARE_COOKIE)
    if not session_id:
        return None
    try:
        value = await redis_client.get(f"share_session:{session_id}")
    except Exception:
        raise HTTPException(status_code=503, detail="Shared session service is unavailable")
    prefix = f"{module_id}:"
    if not value or not value.startswith(prefix):
        return None
    return value.removeprefix(prefix)


def use_secure_cookies(request: Request) -> bool:
    """Require Secure cookies when configured or when TLS reaches the application directly."""
    return settings.SECURE_COOKIES or request.url.scheme == "https"


async def verify_api_key(
    x_api_key: str = Header(..., alias="X-API-Key"),
) -> str:
    """
    Validate the X-API-Key header against the master key.

    Returns the key on success so downstream handlers can log it.
    """
    if not hmac.compare_digest(x_api_key, settings.MASTER_API_KEY):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API key",
        )
    return x_api_key
