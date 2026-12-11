import asyncio
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

from app.core.database import AsyncSessionLocal
from app.core.modules import module_registry
from app.core.nsp2 import NspWriter
from app.core.security import get_current_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/packages", tags=["packages"])

PACKAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
RESOURCE_TYPES = {"binary", "container", "css", "html", "image", "js", "json", "sealed", "text"}
# NSP2 (v2) packs everything except `sealed` resources.
# Binary media (mp4, webm, mp3, epub, cbz, …) are now native to the container.
PACKABLE_RESOURCE_TYPES = {"container", "css", "html", "image", "js", "json", "text", "binary"}
STANDALONE_RESOURCE_TYPES = {"sealed"}

STREAM_CHUNK_SIZE = 64 * 1024
# Resources are spooled to disk above this size, so a video download never
# lives in RAM just to hand it to the streaming writer.
RESOURCE_SPOOL_MAX_BYTES = 4 * 1024 * 1024
PACKAGE_FILE_SPOOL_MAX_BYTES = 8 * 1024 * 1024

# A built container is kept on disk only long enough for one client to finish
# downloading it. A Range resume must land on the exact same bytes, which is
# critical for sealed containers: their container id, salt, nonce and padding are
# regenerated on every build, so a second build is a different file with a
# different SHA-256.
NSP_CACHE_TTL_SECONDS = 15 * 60
NSP_CACHE_DIR_ENV = "NETSANCTUM_NSP_CACHE_DIR"


class PackageResourceError(RuntimeError):
    pass


def _parse_range_header(range_header: str | None, content_length: int) -> tuple[int, int] | None:
    """Parse ``Range: bytes=...`` header.

    Returns ``(start, length)`` or ``None`` if the range is invalid.
    Only supports single-range requests like ``bytes=0-499`` or ``bytes=100-``.
    """
    if not range_header or not range_header.startswith("bytes="):
        return None
    range_spec = range_header[len("bytes=") :]
    if not range_spec or "," in range_spec:
        return None
    parts = range_spec.split("-", 1)
    if len(parts) != 2:
        return None
    try:
        if parts[0] and parts[1]:
            start, end = int(parts[0]), int(parts[1])
            if start < 0 or end < start:
                return None
            length = min(end - start + 1, content_length - start)
            if length <= 0 or start >= content_length:
                return None
            return start, length
        elif parts[0]:
            start = int(parts[0])
            if start < 0 or start >= content_length:
                return None
            return start, content_length - start
        elif parts[1]:
            suffix = int(parts[1])
            if suffix <= 0 or suffix > content_length:
                return None
            start = content_length - suffix
            return start, suffix
    except (ValueError, TypeError):
        return None
    return None


def _nsp_cache_root(*, create: bool) -> Path | None:
    """The spool directory for built containers, created on demand.

    It defaults to the storage volume, not the process temp dir: a package that
    holds a video is routinely larger than a 512 MiB ``/tmp`` tmpfs, and an
    ENOSPC halfway through a build is reported to the client as a failed
    download. ``NETSANCTUM_NSP_CACHE_DIR`` overrides the location.
    """
    configured = os.environ.get(NSP_CACHE_DIR_ENV)
    if configured:
        root = Path(configured)
    else:
        from app.core.config import get_settings

        root = Path(get_settings().LOCAL_STORAGE_ROOT) / ".cache" / "nsp"
    if create:
        try:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError:
            # A read-only or absent storage root (an S3-only deployment, a test
            # sandbox) still needs somewhere to build; degrade to the temp dir.
            root = Path(tempfile.gettempdir()) / "netsanctum-nsp-cache"
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            root.chmod(0o700)
        except OSError:
            pass
        return root
    return root if root.is_dir() else None


def _nsp_spool_root() -> Path:
    """Scratch space for one resource or one container being assembled.

    It lives next to the container cache: the artifacts are the same order of
    magnitude, so they must share the volume that has room for a video.
    """
    root = _nsp_cache_root(create=True)
    assert root is not None
    spool = root / "spool"
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    return spool


def _chmod_private(path: Path) -> None:
    try:
        path.chmod(0o600)
    except OSError:
        pass


