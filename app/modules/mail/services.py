"""Business logic for the Mail module."""

import base64
import hashlib
import re
import smtplib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.header import decode_header, make_header
from email.message import Message
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import format_datetime, formataddr, getaddresses, make_msgid, parsedate_to_datetime
from functools import partial

import anyio
from sqlalchemy import and_, case, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.mail_encryption import decrypt_or_raise, encrypt_secret
from app.modules.mail import imap
from app.modules.mail.models import (
    MailAccount,
    MailAttachment,
    MailContact,
    MailDeletedMessage,
    MailFolder,
    MailMessage,
)
from app.modules.mail.sanitize import html_to_text, sanitize_html
from app.modules.mail.schemas import (
    FolderCreate,
    MailAccountCreate,
    MailAccountUpdate,
    MessageCreate,
    MessageUpdate,
)

SYSTEM_FOLDERS = ("inbox", "sent", "drafts", "trash", "spam", "archive")

MAX_INLINE_IMAGE_SIZE = 2 * 1024 * 1024  # 2 MB per inline image
MAX_ATTACHMENT_SIZE = 10 * 1024 * 1024  # 10 MB per attachment


@dataclass
class _ExtractedBody:
    body_html: str | None
    body_text: str | None
    inline_images: list[dict]  # [{filename, cid, content_type, data}]
    attachments: list[dict]  # [{filename, content_type, size, data}]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _normalize_email(value: str) -> str:
    return value.strip().lower()


