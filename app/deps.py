"""Shared template engine instance for every router."""
import ipaddress
import re
from urllib.parse import urlsplit

from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from app import settings
from app.agent_context import LOCAL_AGENT
from app.colors import pct_color
from app.config import HERMES_WEB_UI_URL, TEMPLATES_DIR
from app.services.autosend import link_signature
from app.services.chat_files import human_size, split_user_message
from app.services.hermes_command_catalog import model_command_choices

HUMAN_UNITS = ((1e9, "B"), (1e6, "M"), (1e3, "K"))
# One label of a link's host, IDNA-encoded. Browsers refuse spaces, "%", "<",
# ">" and most other punctuation in a host (WHATWG's forbidden code points).
HOST_LABEL_RE = re.compile(r"[a-z0-9_-]+")


def human_num(n) -> str:
    """1234 → "1.2K". Rounding that reaches 1000 moves up a unit (999,950 was
    shown as "1000.0K"); negatives and floats are handled too."""
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        return str(n)
    sign = "-" if n < 0 else ""
    n = abs(n)
    for index, (factor, suffix) in enumerate(HUMAN_UNITS):
        if n >= factor:
            text = f"{n / factor:.1f}"
            if float(text) >= 1000 and index > 0:
                factor, suffix = HUMAN_UNITS[index - 1]
                text = f"{n / factor:.1f}"
            return f"{sign}{text}{suffix}"
    return f"{sign}{n:.0f}" if n == int(n) else f"{sign}{n:.1f}"


def shorten(value, limit: int) -> str:
    """{{ text | shorten(110) }}: the text on one line, cut at the last word
    boundary within *limit* characters and marked "…" (a single longer word
    is cut inside it). A cut at exactly *limit* ended previews inside a figure,
    where "3,270" read as "3,27…" and "171,905" as "171,90…"."""
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if text[limit] != " " and " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:—–-") + "…"


def plural(count, singular: str, plural_form: str | None = None) -> str:
    """{{ n }} {{ n | plural("session") }} → "1 session" / "2 sessions"."""
    return singular if count == 1 else (plural_form or f"{singular}s")


def human_hashrate(n) -> str:
    n = float(n or 0)
    for factor, unit in ((1e18, "EH/s"), (1e15, "PH/s"), (1e12, "TH/s"),
                         (1e9, "GH/s"), (1e6, "MH/s"), (1e3, "KH/s")):
        if n >= factor:
            return f"{n / factor:.2f} {unit}"
    return f"{n:.0f} H/s"


def _ipv4_number(part: str) -> int | None:
    """One part of an IPv4 address as WHATWG's URL parser reads it: hex after
    "0x", octal after a leading "0", else decimal; None if it is no number."""
    radix = 10
    if len(part) >= 2 and part.startswith("0x"):
        part, radix = part[2:], 16
    elif len(part) >= 2 and part.startswith("0"):
        part, radix = part[1:], 8
    elif not part:
        return None
    if not part:  # "0x" alone is 0
        return 0
    if part.strip("0123456789abcdef"[:radix]):
        return None
    return int(part, radix)


def _valid_ipv4(labels: list[str]) -> bool:
    """WHATWG's IPv4 parser: at most four numbers, each but the last at most
    255, and the last one filling the bytes left ("1.2.3", "0x7f.1" and
    "3232235521" are addresses too)."""
    numbers = [_ipv4_number(label) for label in labels]
    if len(numbers) > 4 or None in numbers:
        return False
    return all(number <= 255 for number in numbers[:-1]) and numbers[-1] < 256 ** (5 - len(numbers))


