"""Server-side markdown rendering, sanitized.

Fenced code blocks become copyable, wrapping text boxes in the chat UI. The
model can create one by answering with normal Markdown fences, e.g.:

```text
copy this
```
"""
import html as html_lib
import re
from typing import NamedTuple

import nh3
from markdown_it import MarkdownIt

_CODE_BLOCK_RE = re.compile(r"<pre><code>(.*?)</code></pre>", re.DOTALL)
# A whole tag in nh3-sanitized HTML: text has no raw < or >, and every
# attribute value is double-quoted (with " escaped), so a tag runs from its <
# to the first > outside quotes.
_TAG_RE = re.compile(r'<(?:"[^"]*"|[^">])*>')
# A table's opening tag (with the attributes nh3 leaves it) or closing tag.
_TABLE_TAG_RE = re.compile(r'<table(?:\s+[\w:-]+="[^"]*")*>|</table>')
# The box a table scrolls sideways in (.table-scroll in app.css). It is a Tab
# stop with a name, like #chat-prefill, so it scrolls from the keyboard too.
_TABLE_SCROLL_OPEN = '<div class="table-scroll" role="region" aria-label="Table" tabindex="0">'
# Matches links and images in nh3-sanitized HTML, where every attribute value
# is double-quoted (with " escaped), anchors never nest and <img> has no "/>".
_LINK_RE = re.compile(r'<a((?:\s+[\w:-]+="[^"]*")*)>(.*?)</a>', re.DOTALL)
_IMG_RE = re.compile(r'<img((?:\s+[\w:-]+="[^"]*")*)>')
_HREF_RE = re.compile(r'\shref="([^"]*)"')
_SRC_RE = re.compile(r'\ssrc="([^"]*)"')
_ALT_RE = re.compile(r'\salt="([^"]*)"')
_REL_TARGET_RE = re.compile(r'\s(?:rel|target)="[^"]*"')
_SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*:", re.IGNORECASE)
_WEB_URL_RE = re.compile(r"(?:https?:)?//", re.IGNORECASE)
# A bare web address in prose. Quotes, backticks and backslashes end it: they
# are Markdown or prose around the URL far more often than part of it.
_BARE_URL_RE = re.compile(r"(?<![\w.+-])https?://[^\s<>\"'`\\]+", re.IGNORECASE)
_URL_TRAILING_PUNCTUATION = ".,:;!?*_~"
_URL_CLOSING_BRACKETS = {")": "(", "]": "["}


class _BareUrl(NamedTuple):
    schema: str
    index: int
    last_index: int
    text: str
    url: str


def _trim_url(url: str) -> str:
    """Leave out what ends the sentence rather than the URL: trailing
    punctuation, and a closing bracket the URL didn't open, so
    "(see https://x.y/a_(b))." links https://x.y/a_(b)."""
    while url:
        last = url[-1]
        opening = _URL_CLOSING_BRACKETS.get(last)
        if last in _URL_TRAILING_PUNCTUATION or (opening and url.count(last) > url.count(opening)):
            url = url[:-1]
        else:
            break
    return url


class _BareUrls:
    """Finds bare http(s) URLs for markdown-it's linkify rules.

    It provides the part of linkify-it's interface that those rules call:
    linkify-it-py is not a dependency, and its fuzzy matching would also link
    file names such as README.md as web addresses.
    """

    def pretest(self, text: str) -> bool:
        return "://" in text

    def test(self, text: str) -> bool:
        return bool(self.match(text))

    def match(self, text: str) -> list[_BareUrl]:
        return [link for found in _BARE_URL_RE.finditer(text) if (link := self._link(found))]

    def match_at_start(self, text: str) -> _BareUrl | None:
        found = _BARE_URL_RE.match(text)
        return self._link(found) if found else None

    @staticmethod
    def _link(found: re.Match) -> _BareUrl | None:
        url = _trim_url(found.group(0))
        schema, _, rest = url.partition("://")
        if not rest:
            return None
        return _BareUrl(schema.lower() + ":", found.start(), found.start() + len(url), url, url)


def _markdown_it(**options) -> MarkdownIt:
    md = MarkdownIt("commonmark", {"linkify": True, **options}).enable(["table", "linkify"])
    md.linkify = _BareUrls()
    return md


_md = _markdown_it()
# Hermes' replies mean their single line breaks (a list of one item per line),
# where CommonMark would join the lines into one paragraph.
_chat_md = _markdown_it(breaks=True)
# Memory entries are Hermes' plain notes: the <name> in "clone into
# ~/src/<name>" is a placeholder, not raw HTML for nh3 to drop with its words.
_memory_md = _markdown_it(html=False)
# Hermes's own words in a chat (a command's answer, a notice) are both: one
# item per line, and "Usage: /queue <prompt>" names a placeholder.
_hermes_md = _markdown_it(breaks=True, html=False)


def _url_kind(attr_value: str) -> str:
    """Classify an href/src: web (http(s)://host, //host), relative or other
    (mailto:…). Without the slashes, http:pic.png is no web address: the
    browser resolves it against the dashboard page, like pic.png."""
    url = html_lib.unescape(attr_value).strip()
    if _WEB_URL_RE.match(url):
        return "web"
    scheme = _SCHEME_RE.match(url)
    if scheme and scheme.group(0).lower() not in ("http:", "https:"):
        return "other"
    return "relative"