def _decode_mime_header(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        decoded = str(make_header(decode_header(value)))
    except Exception:
        decoded = value
    decoded = decoded.strip()
    return decoded or None


def _parse_addresses(value: str | None) -> tuple[str | None, str | None, list[tuple[str | None, str]]]:
    if not value:
        return None, None, []
    parsed = [(name.strip() or None, addr.strip()) for name, addr in getaddresses([value]) if addr.strip()]
    first_name = parsed[0][0] if parsed else None
    first_email = parsed[0][1] if parsed else None
    return first_name, first_email, parsed


def _extract_body(msg: Message) -> _ExtractedBody:
    html_parts: list[str] = []
    text_parts: list[str] = []
    inline_images: list[dict] = []
    attachments: list[dict] = []

    def _get_payload_content(part) -> bytes | None:
        try:
            return part.get_payload(decode=True)
        except Exception:
            return None

    def _decode_payload(payload: bytes | None, part) -> str:
        if payload is None:
            raw = part.get_payload()
            charset = part.get_content_charset() or "utf-8"
            if isinstance(raw, bytes):
                try:
                    return raw.decode(charset, errors="replace")
                except Exception:
                    return raw.decode("utf-8", errors="replace")
            return str(raw) if raw is not None else ""
        charset = part.get_content_charset() or "utf-8"
        try:
            return payload.decode(charset, errors="replace")
        except Exception:
            return payload.decode("utf-8", errors="replace")

    def _walk_part(part):
        disposition = (part.get("Content-Disposition") or "").lower()
        content_type = part.get_content_type()
        payload = _get_payload_content(part)
        cid = part.get("Content-ID")
        filename = _decode_mime_header(part.get_filename())

        if "attachment" in disposition:
            if payload is not None and len(payload) <= MAX_ATTACHMENT_SIZE:
                attachments.append(
                    {
                        "filename": filename or "attachment",
                        "content_type": content_type,
                        "size": len(payload),
                        "data": payload,
                    }
                )
            return

        if content_type.startswith("image/") and cid:
            if payload is not None and len(payload) <= MAX_INLINE_IMAGE_SIZE:
                inline_images.append(
                    {
                        "filename": filename or f"image_{uuid.uuid4().hex[:8]}",
                        "cid": cid.strip("<>"),
                        "content_type": content_type,
                        "data": payload,
                    }
                )
            return

        if part.is_multipart():
            for subpart in part.walk():
                if subpart is part:
                    continue
                _walk_part(subpart)
        else:
            if content_type == "text/html":
                html_parts.append(_decode_payload(payload, part))
            elif content_type == "text/plain":
                text_parts.append(_decode_payload(payload, part))

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            _walk_part(part)
    else:
        payload = _get_payload_content(msg)
        if msg.get_content_type() == "text/html":
            html_parts.append(_decode_payload(payload, msg))
        else:
            text_parts.append(_decode_payload(payload, msg))

    body_html = "\n".join(p for p in html_parts if p).strip() or None
    body_text = "\n".join(p for p in text_parts if p).strip() or None
    if body_html and not body_text:
        body_text = html_to_text(body_html)

    return _ExtractedBody(
        body_html=body_html,
        body_text=body_text,
        inline_images=inline_images,
        attachments=attachments,
    )


def _parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except Exception:
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


async def ensure_system_folders(db: AsyncSession, user_id: int) -> None:
    """Create default system folders for a user if they don't exist."""
    existing = await db.execute(
        select(MailFolder.name).where(
            MailFolder.user_id == user_id,
            MailFolder.name.in_(SYSTEM_FOLDERS),
        )
    )
    existing_names = set(existing.scalars().all())

    for name in SYSTEM_FOLDERS:
        if name not in existing_names:
            db.add(MailFolder(user_id=user_id, name=name, is_system=True))

    await db.commit()


async def get_or_create_folder(
    db: AsyncSession, user_id: int, name: str, is_system: bool = False
) -> MailFolder:
    """Get an existing folder or create a new one."""
    result = await db.execute(
        select(MailFolder).where(MailFolder.user_id == user_id, MailFolder.name == name)
    )
    folder = result.scalar_one_or_none()
    if folder is not None:
        return folder

    folder = MailFolder(user_id=user_id, name=name, is_system=is_system)
    db.add(folder)
    await db.commit()
    await db.refresh(folder)
    return folder


# --- Folder CRUD ---


async def list_folders(db: AsyncSession, user_id: int) -> list[MailFolder]:
    """List all folders for a user, system folders first."""
    result = await db.execute(
        select(MailFolder)
        .where(MailFolder.user_id == user_id)
        .order_by(MailFolder.is_system.desc(), MailFolder.name.asc())
    )
    return list(result.scalars().all())


async def create_folder(db: AsyncSession, user_id: int, payload: FolderCreate) -> MailFolder:
    """Create a new user folder."""
    name = payload.name.strip()
    existing = await db.execute(
        select(MailFolder).where(MailFolder.user_id == user_id, MailFolder.name == name)
    )
    if existing.scalar_one_or_none() is not None:
        raise ValueError(f"Folder '{name}' already exists")

    folder = MailFolder(user_id=user_id, name=name, is_system=False)
    db.add(folder)
    await db.commit()
    await db.refresh(folder)
    return folder


async def update_folder(db: AsyncSession, user_id: int, folder_id: int, name: str) -> MailFolder | None:
    """Rename a user folder."""
    result = await db.execute(
        select(MailFolder).where(
            MailFolder.id == folder_id,
            MailFolder.user_id == user_id,
            MailFolder.is_system.is_(False),
        )
    )
    folder = result.scalar_one_or_none()
    if folder is None:
        return None

    folder.name = name.strip()
    await db.commit()
    await db.refresh(folder)
    return folder


async def delete_folder(db: AsyncSession, user_id: int, folder_id: int) -> bool:
    """Delete a user folder (messages are kept, folder_id becomes NULL)."""
    result = await db.execute(
        select(MailFolder).where(
            MailFolder.id == folder_id,
            MailFolder.user_id == user_id,
            MailFolder.is_system.is_(False),
        )
    )
    folder = result.scalar_one_or_none()
    if folder is None:
        return False

    await db.delete(folder)
    await db.commit()
    return True


# --- Threads ---

_MESSAGE_ID = re.compile(r"<[^<>\s]+>")


def _references(*headers: str | None) -> list[str]:
    """Message ids named by References and In-Reply-To, oldest first."""
    found = (item[:256] for header in headers if header for item in _MESSAGE_ID.findall(header))
    return list(dict.fromkeys(found))


async def find_thread_id(
    db: AsyncSession, user_id: int, message_id: str | None, references: list[str]
) -> str:
    """The conversation a letter belongs to.

    A stored relative decides it. Otherwise it is derived from the first letter
    of the conversation, so replies that arrive before their parent still meet.
    """
    related = [*references, *([message_id] if message_id else [])]
    if related:
        result = await db.execute(
            select(MailMessage.thread_id)
            .where(
                MailMessage.user_id == user_id,
                or_(MailMessage.message_id.in_(related), MailMessage.in_reply_to.in_(related)),
                MailMessage.thread_id.is_not(None),
            )
            .order_by(MailMessage.id)
            .limit(1)
        )
        if existing := result.scalar_one_or_none():
            return existing
    root = references[0] if references else message_id
    return hashlib.sha256(root.encode()).hexdigest()[:16] if root else uuid.uuid4().hex[:16]


# --- Message CRUD ---


async def list_messages(
    db: AsyncSession,
    user_id: int,
    *,
    folder_id: int | None = None,
    folder_name: str | None = None,
    starred: bool | None = None,
    read: bool | None = None,
    q: str | None = None,
    account: MailAccount | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[MailMessage]:
    """List messages with optional filters."""
    query = select(MailMessage).where(MailMessage.user_id == user_id)

    if folder_id is not None:
        query = query.where(MailMessage.folder_id == folder_id)
    if folder_name is not None:
        query = query.join(MailFolder, MailMessage.folder_id == MailFolder.id).where(
            MailFolder.user_id == user_id,
            MailFolder.name == folder_name,
        )
    if starred is not None:
        query = query.where(MailMessage.is_starred.is_(starred))
    if read is not None:
        query = query.where(MailMessage.is_read.is_(read))

    if account is not None:
        # Letters stored before they carried their mailbox can only be matched
        # by address, which misses blind copies and mailing lists.
        pattern = f"%{_normalize_email(account.email_address)}%"
        by_address = or_(
            func.lower(func.coalesce(MailMessage.sender_email, "")).like(pattern),
            func.lower(func.coalesce(MailMessage.recipient_emails, "")).like(pattern),
        )
        query = query.where(
            or_(MailMessage.account_id == account.id, and_(MailMessage.account_id.is_(None), by_address))
        )

    if q:
        term = f"%{q.strip().lower()}%"
        query = query.where(
            (func.lower(func.coalesce(MailMessage.subject, "")).like(term))
            | (func.lower(func.coalesce(MailMessage.sender_name, "")).like(term))
            | (func.lower(func.coalesce(MailMessage.sender_email, "")).like(term))
            | (func.lower(func.coalesce(MailMessage.recipient_emails, "")).like(term))
            | (func.lower(func.coalesce(MailMessage.body_text, "")).like(term))
        )

    query = (
        query.order_by(
            MailMessage.sent_at.desc().nullslast(),
            MailMessage.created_at.desc(),
        )
        .limit(limit)
        .offset(offset)
    )

    result = await db.execute(query)
    return list(result.scalars().unique().all())


async def get_message(db: AsyncSession, user_id: int, message_id: int) -> MailMessage | None:
    """Get a single message by id."""
    result = await db.execute(
        select(MailMessage)
        .where(MailMessage.id == message_id, MailMessage.user_id == user_id)
        .options(selectinload(MailMessage.folder))
    )
    return result.scalar_one_or_none()


async def create_message(
    db: AsyncSession,
    user_id: int,
    payload: MessageCreate,
    folder_id: int | None = None,
    *,
    sender_name: str | None = None,
    sender_email: str | None = None,
    recipient_names: str | None = None,
    is_read: bool = True,
    sent_at: datetime | None = None,
    received_at: datetime | None = None,
    message_id: str | None = None,
    thread_id: str | None = None,
    raw_source: str | None = None,
    account_id: int | None = None,
) -> MailMessage:
    """Store a new message."""
    now = _utcnow()
    to_values = [value.strip() for value in payload.to if value and value.strip()]
    msg = MailMessage(
        user_id=user_id,
        folder_id=folder_id,
        account_id=account_id,
        thread_id=thread_id
        or await find_thread_id(db, user_id, message_id, _references(payload.in_reply_to)),
        message_id=message_id,
        subject=payload.subject,
        body_html=sanitize_html(payload.body_html),
        body_text=payload.body_text,
        in_reply_to=payload.in_reply_to,
        sender_name=sender_name,
        sender_email=sender_email,
        recipient_names=recipient_names,
        recipient_emails=", ".join(to_values),
        sent_at=sent_at or now,
        received_at=received_at,
        raw_source=raw_source,
        created_at=now,
        updated_at=now,
        is_read=is_read,
    )
    db.add(msg)
    await db.commit()
    await db.refresh(msg)
    await extract_contacts_from_message(db, user_id, msg)
    return msg


async def update_message(db: AsyncSession, message: MailMessage, payload: MessageUpdate) -> MailMessage:
    """Update message fields."""
    if payload.subject is not None:
        message.subject = payload.subject
    if payload.body_html is not None:
        message.body_html = sanitize_html(payload.body_html)
    if payload.body_text is not None:
        message.body_text = payload.body_text
    if payload.is_starred is not None:
        message.is_starred = payload.is_starred
    if payload.is_read is not None:
        message.is_read = payload.is_read
    if payload.folder_id is not None:
        message.folder_id = payload.folder_id
    message.updated_at = _utcnow()
    await db.commit()
    await db.refresh(message)
    return message


async def delete_message(db: AsyncSession, message: MailMessage) -> None:
    """Delete a message here. The server keeps it, so remember not to bring it back."""
    if message.message_id:
        db.add(
            MailDeletedMessage(
                user_id=message.user_id, account_id=message.account_id, message_id=message.message_id
            )
        )
    await db.delete(message)
    await db.commit()


async def mark_as_read(db: AsyncSession, user_id: int, message_id: int) -> MailMessage | None:
    """Mark a message as read."""
    message = await get_message(db, user_id, message_id)
    if message is None:
        return None
    if not message.is_read:
        message.is_read = True
        message.updated_at = _utcnow()
        await db.commit()
        await db.refresh(message)
    return message


async def get_thread(db: AsyncSession, user_id: int, thread_id: str, limit: int = 100) -> list[MailMessage]:
    """Get all messages in a thread."""
    result = await db.execute(
        select(MailMessage)
        .where(MailMessage.user_id == user_id, MailMessage.thread_id == thread_id)
        .order_by(MailMessage.sent_at.asc().nullsfirst(), MailMessage.created_at.asc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_thread_summary(db: AsyncSession, user_id: int, message_id: int) -> dict | None:
    """Get thread summary for a message."""
    message = await get_message(db, user_id, message_id)
    if message is None or message.thread_id is None:
        return None

    messages = await get_thread(db, user_id, message.thread_id)
    if not messages:
        return None

    unread_count = sum(1 for m in messages if not m.is_read)
    last_at = max((m.sent_at or m.created_at) for m in messages)
    return {
        "thread_id": message.thread_id,
        "subject": message.subject or "(no subject)",
        "message_count": len(messages),
        "unread_count": unread_count,
        "last_at": last_at,
    }


# --- Contact CRUD ---


async def list_contacts(db: AsyncSession, user_id: int) -> list[MailContact]:
    """List all contacts for a user."""
    result = await db.execute(
        select(MailContact)
        .where(MailContact.user_id == user_id)
        .order_by(func.coalesce(MailContact.name, MailContact.email).asc())
    )
    return list(result.scalars().all())


async def create_contact(db: AsyncSession, user_id: int, email: str, name: str | None = None) -> MailContact:
    """Create or update a contact."""
    normalized = _normalize_email(email)[:256]
    name = name[:256] if name else name
    result = await db.execute(
        select(MailContact).where(
            MailContact.user_id == user_id,
            MailContact.email == normalized,
        )
    )
    contact = result.scalar_one_or_none()
    if contact is not None:
        if name is not None and name.strip():
            contact.name = name.strip()
        contact.is_trusted = True
        await db.commit()
        await db.refresh(contact)
        return contact

    contact = MailContact(
        user_id=user_id,
        email=normalized,
        name=name.strip() if name and name.strip() else None,
        is_trusted=True,
    )
    db.add(contact)
    await db.commit()
    await db.refresh(contact)
    return contact


async def delete_contact(db: AsyncSession, user_id: int, contact_id: int) -> bool:
    """Delete a contact."""
    result = await db.execute(
        select(MailContact).where(MailContact.id == contact_id, MailContact.user_id == user_id)
    )
    contact = result.scalar_one_or_none()
    if contact is None:
        return False
    await db.delete(contact)
    await db.commit()
    return True


async def find_contact_by_email(db: AsyncSession, user_id: int, email: str) -> MailContact | None:
    """Find a contact by email."""
    result = await db.execute(
        select(MailContact).where(
            MailContact.user_id == user_id,
            MailContact.email == _normalize_email(email),
        )
    )
    return result.scalar_one_or_none()


async def extract_contacts_from_message(db: AsyncSession, user_id: int, message: MailMessage) -> None:
    """Auto-extract contacts from a message's sender and recipients."""
    if message.sender_email:
        await create_contact(db, user_id, message.sender_email, message.sender_name)
    if message.recipient_emails:
        for raw in message.recipient_emails.split(","):
            raw = raw.strip()
            if not raw:
                continue
            _, email_addr, parsed = _parse_addresses(raw)
            if parsed:
                for name, addr in parsed:
                    await create_contact(db, user_id, addr, name)
            elif email_addr:
                await create_contact(db, user_id, email_addr)


# --- Attachment CRUD ---


async def list_message_attachments(db: AsyncSession, user_id: int, message_id: int) -> list[MailAttachment]:
    """List all attachments for a message."""
    result = await db.execute(
        select(MailAttachment)
        .where(
            MailAttachment.user_id == user_id,
            MailAttachment.message_id == message_id,
        )
        .order_by(MailAttachment.is_inline.asc(), MailAttachment.filename.asc())
    )
    return list(result.scalars().all())


async def get_attachment(db: AsyncSession, user_id: int, attachment_id: int) -> MailAttachment | None:
    """Get a single attachment by id."""
    result = await db.execute(
        select(MailAttachment).where(
            MailAttachment.id == attachment_id,
            MailAttachment.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def store_attachments(
    db: AsyncSession,
    user_id: int,
    message_id: int,
    items: list[dict],
    is_inline: bool = False,
) -> list[MailAttachment]:
    """Store attachment data and return persisted models."""
    stored: list[MailAttachment] = []
    for item in items:
        data = item.get("data")
        if data is None:
            continue
        attachment = MailAttachment(
            user_id=user_id,
            message_id=message_id,
            filename=item["filename"],
            content_type=item.get("content_type", "application/octet-stream"),
            size=len(data),
            is_inline=is_inline,
            cid=item.get("cid"),
            data=data,
        )
        db.add(attachment)
        stored.append(attachment)
    if stored:
        await db.commit()
        for a in stored:
            await db.refresh(a)
    return stored


def _replace_inline_cid(html: str | None, cid_map: dict[str, str]) -> str | None:
    """Replace cid:... references in HTML with data: URIs for stored images."""
    if not html or not cid_map:
        return html
    pattern = r"""cid:([^"'\s<>)]+)"""
    return re.sub(pattern, lambda m: cid_map.get(m.group(1), m.group(0)), html)


async def replace_inline_cid_in_message(
    db: AsyncSession, user_id: int, message_id: int
) -> MailMessage | None:
    """Replace cid references in body_html with data URIs based on stored inline images."""
    message = await get_message(db, user_id, message_id)
    if message is None or not message.body_html:
        return message

    result = await db.execute(
        select(MailAttachment).where(
            MailAttachment.user_id == user_id,
            MailAttachment.message_id == message_id,
            MailAttachment.is_inline.is_(True),
        )
    )
    inline_images = result.scalars().all()
    cid_map: dict[str, str] = {}
    for img in inline_images:
        if img.data and img.cid:
            b64 = base64.b64encode(img.data).decode("ascii")
            cid_map[img.cid] = f"data:{img.content_type};base64,{b64}"

    if cid_map:
        message.body_html = _replace_inline_cid(message.body_html, cid_map)
        message.updated_at = _utcnow()
        await db.commit()
        await db.refresh(message)
    return message


# --- Account CRUD ---


async def list_accounts(db: AsyncSession, user_id: int) -> list[MailAccount]:
    result = await db.execute(
        select(MailAccount)
        .where(MailAccount.user_id == user_id)
        .order_by(MailAccount.is_active.desc(), MailAccount.created_at.asc())
    )
    return list(result.scalars().all())


async def get_account(db: AsyncSession, user_id: int, account_id: int) -> MailAccount | None:
    result = await db.execute(
        select(MailAccount).where(MailAccount.id == account_id, MailAccount.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def create_account(db: AsyncSession, user_id: int, payload: MailAccountCreate) -> MailAccount:
    now = _utcnow()
    account = MailAccount(
        user_id=user_id,
        name=(payload.name or "").strip() or None,
        email_address=_normalize_email(payload.email_address),
        imap_host=payload.imap_host.strip(),
        imap_port=int(payload.imap_port),
        imap_username=payload.imap_username.strip(),
        imap_password=encrypt_secret(payload.imap_password),
        imap_use_ssl=bool(payload.imap_use_ssl),
        smtp_host=payload.smtp_host.strip(),
        smtp_port=int(payload.smtp_port),
        smtp_username=payload.smtp_username.strip(),
        smtp_password=encrypt_secret(payload.smtp_password),
        smtp_use_tls=bool(payload.smtp_use_tls),
        is_active=bool(payload.is_active),
        created_at=now,
        updated_at=now,
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)
    return account


async def update_account(db: AsyncSession, account: MailAccount, payload: MailAccountUpdate) -> MailAccount:
    data = payload.model_dump(exclude_unset=True)
    for field, value in data.items():
        if value is None:
            continue
        if isinstance(value, str):
            value = value.strip()
            if field == "email_address":
                value = _normalize_email(value)
            # Encrypt password fields before storing
            if field in ("imap_password", "smtp_password") and value:
                value = encrypt_secret(value)
        setattr(account, field, value)
    account.updated_at = _utcnow()
    await db.commit()
    await db.refresh(account)
    return account


async def delete_account(db: AsyncSession, account: MailAccount) -> None:
    """Disconnect a mailbox and drop the copies the server still has.

    Left behind they would be shown nowhere, yet count as already stored if the
    mailbox is connected again. Sent letters stay: they may exist only here.
    """
    sent = select(MailFolder.id).where(MailFolder.user_id == account.user_id, MailFolder.name == "sent")
    await db.execute(
        delete(MailMessage).where(
            MailMessage.user_id == account.user_id,
            MailMessage.account_id == account.id,
            or_(MailMessage.folder_id.is_(None), MailMessage.folder_id.not_in(sent)),
        )
    )
    await db.delete(account)
    await db.commit()


# --- SMTP sending ---


def _smtp_configured(settings) -> bool:
    return bool(getattr(settings, "MAIL_SMTP_HOST", "") and getattr(settings, "MAIL_SMTP_USERNAME", ""))


def _send_via_smtp(
    payload: MessageCreate,
    *,
    host: str,
    port: int,
    username: str,
    password: str,
    use_tls: bool,
    from_email: str | None = None,
    from_name: str | None = None,
    message_id: str | None = None,
) -> None:
    sender = from_email or username
    msg = MIMEMultipart("alternative")
    # formataddr encodes only the name; encoding the whole header hid the address.
    msg["From"] = formataddr((from_name, sender), charset="utf-8") if from_name else sender
    msg["To"] = ", ".join(formataddr(pair, charset="utf-8") for pair in getaddresses(payload.to))
    msg["Subject"] = payload.subject
    msg["Date"] = format_datetime(_utcnow())
    if message_id:
        msg["Message-ID"] = message_id
    if payload.in_reply_to:
        msg["In-Reply-To"] = payload.in_reply_to
        msg["References"] = payload.in_reply_to

    plain = payload.body_text or ""
    if payload.body_html:
        if plain:
            msg.attach(MIMEText(plain, "plain", "utf-8"))
        msg.attach(MIMEText(payload.body_html, "html", "utf-8"))
    else:
        msg.attach(MIMEText(plain, "plain", "utf-8"))

    if use_tls and int(port) == 465:
        server = smtplib.SMTP_SSL(host, int(port), timeout=30)
        try:
            server.ehlo()
            if username and password:
                server.login(username, password)
            server.send_message(msg)
        finally:
            server.quit()
        return

    server = smtplib.SMTP(host, int(port), timeout=30)
    try:
        server.ehlo()
        if use_tls:
            server.starttls()
            server.ehlo()
        if username and password:
            server.login(username, password)
        server.send_message(msg)
    finally:
        server.quit()


async def send_email(
    payload: MessageCreate,
    *,
    from_email: str | None = None,
    account: MailAccount | None = None,
) -> str:
    """Send through the account's SMTP or the global one; return the Message-ID."""
    if account is not None:
        _, password = _decrypt_account_passwords(account)
        server = {
            "host": account.smtp_host,
            "port": account.smtp_port,
            "username": account.smtp_username,
            "password": password,
            "use_tls": account.smtp_use_tls,
            "from_email": from_email or account.email_address,
            "from_name": account.name,
        }
    else:
        settings = get_settings()
        if not _smtp_configured(settings):
            raise RuntimeError("SMTP not configured. Set MAIL_SMTP_HOST and MAIL_SMTP_USERNAME.")
        server = {
            "host": settings.MAIL_SMTP_HOST,
            "port": int(settings.MAIL_SMTP_PORT),
            "username": settings.MAIL_SMTP_USERNAME,
            "password": settings.MAIL_SMTP_PASSWORD,
            "use_tls": bool(getattr(settings, "MAIL_SMTP_USE_TLS", True)),
            "from_email": from_email or settings.MAIL_SMTP_USERNAME,
            "from_name": getattr(settings, "MAIL_SENDER_NAME", "") or None,
        }

    domain = server["from_email"].rpartition("@")[2] or "netsanctum.local"
    message_id = make_msgid(domain=domain)
    await anyio.to_thread.run_sync(partial(_send_via_smtp, payload, message_id=message_id, **server))
    return message_id


# --- IMAP sync ---


def _decrypt_account_passwords(account: MailAccount) -> tuple[str, str]:
    """Return (imap_password, smtp_password) decrypted from the account."""
    try:
        imap_pw = decrypt_or_raise(account.imap_password, "imap_password")
    except ValueError:
        imap_pw = ""
    try:
        smtp_pw = decrypt_or_raise(account.smtp_password, "smtp_password")
    except ValueError:
        smtp_pw = ""
    return imap_pw, smtp_pw


async def _stored_keys(db: AsyncSession, user_id: int, account_id: int) -> tuple[set[str], set[str]]:
    """Message ids this mailbox already has, as (for INBOX, for other folders).

    Deleted ones count as present. Copies in the local "sent" folder do not
    count for INBOX: a letter to oneself still has to arrive.
    """
    stored = await db.execute(
        select(MailMessage.message_id, MailFolder.name)
        .outerjoin(MailFolder, MailMessage.folder_id == MailFolder.id)
        .where(
            MailMessage.user_id == user_id,
            MailMessage.message_id.is_not(None),
            or_(MailMessage.account_id == account_id, MailMessage.account_id.is_(None)),
        )
    )
    rows = stored.all()
    deleted = await db.execute(
        select(MailDeletedMessage.message_id).where(
            MailDeletedMessage.user_id == user_id,
            or_(MailDeletedMessage.account_id == account_id, MailDeletedMessage.account_id.is_(None)),
        )
    )
    gone = set(deleted.scalars().all())
    return {key for key, folder in rows if folder != "sent"} | gone, {key for key, _ in rows} | gone


def _column(value: str | None, size: int | None) -> str | None:
    """Fit a value into its column; one odd letter must not stop the sync."""
    return value.replace("\x00", "")[:size] if value else value


async def sync_account(
    db: AsyncSession,
    user_id: int,
    account: MailAccount,
    limit: int = 30,
    *,
    sync_mode: str = "recent",
) -> dict:
    """Bring new letters from INBOX, sent, spam, trash and archive.

    *sync_mode* controls which letters are considered:

    * ``"recent"`` (default) — unread ones in INBOX, and everything that arrived
      since the last sync, so a letter read on the phone first is not missed.
    * ``"all"`` — every letter.

    Either way at most *limit* letters that are not stored yet are downloaded
    per folder, newest first, so repeating the sync reaches further back.
    """
    await ensure_system_folders(db, user_id)
    for_inbox, for_others = await _stored_keys(db, user_id, account.id)
    window = None
    if account.last_synced_at:
        window = imap.since(account.last_synced_at - timedelta(days=1))

    def criteria(folder: str) -> str:
        if sync_mode == "all":
            return "ALL"
        if folder != "inbox":
            return window or "ALL"
        return f"OR UNSEEN {window}" if window else "UNSEEN"

    def is_known(folder: str, key: str) -> bool:
        return key in (for_inbox if folder == "inbox" else for_others)

    password, _ = _decrypt_account_passwords(account)
    connection = imap.Connection(
        host=account.imap_host,
        port=int(account.imap_port),
        username=account.imap_username,
        password=password,
        use_ssl=account.imap_use_ssl,
    )
    started = _utcnow()
    try:
        results = await anyio.to_thread.run_sync(
            partial(imap.fetch_mailbox, connection, criteria=criteria, limit=limit, is_known=is_known)
        )
    except Exception as exc:
        raise RuntimeError(f"IMAP sync failed: {exc}") from exc

    fetched = 0
    created = 0
    skipped = 0
    for result in results:
        folder = await get_or_create_folder(db, user_id, result.folder, is_system=True)
        await _mark_read_elsewhere(db, user_id, account.id, folder.id, result.seen)
        for item in result.letters:
            fetched += 1
            if is_known(result.folder, item.key):
                skipped += 1
                continue
            await _store_fetched(db, user_id, account.id, folder, item)
            for_others.add(item.key)
            if result.folder != "sent":
                for_inbox.add(item.key)
            created += 1

    # The time the server was asked, not the time storing finished.
    account.last_synced_at = started
    account.updated_at = _utcnow()
    await db.commit()
    return {"fetched": fetched, "created": created, "skipped": skipped}


async def _mark_read_elsewhere(
    db: AsyncSession, user_id: int, account_id: int, folder_id: int, keys: set[str]
) -> None:
    """A letter read in another client is read here too. Never the other way."""
    if not keys:
        return
    await db.execute(
        update(MailMessage)
        .where(
            MailMessage.user_id == user_id,
            MailMessage.account_id == account_id,
            MailMessage.folder_id == folder_id,
            MailMessage.is_read.is_(False),
            MailMessage.message_id.in_(keys),
        )
        .values(is_read=True, updated_at=_utcnow())
    )
    await db.commit()


async def _store_fetched(
    db: AsyncSession, user_id: int, account_id: int, folder: MailFolder, item: imap.Fetched
) -> None:
    msg = item.message
    subject = _decode_mime_header(msg.get("Subject")) or "(no subject)"
    sender_name, sender_email, _ = _parse_addresses(_decode_mime_header(msg.get("From")))
    _, _, to_parsed = _parse_addresses(_decode_mime_header(msg.get("To")))
    recipient_emails = ", ".join(addr for _, addr in to_parsed) if to_parsed else None
    recipient_names = ", ".join(name for name, _ in to_parsed if name) if to_parsed else None
    extracted = _extract_body(msg)
    references = _references(msg.get("References"), msg.get("In-Reply-To"))
    replied_to = _references(msg.get("In-Reply-To"))

    stored = MailMessage(
        user_id=user_id,
        folder_id=folder.id,
        account_id=account_id,
        thread_id=await find_thread_id(db, user_id, item.key, references),
        message_id=item.key,
        in_reply_to=replied_to[0] if replied_to else None,
        subject=_column(subject, 512),
        sender_name=_column(sender_name, 256),
        sender_email=_column(sender_email, 256),
        recipient_names=_column(recipient_names, 1024),
        recipient_emails=_column(recipient_emails, 2048),
        body_html=_column(sanitize_html(extracted.body_html), None),
        body_text=_column(extracted.body_text, None),
        has_attachments=len(extracted.attachments) > 0,
        is_read=item.seen or folder.name == "sent",
        sent_at=_parse_date(msg.get("Date")),
        received_at=_utcnow(),
        created_at=_utcnow(),
        updated_at=_utcnow(),
    )
    db.add(stored)
    await db.flush()

    # Store inline images and attachments
    for attachment in (*extracted.inline_images, *extracted.attachments):
        attachment["filename"] = _column(attachment["filename"], 512)
    if extracted.inline_images:
        await store_attachments(db, user_id, stored.id, extracted.inline_images, is_inline=True)
    if extracted.attachments:
        await store_attachments(db, user_id, stored.id, extracted.attachments, is_inline=False)

    await extract_contacts_from_message(db, user_id, stored)
    await db.commit()


# --- Statistics ---


async def get_folder_counts(db: AsyncSession, user_id: int) -> list[dict]:
    """Get folder list with unread counts."""
    folders = await list_folders(db, user_id)
    counts_result = await db.execute(
        select(
            MailMessage.folder_id,
            func.count(MailMessage.id).label("total"),
            func.coalesce(
                func.sum(case((MailMessage.is_read.is_(False), 1), else_=0)),
                0,
            ).label("unread"),
        )
        .where(MailMessage.user_id == user_id)
        .group_by(MailMessage.folder_id)
    )

    counts: dict[int | None, dict[str, int]] = {}
    for folder_id, total, unread in counts_result.all():
        counts[folder_id] = {"total": int(total or 0), "unread": int(unread or 0)}

    return [
        {
            "id": f.id,
            "name": f.name,
            "is_system": f.is_system,
            "total": counts.get(f.id, {}).get("total", 0),
            "unread": counts.get(f.id, {}).get("unread", 0),
        }
        for f in folders
    ]
