"""HTML-to-text for JD bodies, including the entity-escaped HTML some ATS APIs return.

Greenhouse's ``content`` field is HTML whose tags are themselves escaped
(``&lt;p&gt;``). Parsing it once only decodes the entities and leaves literal
``<p>`` tags in the "plain" text, which then reach the classifier, the parser's
quotes and the app. Escaped markup is decoded until no escaped tag remains, then
the tags are removed once.
"""
from __future__ import annotations

from html import unescape
from html.parser import HTMLParser
import re

CLEAN_VERSION = "jd-text-clean-v2"
_TAGS = r"(?:p|div|li|ul|ol|br|span|strong|b|em|i|u|a|h[1-6]|table|tr|td|th|section|article|font|sup|sub)"
_LIVE_TAG = re.compile(rf"</?{_TAGS}(?:\s[^<>]*)?/?>", re.I)
_ESCAPED_TAG = re.compile(rf"&(?:amp;)*lt;/?{_TAGS}(?:\s|/|&(?:amp;)*gt;)", re.I)


class _TextExtractor(HTMLParser):
    BREAK_TAGS = {"p", "div", "li", "ul", "ol", "br", "h1", "h2", "h3", "h4", "h5", "h6",
                  "tr", "table", "section", "article"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.BREAK_TAGS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.BREAK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def looks_like_html(text: str) -> bool:
    return bool(_LIVE_TAG.search(text) or _ESCAPED_TAG.search(text))


def html_to_text(value: object) -> str:
    if not value:
        return ""
    text = str(value)
    for _ in range(3):  # &amp;lt;p&amp;gt; is escaped twice
        if not _ESCAPED_TAG.search(text):
            break
        text = unescape(text)
    parser = _TextExtractor()
    parser.feed(text)
    parser.close()
    lines = [re.sub(r"\s+", " ", unescape(line)).strip() for line in "".join(parser.parts).splitlines()]
    return "\n".join(line for line in lines if line)
