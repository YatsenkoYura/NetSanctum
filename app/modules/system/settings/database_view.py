"""
Read-only view of the node's own database, for the owner.

Nothing here takes SQL from the request. A table is named by the request only
to be looked up among the tables the database itself reports; every query is
built by SQLAlchemy from that reflected name, and on PostgreSQL it runs inside
a `READ ONLY` transaction with a statement timeout, so even a bug here cannot
write or hold the database for long.

Columns that carry key material, password hashes or tokens are masked rather
than shown: the page is for looking at structure and data, and a screenshot of
it must not be a credential leak.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import re
import uuid
from dataclasses import dataclass, field

from sqlalchemy import Boolean, column, func, inspect, select, table, text
from sqlalchemy.engine import Connection

PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_CELL_CHARS = 300
MAX_TITLE_CHARS = 2000
STATEMENT_TIMEOUT_MS = 5000
MASK = "••••••"

# Key material, password hashes, tokens. Boolean flags such as `is_secret`
# match the name but are never masked: they reveal nothing.
SECRET_COLUMN = re.compile(
    r"password|passwd|secret|token|salt|nonce|private_key|credential|api_key|wrap|sealed_payload|ciphertext",
    re.IGNORECASE,
)


class UnknownTableError(LookupError):
    """The requested name is not a table this database has."""


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str
    nullable: bool
    primary_key: bool
    masked: bool


@dataclass(frozen=True)
class TableSummary:
    name: str
    columns: int
    rows: int | None  # an estimate on PostgreSQL; None when unknown


@dataclass(frozen=True)
class Cell:
    text: str
    kind: str  # null | bool | number | text | json | bytes | time | masked
    title: str = ""


@dataclass
class TablePage:
    name: str
    columns: list[ColumnInfo]
    rows: list[list[Cell]]
    total: int
    page: int
    page_size: int
    descending: bool
    order_by: list[str] = field(default_factory=list)

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.page_size))

    @property
    def first_row(self) -> int:
        return 0 if self.total == 0 else (self.page - 1) * self.page_size + 1

    @property
    def last_row(self) -> int:
        return min(self.total, self.page * self.page_size)


def prepare_read_only(connection: Connection) -> None:
    """Make the connection's transaction unable to write (PostgreSQL)."""
    if connection.dialect.name == "postgresql":
        connection.execute(text("SET TRANSACTION READ ONLY"))
        connection.execute(text(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}"))


def _is_masked(name: str, column_type) -> bool:
    return bool(SECRET_COLUMN.search(name)) and not isinstance(column_type, Boolean)


def list_tables(connection: Connection) -> list[TableSummary]:
    inspector = inspect(connection)
    estimates: dict[str, int] = {}
    if connection.dialect.name == "postgresql":
        result = connection.execute(
            text("SELECT relname, n_live_tup FROM pg_stat_user_tables WHERE schemaname = current_schema()")
        )
        estimates = {name: int(count) for name, count in result}
    summaries = []
    for name in sorted(inspector.get_table_names()):
        summaries.append(
            TableSummary(
                name=name,
                columns=len(inspector.get_columns(name)),
                rows=estimates.get(name),
            )
        )
    return summaries


def read_table(
    connection: Connection,
    name: str,
    page: int = 1,
    page_size: int = PAGE_SIZE,
    descending: bool = True,
) -> TablePage:
    inspector = inspect(connection)
    # The name only selects among reflected tables; it never reaches SQL as text.
    if name not in set(inspector.get_table_names()):
        raise UnknownTableError(name)

    reflected = inspector.get_columns(name)
    primary_key = inspector.get_pk_constraint(name).get("constrained_columns") or []
    columns = [
        ColumnInfo(
            name=col["name"],
            type=str(col["type"]),
            nullable=bool(col.get("nullable", True)),
            primary_key=col["name"] in primary_key,
            masked=_is_masked(col["name"], col["type"]),
        )
        for col in reflected
    ]
    target = table(name, *(column(col.name) for col in columns))

    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    total = int(connection.execute(select(func.count()).select_from(target)).scalar_one())
    pages = max(1, -(-total // page_size))
    page = max(1, min(int(page), pages))

    query = select(target).limit(page_size).offset((page - 1) * page_size)
    if primary_key:
        order = [target.c[key] for key in primary_key]
        query = query.order_by(*(key.desc() if descending else key.asc() for key in order))

    secret_flag = next((col.name for col in columns if col.name == "is_secret"), None)
    rows = []
    for record in connection.execute(query).mappings():
        # A row that declares itself secret (settings) hides its value too.
        hide_value = bool(secret_flag and record[secret_flag])
        rows.append(
            [
                Cell(MASK, "masked")
                if col.masked or (hide_value and col.name == "value")
                else render_value(record[col.name])
                for col in columns
            ]
        )

    return TablePage(
        name=name,
        columns=columns,
        rows=rows,
        total=total,
        page=page,
        page_size=page_size,
        descending=descending,
        order_by=list(primary_key),
    )


def _clip(value: str) -> Cell:
    if len(value) <= MAX_CELL_CHARS:
        return Cell(value, "text")
    return Cell(value[:MAX_CELL_CHARS] + "…", "text", value[:MAX_TITLE_CHARS])


def render_value(value) -> Cell:
    """What a cell shows. Text is escaped by the template, never here."""
    if value is None:
        return Cell("NULL", "null")
    if isinstance(value, bool):
        return Cell("true" if value else "false", "bool")
    if isinstance(value, (int, float, decimal.Decimal)):
        return Cell(str(value), "number")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return Cell(f"<{len(bytes(value))} bytes>", "bytes")
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return Cell(value.isoformat(sep=" ") if isinstance(value, dt.datetime) else value.isoformat(), "time")
    if isinstance(value, uuid.UUID):
        return Cell(str(value), "text")
    if isinstance(value, (dict, list)):
        try:
            encoded = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            encoded = str(value)
        cell = _clip(encoded)
        return Cell(cell.text, "json", cell.title)
    return _clip(str(value))