def _valid_host(host: str | None, bracketed: bool = False) -> bool:
    """urlsplit's hostname (lower-cased, an IPv6 address without brackets) if
    a browser can parse it: a bracketed IPv6 address, or a domain or IPv4
    address whose labels are letters, digits, "-" and "_" once IDNA-encoded.
    So "bücher.de" passes, but not "exa mple.com", "example.com%" or "<b>"
    (Chrome throws on those, or opens "exa%20mple.com").

    A host whose last label is a number (all digits, or "0x" and hex) is an
    IPv4 address to a browser, and must be a valid one: "256.1.1.1",
    "1.2.3.4.5" and "999999999999" made new URL() throw. Brackets hold only an
    IPv6 address: urlsplit also takes an IPvFuture "[v1.x]", which browsers
    don't."""
    if not host:
        return False
    if bracketed:
        try:
            return ipaddress.IPv6Address(host).scope_id is None  # no "%25eth0" zone
        except ValueError:
            return False
    try:
        labels = host.encode("idna").decode("ascii").removesuffix(".").split(".")
    except UnicodeError:  # an empty or over-long label ("example..com")
        return False
    if not all(HOST_LABEL_RE.fullmatch(label) for label in labels):
        return False
    last = labels[-1]
    ends_in_number = last.isdigit() or _ipv4_number(last) is not None
    return not ends_in_number or _valid_ipv4(labels)


def http_url(value) -> str:
    """The URL if it is a plain http(s) link a browser can open, else "".

    Project files can be written by Hermes (or a pasted plan), so a widget URL
    is untrusted: `javascript:`/`data:` hrefs must never reach the page.
    The URL is checked as given, since that is what the page links to. Like a
    browser, urlsplit drops tabs and newlines ("java<TAB>script:" is
    javascript:) and leading control characters; any other character in a
    scheme leaves no scheme at all, which is refused too.
    It needs a valid host: "http://:80" and "http://@" have a netloc but no
    host, a malformed one ("http://[::1") makes urlsplit raise, and
    "exa mple.com" or "<b>" have characters no host can hold. A port must be
    a number from 0 to 65535 ("example.com:abc" and ":99999" make .port raise).
    """
    url = str(value or "").strip()
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port  # read only to validate it: a bad port raises
    except ValueError:
        return ""
    bracketed = parts.netloc.rpartition("@")[2].startswith("[")
    return url if parts.scheme.lower() in ("http", "https") and _valid_host(host, bracketed) else ""


def _asset_version() -> str:
    """The version the pages' stylesheet and scripts are served under: the
    ?v= key in templates/base.html, the one place it is written (it is bumped
    there whenever a static file changes). "" when it can't be read."""
    try:
        template = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
    except OSError:
        return ""
    found = re.search(r"/static/css/app\.css\?v=([\w-]+)", template)
    return found.group(1) if found else ""


# What a tab must have loaded to be current (see main.fresh_assets_on_navigation).
ASSET_VERSION = _asset_version()

def agent_q(agent=None, lead: str = "&") -> Markup:
    """`&agent=<id>` to add to a partial's URL so it shows the agent the
    page shows, "" for the local agent (and where a template has no agent):
    the local agent's URLs stay as they were. *lead* is "?" for a URL with
    no query yet. Markup, so the "&" isn't escaped: an id is letters, digits
    and "-" (agents.AGENT_ID)."""
    if not agent or not agent.get("read_only"):
        return Markup("")
    return Markup(f"{lead}agent={agent['id']}")


def repos_home() -> str:
    """Hermes's home as the Repos pages name it (~/.hermes unless configured)."""
    from app.services import repos

    return repos.HOME_SHOWN


templates = Jinja2Templates(directory=TEMPLATES_DIR)
templates.env.globals["agent_q"] = agent_q
templates.env.globals["autosend_sig"] = link_signature
templates.env.globals["pct_color"] = pct_color
templates.env.globals["repos_home"] = repos_home
templates.env.filters["human_num"] = human_num
templates.env.filters["shorten"] = shorten
templates.env.filters["human_hashrate"] = human_hashrate
templates.env.filters["http_url"] = http_url
templates.env.filters["plural"] = plural
templates.env.filters["chat_message"] = split_user_message
templates.env.filters["human_size"] = human_size
# "" when none is set (or it is no http(s) link): the Hermes page shows no link.
templates.env.globals["hermes_web_ui_url"] = http_url(HERMES_WEB_UI_URL)
templates.env.globals["model_command_choices"] = model_command_choices
# The name the pages' title and nav show (dashboard.yaml product.name).
templates.env.globals["product_name"] = settings.current().product.name
# Where the dashboard and its Hermes run, as a sentence says it ("this
# machine"; dashboard.yaml agent.where, else "the <label>").
templates.env.globals["local_agent_place"] = LOCAL_AGENT.place
