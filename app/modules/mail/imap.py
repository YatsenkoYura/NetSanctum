"""Reading a mailbox without changing it.

`imaplib` blocks, so everything here is meant to be run in a worker thread, and
takes plain values rather than database objects.
"""

import email
import hashlib
import imaplib
import re
from collections.abc import Callable
from dataclasses import dataclass
from email.message import Message

TIMEOUT_SECONDS = 30
# Message ids are asked about in groups so that one command line stays short.
_HEADER_BATCH = 500
_HEADER_FIELDS = "(FLAGS BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE FROM SUBJECT)])"
_FLAGS = re.compile(rb"FLAGS \(([^)]*)\)")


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


def _open(connection: Connection) -> imaplib.IMAP4:
    kind = imaplib.IMAP4_SSL if connection.use_ssl else imaplib.IMAP4
    return kind(connection.host, connection.port, timeout=TIMEOUT_SECONDS)


def fetch_inbox(
    connection: Connection,
    *,
    criteria: str,
    limit: int,
    is_known: Callable[[str], bool],
) -> list[Fetched]:
    """The newest `limit` letters that are not stored yet.

    The mailbox is opened read-only and bodies are peeked at, so nothing is
    marked as read. That also means "unread" no longer shrinks with every sync,
    which is why stored letters are skipped *before* the limit is applied.
    """
    client = _open(connection)
    try:
        client.login(connection.username, connection.password)
        status, _ = client.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Не удалось открыть INBOX")
        status, data = client.search(None, criteria)
        if status != "OK":
            raise RuntimeError("Сервер отклонил поиск писем")
        numbers = (data[0] or b"").split()

        wanted: list[tuple[bytes, str, bool]] = []
        end = len(numbers)
        while end > 0 and len(wanted) < limit:
            batch = numbers[max(0, end - _HEADER_BATCH) : end]
            end -= len(batch)
            status, data = client.fetch(b",".join(batch).decode(), _HEADER_FIELDS)
            if status != "OK":
                raise RuntimeError("Сервер не отдал заголовки писем")
            for number, headers, seen in sorted(_responses(data), key=lambda r: -int(r[0])):
                key = message_key(headers)
                if len(wanted) < limit and not is_known(key):
                    wanted.append((number, key, seen))

        fetched = []
        for number, key, seen in reversed(wanted):
            status, data = client.fetch(number.decode(), "(BODY.PEEK[])")
            if status != "OK":
                continue
            for _, raw, _seen in _responses(data):
                fetched.append(Fetched(key=key, message=email.message_from_bytes(raw), seen=seen))
                break
        return fetched
    finally:
        try:
            client.logout()
        except Exception:
            client.shutdown()