def _dashboard_links(safe_html: str) -> str:
    """Make the links and images in rendered Markdown work in the dashboard.

    Its pages are hx-boosted, and htmx 1.9 boosts a link to the dashboard's
    host name whatever the port: http://<host>:5075 became a blocked
    cross-origin XHR, and other web links replaced the dashboard. So web
    links open in a new tab, which htmx leaves alone. It boosts that host
    name whatever the scheme too: ssh://<host> became a dead XHR. So links
    with another scheme (ssh:, ftp:, mailto:) opt out of boosting, and the
    browser hands them to their app. Relative URLs (references/foo.md,
    #section, images/pic.png) point at files beside a skill or note that the
    dashboard doesn't serve: such links became GETs that 404, so they become
    plain text, and such images would 404 too, so they become their alt text.
    """
    def replace_link(match: re.Match) -> str:
        attrs, text = match.groups()
        href = _HREF_RE.search(attrs)
        if not href:
            return match.group(0)
        kind = _url_kind(href.group(1))
        if kind == "web":
            attrs = _REL_TARGET_RE.sub("", attrs)
            return f'<a{attrs} target="_blank" rel="noopener noreferrer">{text}</a>'
        if kind == "relative":
            return text
        return f'<a{attrs} hx-boost="false">{text}</a>'  # ssh:, mailto: and the like

    def replace_image(match: re.Match) -> str:
        src = _SRC_RE.search(match.group(1))
        if not src or _url_kind(src.group(1)) != "relative":
            return match.group(0)
        alt = _ALT_RE.search(match.group(1))
        # As text: the value's &quot; is a plain quote there.
        return html_lib.escape(html_lib.unescape(alt.group(1)), quote=False) if alt else ""

    return _LINK_RE.sub(replace_link, _IMG_RE.sub(replace_image, safe_html))


def _copyable_code_blocks(safe_html: str) -> str:
    """Wrap sanitized <pre><code> blocks with a copy toolbar.

    The Markdown is sanitized before this runs, and the inserted wrapper/button
    markup is constant, so user/model content never lands in an HTML attribute.
    """
    def replace(match: re.Match) -> str:
        code_html = match.group(1)
        plain = html_lib.unescape(code_html).strip("\n")
        line_count = plain.count("\n") + 1 if plain else 1
        label = f"{line_count} line{'s' if line_count != 1 else ''}"
        return (
            '<div class="copy-box" data-copy-box="true">'
            '<div class="copy-box-toolbar">'
            f'<span class="copy-box-label">Text box · {label}</span>'
            '<button type="button" class="copy-btn" data-copy-button="true" aria-label="Copy text box">Copy</button>'
            '</div>'
            f'<pre class="copy-box-body"><code>{code_html}</code></pre>'
            '</div>'
        )

    return _CODE_BLOCK_RE.sub(replace, safe_html)


def _scrollable_tables(safe_html: str) -> str:
    """Put each table in a box of its own that scrolls sideways.

    A table wider than the text was squeezed into it, its cells broken
    between any two letters. Like the copy box, the box is constant markup
    added to sanitized HTML, a table inside a table included (nh3 closes
    every table it opens).
    """
    def wrap(match: re.Match) -> str:
        tag = match.group(0)
        return tag + "</div>" if tag == "</table>" else _TABLE_SCROLL_OPEN + tag

    return _TABLE_TAG_RE.sub(wrap, safe_html)


def _escape_attribute_brackets(safe_html: str) -> str:
    """Escape the < and > that nh3's serializer leaves raw inside attribute
    values, so that every < left in the HTML starts a real tag.

    The rewrites below look for tags with regular expressions. A title of
    "<pre><code>…</code></pre>" read as a code block to them: the copy box's
    markup was written into the attribute, its quotes ended it, and the rest
    of the title (an <img onerror>, say) became live HTML.
    """
    def escape(match: re.Match) -> str:
        inside = match.group(0)[1:-1]
        return "<" + inside.replace("<", "&lt;").replace(">", "&gt;") + ">"

    return _TAG_RE.sub(escape, safe_html)


def _render(md: MarkdownIt, text: str) -> str:
    safe_html = _escape_attribute_brackets(nh3.clean(md.render(text or "")))
    return _scrollable_tables(_copyable_code_blocks(_dashboard_links(safe_html)))


def render_markdown(text: str) -> str:
    """Authored Markdown (skills, dashboard command replies)."""
    return _render(_md, text)


def render_chat_markdown(text: str) -> str:
    """What Hermes wrote in a chat, keeping its single line breaks."""
    return _render(_chat_md, text)


def render_hermes_markdown(text: str) -> str:
    """Hermes's own words in a chat, not the model's (its answer to one of its
    commands, a notice): its single line breaks kept, any HTML shown as text."""
    return _render(_hermes_md, text)


def render_memory_markdown(text: str) -> str:
    """A memory store's entries, with any HTML in them shown as text."""
    return _render(_memory_md, text)


def markdown_to_text(text: str) -> str:
    """The plain words of a memory entry's Markdown on one line, for short
    previews: cutting the raw Markdown can leave a dangling backtick or
    bracket. HTML in it stays text, as in the full view."""
    words = nh3.clean(_memory_md.render(text or ""), tags=set())
    return " ".join(html_lib.unescape(words).split())