def nsp_cache_key(package_id: str, resources: list[dict]) -> str:
    """A stable key for one package's current resource list."""
    material = json.dumps(
        {"package_id": package_id, "resources": resources},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()
    return hashlib.sha256(material).hexdigest()[:32]


def _prune_nsp_cache(root: Path, *, now: float | None = None) -> None:
    """Drop artifacts older than the TTL. A live download keeps its own fd, so
    unlinking underneath it is safe and the next request simply rebuilds."""
    cutoff = (now if now is not None else time.time()) - NSP_CACHE_TTL_SECONDS
    # The spool is cleaned too: a build that died before its temporary file was
    # unlinked would otherwise leave a video on the storage volume forever.
    for directory in (root, root / "spool"):
        try:
            entries = list(directory.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue


def load_cached_nsp(cache_key: str) -> dict | None:
    """The cached artifact for *cache_key*: ``path``, ``size`` and ``sha256``."""
    root = _nsp_cache_root(create=False)
    if root is None:
        return None
    _prune_nsp_cache(root)
    pointer = root / f"{cache_key}.json"
    try:
        if time.time() - pointer.stat().st_mtime > NSP_CACHE_TTL_SECONDS:
            pointer.unlink(missing_ok=True)
            return None
        metadata = json.loads(pointer.read_text(encoding="utf-8"))
        sha256 = metadata["sha256"]
        size = int(metadata["size"])
        if not isinstance(sha256, str) or not SHA256_PATTERN.fullmatch(sha256):
            return None
        path = root / f"{cache_key}-{sha256}.nsp"
        if path.stat().st_size != size:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return {"path": path, "size": size, "sha256": sha256}


def load_cached_nsp_by_sha256(sha256: str, *, prefix: str = "") -> dict | None:
    """The spooled artifact whose bytes hash to *sha256*, or ``None``.

    A Range resume cannot carry the passphrase in a URL, so its ``If-Range``
    validator — the digest of the exact bytes the client already holds — is the
    only handle to the build being continued. Only a file whose own name starts
    with *prefix* and ends in that validated digest is eligible.
    """
    if not isinstance(sha256, str) or not SHA256_PATTERN.fullmatch(sha256):
        return None
    root = _nsp_cache_root(create=False)
    if root is None:
        return None
    _prune_nsp_cache(root)
    for path in root.glob(f"{prefix}*-{sha256}.nsp"):
        if not path.name.startswith(prefix):
            continue
        try:
            if path.is_file():
                return {"path": path, "size": path.stat().st_size, "sha256": sha256}
        except OSError:
            continue
    return None


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(STREAM_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def nsp_cache_temp_path(cache_key: str) -> Path:
    """A unique temporary path in the spool directory for one build."""
    root = _nsp_cache_root(create=True)
    assert root is not None
    fd, name = tempfile.mkstemp(prefix=f".{cache_key}-", suffix=".tmp", dir=root)
    os.close(fd)
    return Path(name)


def publish_cached_nsp(cache_key: str, tmp_path: Path, *, size: int, sha256: str) -> dict:
    """Atomically publish a finished build and point the key at it.

    The data file is named by its own digest, so a concurrent build can never
    serve a body that does not match the pointer it was read under.
    """
    root = _nsp_cache_root(create=True)
    assert root is not None
    data_path = root / f"{cache_key}-{sha256}.nsp"
    try:
        if data_path.exists() and data_path.stat().st_size == size:
            tmp_path.unlink(missing_ok=True)
        else:
            os.replace(tmp_path, data_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    _chmod_private(data_path)
    pointer_tmp = root / f".{cache_key}-{uuid.uuid4().hex}.json"
    pointer_tmp.write_text(json.dumps({"sha256": sha256, "size": size}), encoding="utf-8")
    _chmod_private(pointer_tmp)
    os.replace(pointer_tmp, root / f"{cache_key}.json")
    return {"path": data_path, "size": size, "sha256": sha256}


def write_cached_nsp(cache_key: str, write: Callable[[BinaryIO], None]) -> dict:
    """Build a container into the spool cache through *write* and publish it."""
    root = _nsp_cache_root(create=True)
    assert root is not None
    _prune_nsp_cache(root)
    tmp_path = nsp_cache_temp_path(cache_key)
    published = False
    try:
        with tmp_path.open("wb") as sink:
            write(sink)
            sink.flush()
            os.fsync(sink.fileno())
        size = tmp_path.stat().st_size
        artifact = publish_cached_nsp(cache_key, tmp_path, size=size, sha256=_sha256_file(tmp_path))
        published = True
        return artifact
    finally:
        if not published:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def nsp_manifest_entry(package_id: str, resources: list[dict] | None = None) -> dict:
    """The top-level ``nsp`` block every manifest carries.

    ``size`` and ``sha256`` stay ``null`` unless a build is already sitting in
    the spool cache; building one here would turn a manifest request into a full
    package compilation.
    """
    entry = {
        "url": f"/api/packages/{package_id}/nsp",
        "size": None,
        "sha256": None,
        "sealed": False,
    }
    if resources is not None:
        artifact = load_cached_nsp(nsp_cache_key(package_id, resources))
        if artifact is not None:
            entry["size"] = artifact["size"]
            entry["sha256"] = artifact["sha256"]
    return entry


def _validate_local_url(url: str, field: str) -> None:
    parsed = urlsplit(url)
    if not url.startswith("/") or parsed.scheme or parsed.netloc or parsed.fragment:
        raise ValueError(f"{field} must be a local absolute URL without a fragment: {url!r}")


def normalize_package_resources(resources: list[dict]) -> list[dict]:
    """Validate and de-duplicate resources while preserving manifest order."""
    normalized = []
    seen = {}
    for resource in resources:
        url = resource.get("url")
        resource_type = resource.get("type")
        if not isinstance(url, str) or not url:
            raise ValueError("Package resource URL must be a non-empty string")
        _validate_local_url(url, "Package resource URL")
        if resource_type not in RESOURCE_TYPES:
            raise ValueError(f"Unsupported package resource type: {resource_type!r}")
        size = resource.get("size")
        sha256 = resource.get("sha256")
        if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
            raise ValueError(f"Package resource size must be a non-negative integer: {url!r}")
        if sha256 is not None and (not isinstance(sha256, str) or not SHA256_PATTERN.fullmatch(sha256)):
            raise ValueError(f"Package resource sha256 must be lowercase hexadecimal: {url!r}")
        if url in seen:
            if seen[url] != resource:
                raise ValueError(f"Conflicting package resource definitions: {url!r}")
            continue
        normalized_resource = {**resource, "url": url, "type": resource_type}
        seen[url] = normalized_resource
        normalized.append(normalized_resource)
    return normalized


def _module_for_package(package_id: str):
    """The module record that owns *package_id*, or ``None``."""
    for record in module_registry.active_records():
        spec = record.spec
        if spec and spec.package_prefixes:
            if any(package_id.startswith(prefix) for prefix in spec.package_prefixes):
                return record
    return None


def _package_root_url(package_id: str) -> str:
    """The module's real dashboard URL for this package, never a placeholder."""
    record = _module_for_package(package_id)
    dashboard_url = record.spec.dashboard_url if record and record.spec else None
    if not dashboard_url:
        return f"/dashboard?package_id={package_id}"
    separator = "&" if "?" in dashboard_url else "?"
    return f"{dashboard_url}{separator}package_id={package_id}"


def _package_title(package_id: str) -> str:
    record = _module_for_package(package_id)
    if record and record.spec:
        return record.spec.title_en
    return package_id


def make_package_manifest(
    *,
    module_id: str,
    package_id: str,
    package_title: str,
    root_url: str,
    resources: list[dict],
) -> dict:
    """Build the versioned, module-agnostic offline package contract (NSP2)."""
    if not PACKAGE_ID_PATTERN.fullmatch(package_id):
        raise ValueError(f"Invalid package ID: {package_id!r}")
    _validate_local_url(root_url, "Package root URL")
    resources = normalize_package_resources(resources)
    record = next(
        (record for record in module_registry.active_records() if record.id == module_id and record.spec),
        None,
    )
    if not record or not record.spec or not record.spec.dashboard_url:
        raise RuntimeError(f"Active module {module_id!r} has no offline-capable dashboard")
    return {
        "schema_version": 2,
        "package": {
            "id": package_id,
            "title": package_title,
            "revision": 1,
            "root_url": root_url,
            "module": {
                "id": record.spec.id,
                "title": record.spec.title_en,
                "root_url": record.spec.dashboard_url,
            },
        },
        "root_url": root_url,
        "resources": resources,
        "nsp": nsp_manifest_entry(package_id, resources),
    }


async def get_resources_for_package(pkg_id: str) -> list:
    """Resolve package_id to its full list of resource dictionaries by querying database."""
    resolver = module_registry.package_resolver(pkg_id)
    if resolver is None:
        raise HTTPException(status_code=400, detail=f"No active package provider for: {pkg_id}")

    async with AsyncSessionLocal() as db:
        try:
            resources = await resolver(pkg_id, db)
        except ValueError as exc:
            # Resolvers reject an id they do not own with ValueError, and their
            # messages ("Invalid Vault package ID") are written to be shown —
            # a bad id is the caller's mistake, not a server fault. An
            # HTTPException raised by a resolver is a deliberate 400/404 and
            # is not caught here; a ValueError from normalizing the *result*
            # still escapes as a 500, because that list is ours to build.
            logger.warning("Package resolver rejected '%s': %s", pkg_id, exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return normalize_package_resources(resources)


async def _spool_response(
    response: httpx.Response,
    spool: tempfile.SpooledTemporaryFile[bytes],
) -> None:
    """Stream one HTTP response into a disk-backed spool, chunk by chunk."""
    async for chunk in response.aiter_bytes():
        if chunk:
            spool.write(chunk)
    spool.seek(0)


async def _populate_nsp(
    resources: list,
    client: httpx.AsyncClient,
    headers: dict,
    cookies: dict,
    package_info: dict,
    sink: BinaryIO,
    *,
    sealed: bool = False,
    passphrase: str | None = None,
    padded: bool | None = None,
) -> None:
    """Stream every packable resource into *sink* as one NSP2 container."""
    packable_resources = [res for res in resources if res.get("type") in PACKABLE_RESOURCE_TYPES]
    writer = NspWriter(
        sink,
        sealed=sealed,
        passphrase=passphrase,
        padded=padded,
    )
    spool_dir = _nsp_spool_root()
    semaphore = asyncio.Semaphore(1)
    for resource_spec in packable_resources:
        url = resource_spec["url"]
        async with semaphore:
            try:
                request = client.stream("GET", url, headers=headers, cookies=cookies)
                async with request as response:
                    if response.status_code != 200:
                        logger.warning("NSP pack failed for %s with code %s", url, response.status_code)
                        raise PackageResourceError(
                            f"Package resource {url} returned HTTP {response.status_code}"
                        )
                    mime = response.headers.get("content-type", "application/octet-stream")
                    spool = tempfile.SpooledTemporaryFile(
                        max_size=RESOURCE_SPOOL_MAX_BYTES,
                        dir=spool_dir,
                    )
                    try:
                        await _spool_response(response, spool)
                        writer.add_blob(
                            url=url,
                            stream_or_bytes=spool,
                            mime=mime,
                            rtype=resource_spec.get("type", "text"),
                        )
                    finally:
                        spool.close()
            except PackageResourceError:
                raise
            except Exception as exc:
                logger.error("NSP pack exception for %s: %s", url, exc)
                raise PackageResourceError(f"Could not fetch package resource {url}") from exc
    writer.finish(package_info)


async def build_nsp_to_file(
    resources: list,
    client: httpx.AsyncClient,
    headers: dict,
    cookies: dict,
    package_info: dict,
    *,
    sealed: bool = False,
    passphrase: str | None = None,
    padded: bool | None = None,
) -> tempfile.SpooledTemporaryFile[bytes]:
    """Build a complete NSP2 container into a spooled temporary file.

    Every resource is fetched with ``client.stream()`` and spooled to disk above
    a few MiB; :class:`NspWriter` writes the container straight into a tempfile.
    Neither a large video nor the finished package is ever assembled in RAM.
    """
    package_file = tempfile.SpooledTemporaryFile(
        max_size=PACKAGE_FILE_SPOOL_MAX_BYTES,
        dir=_nsp_spool_root(),
    )
    try:
        await _populate_nsp(
            resources,
            client,
            headers,
            cookies,
            package_info,
            package_file,
            sealed=sealed,
            passphrase=passphrase,
            padded=padded,
        )
        package_file.seek(0)
        return package_file
    except Exception:
        package_file.close()
        raise


async def build_nsp_cached(
    resources: list,
    client: httpx.AsyncClient,
    headers: dict,
    cookies: dict,
    package_info: dict,
    *,
    cache_key: str,
    sealed: bool = False,
    passphrase: str | None = None,
    padded: bool | None = None,
) -> dict:
    """Build one container directly into the spool cache and publish it.

    The finished file is named by its own SHA-256 and announced with a pointer,
    so concurrent downloads of the same package converge on one set of bytes and
    a Range resume reopens exactly what the first response streamed.
    """
    root = _nsp_cache_root(create=True)
    assert root is not None
    _prune_nsp_cache(root)
    tmp_path = nsp_cache_temp_path(cache_key)
    published = False
    try:
        with tmp_path.open("wb") as sink:
            await _populate_nsp(
                resources,
                client,
                headers,
                cookies,
                package_info,
                sink,
                sealed=sealed,
                passphrase=passphrase,
                padded=padded,
            )
            sink.flush()
            os.fsync(sink.fileno())
        size = tmp_path.stat().st_size
        artifact = publish_cached_nsp(cache_key, tmp_path, size=size, sha256=_sha256_file(tmp_path))
        published = True
        return artifact
    finally:
        if not published:
            try:
                tmp_path.unlink()
            except OSError:
                pass


async def stream_nsp_file(
    package_file: BinaryIO,
    start: int = 0,
    length: int | None = None,
) -> AsyncGenerator[bytes, None]:
    """Yield NSP2 data from a seekable file, optionally a byte slice."""
    try:
        package_file.seek(start)
        remaining = length
        while remaining is None or remaining > 0:
            read_len = STREAM_CHUNK_SIZE if remaining is None else min(STREAM_CHUNK_SIZE, remaining)
            if read_len <= 0:
                break
            chunk = package_file.read(read_len)
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk
    finally:
        package_file.close()


def nsp_file_response(
    package_file: BinaryIO,
    request: Request,
    *,
    filename: str,
    cache_control: str = "no-store",
    sha256: str | None = None,
) -> StreamingResponse:
    """Serve a finished NSP2 file with Range, ETag and ``If-Range`` support.

    The ETag is the strong digest of the exact bytes being served. A ranged
    request that carries a stale ``If-Range`` gets the full ``200`` body instead
    of a ``206`` slice, so a client cannot concatenate a prefix from one build
    with a tail from another.
    """
    package_file.seek(0, 2)  # EOF
    total_size = package_file.tell()

    if sha256 is None:
        hasher = hashlib.sha256()
        package_file.seek(0)
        while chunk := package_file.read(STREAM_CHUNK_SIZE):
            hasher.update(chunk)
        sha256 = hasher.hexdigest()
    etag = f'"{sha256}"'

    range_header = request.headers.get("range")
    range_parsed = _parse_range_header(range_header, total_size)
    if range_header and range_header.startswith("bytes=") and range_parsed is None:
        package_file.close()
        raise HTTPException(
            status_code=416,
            detail="Requested range not satisfiable",
            headers={"Content-Range": f"bytes */{total_size}", "ETag": etag},
        )

    common_headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Accept-Ranges": "bytes",
        "Cache-Control": cache_control,
        "X-Content-Type-Options": "nosniff",
        "ETag": etag,
        "X-NSP-Sha256": sha256,
    }

    if range_parsed is not None:
        if_range = request.headers.get("if-range")
        if if_range is not None and if_range.strip() != etag:
            # The client holds bytes from a different build. Rebuild from zero
            # rather than splice two containers together.
            range_parsed = None

    if range_parsed is not None:
        start, length = range_parsed
        common_headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{total_size}"
        common_headers["Content-Length"] = str(length)
        return StreamingResponse(
            stream_nsp_file(package_file, start=start, length=length),
            media_type="application/octet-stream",
            headers=common_headers,
            status_code=206,
        )

    common_headers["Content-Length"] = str(total_size)
    return StreamingResponse(
        stream_nsp_file(package_file, start=0, length=None),
        media_type="application/octet-stream",
        headers=common_headers,
    )


async def generate_nsp(
    resources: list,
    client: httpx.AsyncClient,
    headers: dict,
    cookies: dict,
    package_info: dict,
) -> AsyncGenerator[bytes, None]:
    """Asynchronously stream NSP2 container payload chunk by chunk."""
    package_file = await build_nsp_to_file(resources, client, headers, cookies, package_info)
    async for chunk in stream_nsp_file(package_file):
        yield chunk


@router.get("/{package_id}/nsp", include_in_schema=False)
async def download_package_nsp(package_id: str, request: Request, user=Depends(get_current_user)):
    """Serve the complete NetSanctum Package container (.nsp) with Range support.

    Returns ``Accept-Ranges: bytes`` and supports ``Range: bytes=...`` → 206 Partial Content.
    An unsatisfiable range answers 416 with ``Content-Range: bytes */<size>``.
    Also returns ``Cache-Control: no-store`` and ``X-Content-Type-Options: nosniff``.
    """
    if not PACKAGE_ID_PATTERN.fullmatch(package_id):
        raise HTTPException(status_code=400, detail="Invalid package ID")
    # Resolve all resources to be packed
    resources = await get_resources_for_package(package_id)
    if not resources:
        raise HTTPException(status_code=404, detail="No package resources found to package.")

    record = _module_for_package(package_id)
    module_id = record.spec.id if record and record.spec else "unknown"

    # Build package_info from real module metadata, not a guessed placeholder.
    manifest = make_package_manifest(
        module_id=module_id,
        package_id=package_id,
        package_title=_package_title(package_id),
        root_url=_package_root_url(package_id),
        resources=resources,
    )

    # Prepare authorization forwarding
    headers: dict[str, str] = {}
    auth_header = request.headers.get("authorization")
    if auth_header:
        headers["authorization"] = auth_header
    # A module may gate its endpoints on a header of its own, and the package
    # builder fetches them exactly like a browser would.
    for header in module_registry.package_headers():
        if value := request.headers.get(header):
            headers[header] = value

    cookies: dict[str, str] = {}
    access_token = request.cookies.get("access_token")
    if access_token:
        cookies["access_token"] = access_token

    cache_key = nsp_cache_key(package_id, resources)
    artifact = load_cached_nsp(cache_key)
    if artifact is None:
        # Build internal httpx client targeting our own FastAPI instance
        from app.main import app

        try:
            transport = httpx.ASGITransport(app=app)
            client = httpx.AsyncClient(transport=transport, base_url=str(request.base_url))
        except AttributeError:
            # Fallback for older httpx versions
            client = httpx.AsyncClient(app=app, base_url=str(request.base_url))

        # Fetch before response headers are sent, so an incomplete package is never reported as successful.
        try:
            async with client:
                artifact = await build_nsp_cached(
                    resources,
                    client,
                    headers,
                    cookies,
                    manifest,
                    cache_key=cache_key,
                )
        except PackageResourceError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    package_file = artifact["path"].open("rb")
    return nsp_file_response(
        package_file,
        request,
        filename=f"{package_id}.nsp",
        sha256=artifact["sha256"],
    )


def make_hybrid_manifest(pkg_id: str, original_manifest: dict) -> dict:
    """Transform a standard manifest with a list of resources into a hybrid manifest that includes the .nsp container."""
    if not PACKAGE_ID_PATTERN.fullmatch(pkg_id):
        raise ValueError(f"Invalid package ID: {pkg_id!r}")
    original_resources = original_manifest.get("resources", [])

    # Binary and sealed files stay standalone resources; sealed ones additionally
    # never enter the plaintext container (see PACKABLE_RESOURCE_TYPES).
    standalone_resources = [res for res in original_resources if res.get("type") in STANDALONE_RESOURCE_TYPES]
    packable = [res for res in original_resources if res.get("type") in PACKABLE_RESOURCE_TYPES]
    if not packable:
        # Nothing to pack (e.g. a sealed-only package): a container with an empty
        # index would only force a useless download every refresh.
        new_manifest = original_manifest.copy()
        new_manifest["resources"] = standalone_resources
        new_manifest.setdefault("nsp", nsp_manifest_entry(pkg_id, original_resources))
        return new_manifest

    # Add the NSP container resource
    container_url = f"/api/packages/{pkg_id}/nsp"
    standalone_resources.append({"url": container_url, "type": "container"})

    new_manifest = original_manifest.copy()
    new_manifest["resources"] = standalone_resources
    new_manifest.setdefault("nsp", nsp_manifest_entry(pkg_id, original_resources))
    return new_manifest
