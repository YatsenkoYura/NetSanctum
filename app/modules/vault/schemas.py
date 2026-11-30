import datetime
import json
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator

from app.modules.vault.node_types import capture_kind

# Shared ceiling for an embedded picture. It lives here because the capture
# schema needs it to bound a request body, and services imports this module.
MAX_IMAGE_BYTES = 10 * 1024 * 1024

# Advisory sizes for the fields that went in unbounded on the item write paths.
# None of these is a security boundary — the renderer escapes all of it — and
# they are no longer limits either: the write paths keep whatever the capture
# carried, and a value past its advisory size is reported back as a warning on
# the capture response instead of truncating or refusing the card. They sit
# where a person would have to be doing something unusual to reach them: URLs
# from sites that stuff a session and a signature into the query, titles from
# feeds that emit a paragraph.
MAX_CONTENT_CHARS = 1024 * 1024
MAX_URL_CHARS = 8000
MAX_OG_TITLE_CHARS = 4000
MAX_OG_DESCRIPTION_CHARS = 8000
# `og_image` is not a URL on the write path: the dashboard puts an inline
# `data:image/...;base64,` picture straight into it, so it gets the encoded
# image ceiling the capture schema already uses for its own picture field.
MAX_OG_IMAGE_CHARS = (MAX_IMAGE_BYTES * 4 // 3) + 64
MAX_TAGS = 200
MAX_TAG_CHARS = 200
MAX_CANVAS_BYTES = 8 * 1024 * 1024
# What a capture rule may read off a page: an id, a title, an author, some tags.
# Kept small on purpose. It is not the page — a page snapshot is megabytes of
# somebody's tracking scripts and the owner's own session state — and the whole
# point of matching a site is to keep the few fields that make the picture worth
# having. These three numbers are the only bound there is: they cap it at about
# 80KB by construction, so there is deliberately no separate bulk ceiling that
# could never fire and would only look like one.
MAX_SITE_FIELDS = 40
MAX_SITE_FIELD_CHARS = 2000
MAX_SITE_KEY_CHARS = 80
# Long enough for a type or a site an owner names themselves, short enough that a
# value from a page cannot smuggle a sentence into a column.
MAX_NAME_CHARS = 80


def _bounded_tags(tags: list[str]) -> list[str]:
    """Trim, cut and count tags.

    A tag is a label, not a document. Cutting rather than rejecting keeps a
    paste from one platform — a comma-separated paragraph of them, or a stray
    essay — from failing the whole write.
    """
    out: list[str] = []
    for tag in tags[:MAX_TAGS]:
        trimmed = " ".join(str(tag).split())[:MAX_TAG_CHARS].strip()
        if trimmed:
            out.append(trimmed)
    return out


def _bounded_canvas(canvas: dict[str, Any]) -> dict[str, Any]:
    """Refuse a canvas blob too large to keep.

    A whiteboard drawing is an inline image, so the honest ceiling is megabytes
    rather than characters; this is a weight limit, not a format check.
    """
    if len(json.dumps(canvas, default=str).encode("utf-8")) > MAX_CANVAS_BYTES:
        raise ValueError(f"canvas_data is over the {MAX_CANVAS_BYTES} byte ceiling")
    return canvas


def _bounded_site_meta(meta: dict[str, Any]) -> dict[str, Any]:
    """Trim, cut and count what a capture rule read off the page.

    Cut rather than refuse, like tags: a rule that matched one site too eagerly
    should cost the owner that site's extra fields, not the capture itself. The
    per-value and per-count caps are the whole bound — see `MAX_SITE_FIELDS` —
    and every value here is sealed, so they also bound what a blind write from
    the extension carries, which the extension cannot encrypt itself.
    """
    out: dict[str, Any] = {}
    for key, value in list(meta.items())[:MAX_SITE_FIELDS]:
        name = " ".join(str(key).split())[:MAX_SITE_KEY_CHARS].strip()
        if not name:
            continue
        if isinstance(value, (list, tuple)):
            items = [
                " ".join(str(item).split())[:MAX_SITE_FIELD_CHARS].strip()
                for item in list(value)[:MAX_SITE_FIELDS]
            ]
            out[name] = [item for item in items if item]
        elif isinstance(value, bool) or isinstance(value, (int, float)) or value is None:
            out[name] = value
        else:
            trimmed = " ".join(str(value).split())[:MAX_SITE_FIELD_CHARS].strip()
            if trimmed:
                out[name] = trimmed
    return out


def _bounded_capture_type(node_type: str | None) -> str | None:
    """The card type a capture rule asked for, or None for the kind's own.

    A rule may not name its own source here. `node_type` is a structural column:
    the grid reads it while the vault is locked, so a value like `pixiv` in it
    publishes the owner's browsing to anyone holding the database, sealed vault or
    not. That is the same rule `capture_rules.validate_rule` applies on the way
    out, repeated on the way in — a rule is data the extension hands over, and
    data from a browser is not trusted twice.

    An unknown type is kept, not refused: pointing a site's captures at a card
    type the owner declared in their own local directory is the point of the
    feature, and refusing it would make a local type unreachable.
    """
    if node_type is None:
        return None
    from app.modules.vault.node_types import looks_like_provenance

    trimmed = " ".join(str(node_type).split())[:MAX_NAME_CHARS].strip()
    if not trimmed or looks_like_provenance(trimmed):
        return None
    return trimmed


def _bounded_site(site: str | None) -> str | None:
    """A site is a label for a rule match, kept short and free of punctuation
    that only invites somebody to try to turn it into a host or a path."""
    if site is None:
        return None
    trimmed = " ".join(str(site).split())[:MAX_SITE_KEY_CHARS].strip()
    return trimmed or None


class VaultCaptureCreate(BaseModel):
    """A capture pushed by the browser extension.

    `image` is a `data:image/...;base64,` URL, the same shape the dashboard
    stores for a pasted screenshot, so a capture lands in Vault exactly like a
    manually pasted picture. `source_url` keeps the media or page address the
    capture came from so the entry stays navigable.

    `kind="video"` is different in kind, not in shape: the video file itself is
    archived by the module that owns it, and Vault keeps the record plus an
    optional still. That keeps large blobs out of Vault, which matters for the
    per-collection encryption planned for it.
    """

    kind: str
    # Every text field arrives unbounded: a capture is the owner's own record,
    # and cutting an alt text or a title to fit a number loses the very words
    # the capture was for. Oversized values are reported as warnings on the
    # response — see `capture_warnings` — rather than truncated or refused.
    title: str = Field(..., min_length=1)
    # The alias shown while a sealed Vault is locked. The extension cannot be given
    # a passphrase, so this is the only handle the owner has on a blind write.
    public_title: str | None = None
    page_url: str | None = None
    # Free-form provenance, shown as text and never dereferenced, so a `blob:`
    # or `data:` value is kept rather than refused.
    source_url: str | None = None
    alt_text: str | None = None
    image: str | None = Field(
        default=None,
        description="data:image/...;base64 payload; required unless kind is video",
        # The encoded ceiling of `MAX_IMAGE_BYTES`; the service still decodes and
        # checks the bytes, this only keeps an oversized body out of the router.
        max_length=(MAX_IMAGE_BYTES * 4 // 3) + 64,
    )
    video_url: str | None = None
    # Which capture rule matched, and what it read off the page. The rule name is
    # a label for the owner's own rules — it never reaches `node_type`, because
    # that column is readable while the vault is locked and a site named there
    # would publish the browsing it is meant to describe.
    site: str | None = Field(default=None, max_length=MAX_SITE_KEY_CHARS)
    site_meta: dict[str, Any] = Field(default_factory=dict)
    # The card type a capture rule asked for, when it asked for one. Refused if it
    # names its own source: this column is structural and readable while the vault
    # is locked, so a site named here would publish the browsing the `site` field
    # exists to keep private. A type no build knows is allowed — that is how a
    # rule reaches a card type the owner declared in their own local directory.
    node_type: str | None = Field(default=None, max_length=MAX_NAME_CHARS)
    quality: Literal["best", "1080", "720", "480", "360"] = "720"
    tags: list[str] = Field(default_factory=list)
    collection_id: int | None = None
    parent_id: int | None = None
    auto_fetch_og: bool = True

    @model_validator(mode="after")
    def validate_shape(self):
        # The accepted vocabulary lives in `node_types.CAPTURE_KINDS`, beside the
        # card types each kind produces, rather than spelled as a `Literal` here
        # where it is invisible until somebody edits this file. An unknown kind is
        # a bad request; it must not reach the service and come back as a 500.
        kind_spec = capture_kind(self.kind)
        if kind_spec.archived:
            if not self.video_url:
                raise ValueError("A video capture requires video_url")
        elif kind_spec.requires_image and not self.image:
            raise ValueError("A screenshot or media capture requires an image")
        # `page_url` becomes the item's clickable link and `video_url` is handed
        # to a downloader that will fetch it, so both must be real addresses.
        # `source_url` is neither: it is only ever shown as text, so an
        # unrecognised scheme there must not fail a capture the user chose.
        for value in (self.page_url, self.video_url):
            if value is None:
                continue
            parsed = urlparse(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("Capture URLs must be public HTTP URLs")
            if parsed.username or parsed.password:
                raise ValueError("Capture URLs must not contain credentials")
        self.tags = _bounded_tags(self.tags)
        self.site = _bounded_site(self.site)
        self.site_meta = _bounded_site_meta(self.site_meta)
        self.node_type = _bounded_capture_type(self.node_type)
        return self


def capture_warnings(capture: "VaultCaptureCreate") -> list[str]:
    """Name every capture text field past its advisory size.

    Nothing is cut and nothing is refused — the card stores exactly what the
    extension sent — but a field that towers over everything a real page
    produces is worth telling the owner about, on the response the extension
    already turns into a notification.
    """
    limits = {
        "title": MAX_OG_TITLE_CHARS,
        "public_title": MAX_OG_TITLE_CHARS,
        "alt_text": MAX_OG_TITLE_CHARS,
        "page_url": MAX_URL_CHARS,
        "source_url": MAX_URL_CHARS,
        "video_url": MAX_URL_CHARS,
    }
    out: list[str] = []
    for name, limit in limits.items():
        value = getattr(capture, name, None)
        if value and len(value) > limit:
            out.append(f"{name} is unusually long ({len(value)} characters; advisory size {limit})")
    return out


class VaultCaptureResponse(BaseModel):
    status: Literal["completed"] = "completed"
    item_id: int
    # Echoes the request's kind, so it cannot be a narrower vocabulary than the
    # one `CAPTURE_KINDS` accepts — a response model that refuses to name the
    # kind it just stored would answer a good capture with a 500.
    kind: str
    title: str
    image_url: str | None = None
    task_id: str | None = Field(default=None, description="Archive job, for a video capture")
    message: str
    # Advisory notices about oversized text fields, empty for an ordinary
    # capture. The card is stored whole regardless.
    warnings: list[str] = Field(default_factory=list)


class VaultCollectionCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = None
    color: str = "teal"
    icon: str | None = None

    # A sealed collection needs a passphrase, and a public alias: while the
    # collection is locked the sidebar must show something, and it must not be the
    # real name.
    passphrase: str | None = Field(default=None, max_length=512)
    public_name: str | None = Field(default=None, max_length=100)
    # Create the space inside another one. Nesting a sealed space is allowed;
    # the sidebar keeps a locked sealed branch folded so its children stay hidden.
    parent_id: int | None = Field(default=None, ge=1)


class VaultCollectionMove(BaseModel):
    """Nest a space under another one, or move it among its siblings."""

    collection_id: int = Field(..., ge=1)
    parent_id: int | None = Field(default=None, ge=1)
    # Neighbours by id, the same way a card drop names them: the server works out
    # the position, so two tabs disagreeing about the order cannot corrupt it.
    before_id: int | None = Field(default=None, ge=1)
    after_id: int | None = Field(default=None, ge=1)


class VaultItemMove(BaseModel):
    """Put a card where it was dropped, between two of its neighbours."""

    item_id: int = Field(..., ge=1)
    before_id: int | None = Field(default=None, ge=1)
    after_id: int | None = Field(default=None, ge=1)


class VaultCollectionResponse(BaseModel):
    id: int
    name: str
    description: str | None = None
    color: str
    icon: str | None = None
    created_at: datetime.datetime
    items_count: int | None = 0
    # Where the space sits in the tree. `parent_id` is null for a root space;
    # `position` orders siblings and is what the sidebar renders.
    parent_id: int | None = None
    position: float | None = None
    # A sealed collection has two names as well: the alias shown while it is
    # locked, and the real one once the passphrase has been supplied.
    is_encrypted: bool = False
    public_name: str | None = None
    is_locked: bool = False
    # First 16 hex of SHA-256 over the inbox public key. Public by design — the key
    # itself is public — so the owner can compare it against the extension's copy
    # before typing the passphrase into a page that might show a swapped key.
    key_fingerprint: str | None = None

    class Config:
        from_attributes = True


class VaultCollectionMerge(BaseModel):
    """Move every card from one workspace into another, deleting the emptied one."""

    from_id: int = Field(..., ge=1)
    into_id: int | None = Field(default=None, ge=1)


class VaultItemCreate(BaseModel):
    entry_type: str = Field("bookmark", description="bookmark, rating, or thought")
    title: str | None = Field(default="")
    content: str | None = None
    url: str | None = None

    og_title: str | None = None
    og_description: str | None = None
    og_image: str | None = Field(default=None, max_length=MAX_OG_IMAGE_CHARS)

    # Required for a sealed item: the alias shown while its Vault is locked. It is
    # stored in the clear on purpose and is never the real title.
    public_title: str | None = None

    score: float | None = Field(None, ge=1.0, le=10.0)
    status: str | None = Field(None, description="watching, completed, dropped, planned, on_hold")
    progress_current: int = 0
    progress_total: int | None = None
    rewatch_count: int = 0
    category: str | None = Field(None, description="anime, series, movie, game, manga, book, article, other")

    tags: list[str] = Field(default_factory=list)
    is_pinned: bool = False
    is_archived: bool = False
    collection_id: int | None = None

    related_entity_type: str | None = None
    related_entity_id: str | None = None

    parent_id: int | None = None
    is_folder: bool = False
    # The vocabulary lives in `node_types.NodeType`, not in a comment: a comment
    # is how `rating` survived here for years with nothing behind it.
    node_type: str = "note"
    canvas_data: dict[str, Any] = Field(default_factory=dict)
    # Written by a capture, not by a person: the rule that matched the page and
    # what it read off it. On `VaultItemCreate` because that is the capture
    # intake; deliberately absent from `VaultItemUpdate`, where an edit should
    # not be able to rewrite what the page actually said.
    site: str | None = Field(default=None, max_length=MAX_SITE_KEY_CHARS)
    site_meta: dict[str, Any] = Field(default_factory=dict)

    auto_fetch_og: bool = True  # If true and url provided, fetch OG metadata

    @model_validator(mode="after")
    def _fit_the_payload(self) -> "VaultItemCreate":
        self.tags = _bounded_tags(self.tags)
        self.site = _bounded_site(self.site)
        self.site_meta = _bounded_site_meta(self.site_meta)
        _bounded_canvas(self.canvas_data)
        return self


class VaultItemUpdate(BaseModel):
    # Editable while the Vault is locked: the alias is public by design.
    public_title: str | None = None

    title: str | None = None
    content: str | None = None
    url: str | None = None
    score: float | None = None
    status: str | None = None
    progress_current: int | None = None
    progress_total: int | None = None
    rewatch_count: int | None = None
    category: str | None = None
    tags: list[str] | None = None
    is_pinned: bool | None = None
    is_archived: bool | None = None
    collection_id: int | None = None
    related_entity_type: str | None = None
    related_entity_id: str | None = None
    parent_id: int | None = None
    is_folder: bool | None = None
    node_type: str | None = None
    canvas_data: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _fit_the_payload(self) -> "VaultItemUpdate":
        if self.tags is not None:
            self.tags = _bounded_tags(self.tags)
        if self.canvas_data is not None:
            _bounded_canvas(self.canvas_data)
        return self


class VaultItemResponse(BaseModel):
    id: int
    entry_type: str
    # While a sealed item is locked this holds its alias, never the real title.
    title: str
    content: str | None = None
    url: str | None = None
    og_title: str | None = None
    og_description: str | None = None
    og_image: str | None = None
    # True when the item stores an embedded image that the list endpoint
    # omits for weight; the bytes are served via /api/vault/items/{id}/image.
    has_image: bool = False
    # A media card owns a file in Vault storage. The path itself is never sent
    # to a client; only whether the bytes are there and what the download is doing.
    has_media: bool = False
    media_status: str | None = None
    media_duration: int | None = None
    # A short-lived signed video URL, present only for an unlocked sealed card.
    # `<video>` cannot send the unlock header, so the player gets a URL that
    # carries its own authorization instead. Locked cards never have one.
    media_url: str | None = None
    score: float | None = None
    status: str | None = None
    progress_current: int
    progress_total: int | None = None
    rewatch_count: int
    category: str | None = None
    tags: list[str]
    is_pinned: bool
    is_archived: bool
    collection_id: int | None = None
    collection_name: str | None = None
    related_entity_type: str | None = None
    related_entity_id: str | None = None
    parent_id: int | None = None
    is_folder: bool = False
    node_type: str = "note"
    canvas_data: dict[str, Any] = Field(default_factory=dict)
    # Which capture rule matched and what it read. Blanked while the card is
    # locked — driven off SEALED_FIELDS on the read path, like every other field
    # the owner wrote.
    site: str | None = None
    site_meta: dict[str, Any] = Field(default_factory=dict)
    # Where the card sits among its neighbours, set by a drag. Structural rather
    # than sealed, so a locked space still lays its grid out the same way.
    position: float | None = None
    # Lock-state flags. `is_sealed` never changes; `is_locked` is true only while
    # the collection's key is out of reach, and it is what the grid paints red.
    is_sealed: bool = False
    is_locked: bool = False
    public_title: str | None = None
    # How many pictures, videos and voice notes hang under this note.
    attachments_count: int = 0
    created_at: datetime.datetime
    updated_at: datetime.datetime

    @field_validator("site_meta", mode="before")
    @classmethod
    def _a_null_blob_is_no_blob(cls, value: Any) -> Any:
        """A card that never matched a rule stores NULL, not `{}`.

        The column is nullable and every row that existed before the migration
        has NULL in it, so this is the shape most reads arrive in. Declaring the
        field as a dict and letting that through turns one migration into a 500
        on every card in the vault — which is what happened to the two integer
        counters `SEALED_ZEROED_FIELDS` exists for.
        """
        return {} if value is None else value

    class Config:
        from_attributes = True


class VaultCaptureRulesResponse(BaseModel):
    """The site rules the extension applies, as plain selectors.

    No compiled patterns and no functions reach here: the extension matches the
    URL itself and runs the selectors in the page, so a rule that could carry
    code would be a way to execute code in the owner's browser on every site.
    """

    rules: list[dict[str, Any]] = Field(default_factory=list)


class VaultSpaceDeleteRequest(BaseModel):
    """The passphrase that opens a space, when the owner is destroying one.

    Only sent for a sealed space. A plain one needs nothing, and asking for a
    passphrase there would be a prompt nobody could satisfy by looking at it.
    """

    passphrase: str | None = Field(default=None, max_length=512)


class VaultUnlockRequest(BaseModel):
    passphrase: str = Field(..., min_length=1, max_length=512)


class VaultUnlockResponse(BaseModel):
    status: Literal["unlocked"] = "unlocked"
    collection_id: int
    name: str
    # Lives only in the page's memory. It is not a cookie, it is not stored server
    # side, and it is required again after a reload — that is what makes an unlock
    # per tab rather than per instance.
    unlock_token: str
    unlocked_collections: list[int] = Field(default_factory=list)


class VaultLockResponse(BaseModel):
    status: Literal["locked"] = "locked"
    collection_id: int


class VaultStatsResponse(BaseModel):
    total_items: int
    bookmarks_count: int
    ratings_count: int
    thoughts_count: int
    completed_count: int
    watching_count: int
    pinned_count: int
    archived_count: int
    avg_score: float | None = 0.0
    categories_breakdown: dict[str, int]
    top_tags: list[dict[str, Any]]
