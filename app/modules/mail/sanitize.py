"""Turn the HTML of a letter into HTML that is safe to put on our own page.

A letter is written by a stranger and shown inside the owner's session, so
nothing of the original markup is passed through. It is parsed, and a new
document is written out of the parts that are allowed: whatever the parser did
not understand ends up as escaped text, never as markup.
"""

import re
from html import escape
from html.parser import HTMLParser

_ALLOWED_TAGS = frozenset(
    "a b blockquote br code div em h1 h2 h3 h4 hr i img li ol p pre span strong sub sup "
    "table tbody td tfoot th thead tr u ul".split()
)
_VOID_TAGS = frozenset("area base br col embed hr img input link meta source track wbr".split())
# Their content is not prose, so it goes with them.
_DROPPED_WITH_CONTENT = frozenset("script style iframe object noscript template title svg math".split())
_BLOCK_TAGS = frozenset("blockquote br div h1 h2 h3 h4 hr li p pre table tr".split())

_LINK = re.compile(r"^(?:https?://|mailto:)", re.IGNORECASE)
# Only pictures that travel with the letter. A remote one would tell the sender
# when, and from where, it was opened.
_IMAGE = re.compile(r"^(?:cid:|data:image/(?:png|jpe?g|gif|webp);base64,)", re.IGNORECASE)


def _attributes(tag: str, attrs: list[tuple[str, str | None]]) -> str:
    kept: dict[str, str] = {}
    for name, value in attrs:
        value = (value or "").strip()
        if tag == "a" and name == "href" and _LINK.match(value):
            kept["href"] = value
        elif tag == "a" and name == "title":
            kept["title"] = value
        elif tag == "img" and name == "src" and _IMAGE.match(value):
            kept["src"] = value
        elif tag == "img" and name == "alt":
            kept["alt"] = value
        elif tag == "img" and name in ("width", "height") and value.isdigit():
            kept[name] = value
    if "href" in kept:
        kept["target"] = "_blank"
        kept["rel"] = "noopener noreferrer nofollow"
    return "".join(f' {name}="{escape(value)}"' for name, value in kept.items())


class _Rewriter(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.markup: list[str] = []
        self.text: list[str] = []
        self._open: list[str] = []
        self._dropping: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in _DROPPED_WITH_CONTENT:
            self._dropping.append(tag)
        if self._dropping:
            return
        if tag in _BLOCK_TAGS:
            self.text.append("\n")
        if tag not in _ALLOWED_TAGS:
            return
        self.markup.append(f"<{tag}{_attributes(tag, attrs)}>")
        if tag not in _VOID_TAGS:
            self._open.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag in _DROPPED_WITH_CONTENT:
            return
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self._dropping:
            if tag == self._dropping[-1]:
                self._dropping.pop()
            return
        # Only what was opened here is closed: a stray `</div>` would otherwise
        # close the page around the letter.
        if tag not in self._open:
            return
        while self._open:
            current = self._open.pop()
            self.markup.append(f"</{current}>")
            if current == tag:
                break

    def handle_data(self, data):
        if self._dropping:
            return
        self.markup.append(escape(data, quote=False))
        self.text.append(data)

    def finish(self) -> None:
        self.close()
        while self._open:
            self.markup.append(f"</{self._open.pop()}>")


def _rewrite(source: str) -> _Rewriter:
    rewriter = _Rewriter()
    rewriter.feed(source)
    rewriter.finish()
    return rewriter


def sanitize_html(source: str | None) -> str | None:
    if not source:
        return source
    return "".join(_rewrite(source).markup)


def html_to_text(source: str) -> str:
    lines = (" ".join(line.split()) for line in "".join(_rewrite(source).text).splitlines())
    return "\n".join(line for line in lines if line)
