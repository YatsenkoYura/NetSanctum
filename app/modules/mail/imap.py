"""Reading a mailbox without changing it.

`imaplib` blocks, so everything here is meant to be run in a worker thread, and
takes plain values rather than database objects.
"""

import email
import hashlib
import imaplib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message
from functools import partial

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 30
# Message ids are asked about in groups so that one command line stays short.
_HEADER_BATCH = 500
_HEADER_FIELDS = "(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM SUBJECT)])"
_FLAGS = re.compile(rb"FLAGS \(([^)]*)\)")
_LISTED = re.compile(rb'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$')
# Local folder, the SPECIAL-USE mark for it (RFC 6154), and the names servers
# without the mark commonly use. Drafts are left alone: they change under us.
_SPECIAL_FOLDERS = (
    ("sent", b"\\Sent", ("sent", "sent messages", "sent items")),
    ("spam", b"\\Junk", ("spam", "junk")),
    ("trash", b"\\Trash", ("trash", "deleted messages", "deleted items")),
    ("archive", b"\\Archive", ("archive",)),
)
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


@dataclass(frozen=True)
class Connection:
    host: str
    port: int
    username: str
    password: str
    use_ssl: bool


@dataclass(frozen=True)
class Fetched:
    key: str
    message: Message
    seen: bool


def message_key(headers: bytes) -> str:
    """What identifies a letter: its Message-ID, or its headers if it has none."""
    declared = email.message_from_bytes(headers).get("Message-ID")
    declared = " ".join(str(declared).split()) if declared else ""
    if declared:
        return declared[:256]
    return f"<{hashlib.sha256(headers.strip()).hexdigest()}@netsanctum.local>"


def _responses(data: list) -> list[tuple[bytes, bytes, bool]]:
    """(sequence number, literal, seen) for each message in a FETCH reply.

    A server may put FLAGS before the literal or after it, in the closing part.
    """
    found = []
    for index, part in enumerate(data):
        if not isinstance(part, tuple):
            continue
        meta, literal = part[0], part[1]
        tail = data[index + 1] if index + 1 < len(data) and isinstance(data[index + 1], bytes) else b""
        flags = _FLAGS.search(meta) or _FLAGS.search(tail)
        found.append((meta.split()[0], literal, bool(flags and b"\\Seen" in flags.group(1))))
    return found


@dataclass(frozen=True)
class FolderResult:
    folder: str
    letters: list[Fetched]
    # Stored letters the server now reports as read.
    seen: set[str]


def since(day) -> str:
    """The IMAP form of a date; `strftime` would follow the locale."""
    return f"SINCE {day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def special_folders(listing: list) -> dict[str, str]:
    """Local folder name to the server's name for it, as it has to be selected."""
    listed = []
    for line in listing:
        if isinstance(line, bytes) and (match := _LISTED.match(line)):
            listed.append((match["flags"].split(), match["name"].decode("ascii", "replace")))
    found = {}
    for local, mark, names in _SPECIAL_FOLDERS:
        marked = [name for flags, name in listed if mark.lower() in (flag.lower() for flag in flags)]
        named = [name for _, name in listed if name.strip('"').lower() in names]
        if chosen := (marked or named):
            found[local] = chosen[0]
    return found


def _open(connection: Connection) -> imaplib.IMAP4:
    kind = imaplib.IMAP4_SSL if connection.use_ssl else imaplib.IMAP4
    return kind(connection.host, connection.port, timeout=TIMEOUT_SECONDS)


def _read_folder(
    client: imaplib.IMAP4,
    *,
    criteria: str,
    limit: int,
    is_known: Callable[[str], bool],
) -> tuple[list[Fetched], set[str]]:
    """The newest `limit` letters of the selected folder that are not stored yet."""
    status, data = client.search(None, criteria)
    if status != "OK":
        raise RuntimeError("Сервер отклонил поиск писем")
    numbers = (data[0] or b"").split()

    wanted: list[tuple[bytes, str, bool]] = []
    seen_known: set[str] = set()
    end = len(numbers)
    while end > 0 and len(wanted) < limit:
        batch = numbers[max(0, end - _HEADER_BATCH) : end]
        end -= len(batch)
        status, data = client.fetch(b",".join(batch).decode(), _HEADER_FIELDS)
        if status != "OK":
            raise RuntimeError("Сервер не отдал заголовки писем")
        for number, headers, seen in sorted(_responses(data), key=lambda r: -int(r[0])):
            key = message_key(headers)
            if is_known(key):
                if seen:
                    seen_known.add(key)
            elif len(wanted) < limit:
                wanted.append((number, key, seen))

    fetched = []
    for number, key, seen in reversed(wanted):
        status, data = client.fetch(number.decode(), "(BODY.PEEK[])")
        if status != "OK":
            continue
        for _, raw, _seen in _responses(data):
            fetched.append(Fetched(key=key, message=email.message_from_bytes(raw), seen=seen))
            break
    return fetched, seen_known


def fetch_mailbox(
    connection: Connection,
    *,
    criteria: Callable[[str], str],
    limit: int,
    is_known: Callable[[str, str], bool],
) -> list[FolderResult]:
    """Read INBOX and the special folders without changing any of them.

    Folders are opened read-only and bodies are peeked at, so nothing is marked
    as read. That also means "unread" no longer shrinks with every sync, which
    is why stored letters are skipped *before* the limit is applied.

    `criteria` and `is_known` are asked per local folder name. A special folder
    that cannot be read is left out; an INBOX that cannot is an error.
    """
    client = _open(connection)
    try:
        client.login(connection.username, connection.password)
        status, listing = client.list()
        folders = {"inbox": "INBOX", **(special_folders(listing) if status == "OK" else {})}

        results = []
        for local, remote in folders.items():
            try:
                status, _ = client.select(remote, readonly=True)
                if status != "OK":
                    raise RuntimeError(f"Не удалось открыть папку {remote}")
                letters, seen = _read_folder(
                    client,
                    criteria=criteria(local),
                    limit=limit,
                    is_known=partial(is_known, local),
                )
            except (RuntimeError, imaplib.IMAP4.error):
                if local == "inbox":
                    raise
                logger.warning("mail folder %s could not be read", local, exc_info=True)
                continue
            results.append(FolderResult(folder=local, letters=letters, seen=seen))
        return results
    finally:
        try:
            client.logout()
        except Exception:
            client.shutdown()
