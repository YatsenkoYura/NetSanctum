"""Rebuilding the image from the Control Center.

The application has no access to Docker and cannot rebuild itself. It writes down
which module repositories it wants; the ``builder`` service (``scripts/builder.sh``),
which holds the Docker socket and takes nothing else from outside, builds the image
with them and replaces the containers. The two share one volume in each direction,
so neither can plant a file where the other writes.
"""

import os
import re
import secrets
import time
from pathlib import Path

# The builder checks the same pattern: it does not trust what arrives.
REPOSITORY = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~-]+)+(#[A-Za-z0-9._/-]+)?")
MAX_REPOSITORIES = 50
# The marker ``scripts/module_build.py`` leaves in a folder it fetched.
MARKER = ".external"
HEARTBEAT_TIMEOUT = 20
LOG_LINES = 40
MODULES_DIR = Path(__file__).resolve().parents[1] / "modules"
COMMIT = re.compile(r"[0-9a-f]{40}")
GIT_ADVERTISEMENT = "application/x-git-upload-pack-advertisement"


class BuilderError(Exception):
    """A refusal the owner reads: ``code`` is translated, ``detail`` is not."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _requests() -> Path:
    return Path(os.getenv("BUILDER_REQUESTS_DIR") or "/app/builder/requests")


def _status() -> Path:
    return Path(os.getenv("BUILDER_STATUS_DIR") or "/app/builder/status")


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def available() -> bool:
    """Whether a builder is there to answer."""
    beat = _read(_status() / "heartbeat").strip()
    return beat.isdigit() and time.time() - int(beat) < HEARTBEAT_TIMEOUT


def installed() -> list[dict[str, str]]:
    """Modules of the running image that came from their own repository."""
    found = []
    for marker in sorted(MODULES_DIR.glob(f"*/{MARKER}")):
        # An image built before commits were recorded has the first line only.
        item, _, commit = marker.read_text().strip().partition("\n")
        url, _, ref = item.partition("#")
        found.append({"id": marker.parent.name, "url": url, "ref": ref, "commit": commit})
    return found


def repository(url: str, ref: str = "") -> str:
    url, ref = url.strip(), ref.strip()
    item = f"{url}#{ref}" if ref else url
    if "#" in url or "@" in url or not REPOSITORY.fullmatch(item):
        raise BuilderError("url")
    return item


def current() -> list[str]:
    return [repository(module["url"], module["ref"]) for module in installed()]


def _advertised_refs(payload: bytes) -> dict[str, str]:
    """``ref -> commit`` from a git smart-HTTP advertisement (pkt-lines, protocol v0)."""
    refs: dict[str, str] = {}
    position = 0
    while position + 4 <= len(payload):
        try:
            length = int(payload[position : position + 4], 16)
        except ValueError:
            break
        if length == 0:
            position += 4
            continue
        if length < 4:
            break
        line = payload[position + 4 : position + length].split(b"\0", 1)[0]
        position += length
        commit, _, name = line.decode("ascii", "replace").strip().partition(" ")
        if COMMIT.fullmatch(commit) and name:
            refs.setdefault(name, commit)
    return refs


def _resolve(refs: dict[str, str], ref: str) -> str | None:
    """The commit a fetch of ``ref`` takes, by git's own order: a tag before a branch."""
    if not ref:
        return refs.get("HEAD")
    for name in (f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", f"refs/heads/{ref}", ref):
        if name in refs:
            return refs[name]
    return None


def latest_commit(url: str, ref: str = "") -> str:
    """The commit a rebuild would fetch for this repository now, without fetching it."""
    from app.core.remote_fetch import RemoteFetchError, fetch_bytes_checked

    if COMMIT.fullmatch(ref):
        return ref
    try:
        payload, _, _ = fetch_bytes_checked(
            f"{repository(url).removesuffix('/')}/info/refs?service=git-upload-pack",
            # Some hosts answer a client that does not look like git with the dumb protocol.
            headers={"User-Agent": "git/2.47.0"},
            allowed_content_prefixes=(GIT_ADVERTISEMENT,),
            max_bytes=4 * 1024 * 1024,
            connect_timeout=5,
            read_timeout=10,
            request_attempts=1,
        )
    except RemoteFetchError as exc:
        raise BuilderError("check", str(exc)) from exc
    commit = _resolve(_advertised_refs(payload), ref)
    if not commit:
        raise BuilderError("check", ref or "HEAD")
    return commit


def _check(module: dict[str, str]) -> dict[str, str]:
    if COMMIT.fullmatch(module["ref"]):
        return {"state": "pinned", "latest": module["ref"]}
    try:
        latest = latest_commit(module["url"], module["ref"])
    except BuilderError as exc:
        return {"state": "unknown", "latest": "", "error": exc.detail}
    return {"state": "current" if latest == module["commit"] else "available", "latest": latest}


def check_updates() -> dict[str, dict[str, str]]:
    """For each installed module: ``state`` (current, available, pinned or unknown) and ``latest``.

    A module pinned to a commit never changes; any other takes its branch's newest
    commit on every rebuild, so ``available`` is what the next rebuild brings in.
    """
    from concurrent.futures import ThreadPoolExecutor

    modules = installed()
    if not modules:
        return {}
    with ThreadPoolExecutor(max_workers=min(8, len(modules))) as pool:
        return dict(zip((module["id"] for module in modules), pool.map(_check, modules), strict=True))


def status() -> dict[str, str]:
    """What the builder last did: ``id``, ``phase``, ``error`` and the log's end."""
    fields = dict(line.split("=", 1) for line in _read(_status() / "state").splitlines() if "=" in line)
    log = _read(_status() / "log").splitlines()[-LOG_LINES:]
    return {
        "id": fields.get("id", ""),
        "phase": fields.get("phase", "idle"),
        "error": fields.get("error", ""),
        "log": "\n".join(log),
    }


def busy() -> bool:
    pending = _read(_requests() / "request").partition("\n")[0].removeprefix("id=")
    state = status()
    return bool(pending) and (pending != state["id"] or state["phase"] not in {"done", "failed"})


def request(repositories: list[str]) -> str:
    """Ask for an image with exactly these module repositories."""
    if not available():
        raise BuilderError("unavailable")
    if busy():
        raise BuilderError("busy")
    if len(repositories) > MAX_REPOSITORIES or not all(map(REPOSITORY.fullmatch, repositories)):
        raise BuilderError("url")
    request_id = secrets.token_hex(8)
    text = "".join(f"{line}\n" for line in [f"id={request_id}", *(f"module={item}" for item in repositories)])
    try:
        temporary = _requests() / "request.tmp"
        temporary.write_text(text)
        temporary.replace(_requests() / "request")
    except OSError as exc:
        raise BuilderError("io", str(exc)) from exc
    return request_id
