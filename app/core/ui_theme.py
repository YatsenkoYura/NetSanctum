"""The interface theme: which one exists, and which one the owner chose.

A theme is a block of `--ns-*` CSS variables under `[data-theme="<id>"]` in
`static/themes/<id>.css`, compiled into the one stylesheet. Choosing one only
changes the `data-theme` attribute every page renders on `<html>`.

The choice is the owner's and is global, not per browser: shared pages are
rendered for guests who have no cookie of their own, and they should see the
page as the owner styled it. It is kept in a small JSON file beside
`enabled-modules.json` rather than in the settings table, because it is read on
every render, including from synchronous template code, and a file costs one
`stat` there while the database costs a round trip.
"""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import get_settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Theme:
    id: str
    title_en: str
    title_ru: str


THEMES: tuple[Theme, ...] = (
    Theme("brutal", "Brutal", "Брутальная"),
    Theme("calm", "Calm", "Спокойная"),
    Theme("nord", "Nord", "Nord"),
)
DEFAULT_THEME = "brutal"
THEME_IDS = frozenset(theme.id for theme in THEMES)

# (path, mtime_ns) -> theme id. One entry: the path only changes in tests.
_cache: tuple[tuple[str, int], str] | None = None


def _path() -> Path:
    return Path(get_settings().UI_THEME_FILE)


def current_theme() -> str:
    """The chosen theme id, or the default when none was chosen or it is unreadable.

    Never raises: a template render is the wrong place to fail over a cosmetic
    preference, so a damaged file logs and falls back to the default.
    """
    global _cache
    path = _path()
    try:
        mtime = path.stat().st_mtime_ns
    except FileNotFoundError:
        return DEFAULT_THEME
    except OSError:
        logger.warning("Cannot stat the theme file %s", path, exc_info=True)
        return DEFAULT_THEME

    key = (str(path), mtime)
    if _cache is not None and _cache[0] == key:
        return _cache[1]
    try:
        theme = json.loads(path.read_text()).get("theme")
    except (OSError, ValueError, AttributeError):
        logger.warning("Ignoring an unreadable theme file %s", path, exc_info=True)
        theme = None
    if theme not in THEME_IDS:
        theme = DEFAULT_THEME
    _cache = (key, theme)
    return theme


def save_theme(theme_id: str) -> None:
    """Persist the owner's choice. Raises ValueError for a theme that does not exist."""
    if theme_id not in THEME_IDS:
        raise ValueError(f"Unknown theme: {theme_id}")
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"theme": theme_id, "updated_at": datetime.now(UTC).isoformat()}, indent=2) + "\n"
    )
    temporary.replace(path)


def theme_context(_request) -> dict:
    """Template context processor: what every page needs to render the theme."""
    return {"ui_theme": current_theme(), "ui_themes": THEMES}
