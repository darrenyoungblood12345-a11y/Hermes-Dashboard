"""Presentation-layer redactor for credentials in chat text and data.

redact_sensitive_text scrubs free text: what chat shows of a tool call, an
approval card and the model's reasoning, and the text of a `/save … redact`
download. redact_sensitive_data walks data (a download's rows, a tool
result's fields) and also scrubs by key.

It goes by pattern, so it catches the shapes below and can miss others:

- a value after a secret-like label (`password=…`, `"api_key": "…"`,
  `OPENAI_API_KEY=…`, `clientSecret: …`, `--github-token …`): quoted values
  whole, unquoted ones up to the next space;
- `Authorization:` (any scheme), `Cookie:` and `Set-Cookie:` headers;
- the password of a URL (`scheme://user:pw@host`), and secret-named query
  parameters (`?key=…&access_token=…`);
- `curl -u user:pw` and `sshpass -p pw`;
- PEM private-key blocks;
- `Bearer …`, also with its token on the next line, and bare tokens of a
  well-known shape (_TOKENS).

Words after a label that say it has no value, or why it was refused, stay
("DB_PASSWORD: unbound variable", "token: 401 Unauthorized"). The rule is
agent_collector.NO_VALUE, so that a mirror's collector and this agree on it,
as they do on what is a token on the line after "Bearer" (scrub_wrapped_bearer).

Every pattern is anchored (at the start of a run of name characters, at a
literal) so that a long line is read once, not once per character.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache

from app.services.agent_collector import NO_VALUE, scrub_wrapped_bearer

REDACTED = "[REDACTED]"

# ---- which labels name a secret ---------------------------------------------------------

# A label's words: OPENAI_API_KEY, clientSecret, X-Api-Key, APIKey.
_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
# A word that ends in one of these names a secret (password, dbpassword, authtoken)...
_SECRET_ENDINGS = ("password", "passwd", "passphrase", "secret", "token")
# ...as do these whole words. "tokens", "secrets" and "keys" are not secrets (max_tokens).
_SECRET_NAMES = frozenset({
    "pwd", "apikey", "secretkey", "privatekey", "accesskey", "authkey", "sshpass", "credential", "credentials",
})
# "key" alone is any key (sort_key): only these kinds of key are secrets.
_KEY_KINDS = frozenset({
    "api", "access", "secret", "private", "auth", "encryption", "signing", "master", "license", "account",
    "consumer", "client", "subscription", "app",
})
# One more word may follow the name (SECRET_KEY_BASE, password_hash, API_KEY_PROD), unless it
# says the value is something else about the secret.
_DESCRIBING_WORDS = frozenset({
    "id", "ids", "name", "names", "type", "types", "count", "limit", "url", "uri", "endpoint", "path", "file",
    "dir", "env", "var", "length", "len", "size", "ttl", "expiry", "expires", "expiration", "expired", "required",
    "enabled", "disabled", "policy", "field", "header", "prefix", "suffix", "version", "ref", "arn", "usage",
    "budget", "bucket", "rate", "auth", "manager", "hint", "label", "format", "source", "mode", "status", "state",
    "scope", "exists", "set", "age", "rotation", "cmd", "command", "regex", "pattern", "strength", "attempts",
    "error", "errors", "timeout", "provider", "kind", "class", "stdin", "prompt", "placeholder", "help",
    "description",
})
# Query parameters that carry a credential besides the labels above (?key=…, a signed URL's signature).
_QUERY_NAMES = frozenset({"sig", "signature", "auth"})


def _names_a_secret(words: list[str]) -> bool:
    last = words[-1]
    if last.endswith(_SECRET_ENDINGS) or last in _SECRET_NAMES:
        return True
    if last == "key":
        return len(words) > 1 and words[-2] in _KEY_KINDS
    # DB_PASS, but not a bare "pass" ("tests pass: 12").
    return last == "pass" and len(words) > 1


@lru_cache(maxsize=4096)
def _label_kind(label: str) -> str:
    """What the value after *label* is: "secret", an "authorization" or
    "cookie" header's, or "" for any other label."""
    found = list(_WORDS.finditer(label))
    while found and found[-1].group().isdigit():  # password2, TOKEN_1
        found.pop()
    words = [word.group().lower() for word in found]
    if not words:
        return ""
    if words[-1] == "authorization":
        return "authorization"
    if words in (["cookie"], ["set", "cookie"]):
        return "cookie"
    if _names_a_secret(words):
        return "secret"
    # A word after the name, joined as an identifier's is (_ or camelCase): a "-" or "." joins
    # a flag's or a file's (--password-stdin, token.py, a host named token-service).
    if len(words) > 1 and words[-1] not in _DESCRIBING_WORDS and _names_a_secret(words[:-1]):
        if label[found[-2].end():found[-1].start()] in ("", "_"):
            return "secret"
    return ""


# A dict key that is a name (one or two words), not a sentence that mentions a password.
_KEY_NAME = re.compile(r"\s*[\w.-]+(?:[ ][\w.-]+)?\s*")


def _key_kind(key: object) -> str:
    if not isinstance(key, str) or len(key) > 64 or not _KEY_NAME.fullmatch(key):
        return ""
    return _label_kind(key.strip())


# ---- values -------------------------------------------------------------------------------

# A label that may name a secret, and what joins it to its value. It starts
# a run of name characters, holds one of the stems, and is followed by ":" or
# "=" (past a closing quote, "]" or Markdown emphasis), or, for a --flag, by
# a space. _label_kind then says whether it does name one.
_LABEL = re.compile(
    r"(?<![A-Za-z0-9_.-])(?P<dash>--?)?"
    r"(?P<label>(?:(?:api|access|secret|private|auth|encryption|signing|master|license)[ ](?=key))?"
    r"(?=[A-Za-z0-9_.-]*?(?:key|token|secret|pass|pwd|credential|authorization|cookie))[A-Za-z0-9_.-]+)"
    r"(?:\\*[\"'`])?\]?[*_]{0,2}"
    r"(?:[ \t]*(?P<sep>=>|:=|[:=])[ \t]*(?:[*_]{1,2}[ \t]*)?|(?(dash)[ \t]+|(?!)))",
    re.IGNORECASE,
)
# f"…", r'…'
_STRING_PREFIX = re.compile(r"[fFrRbBuU]{1,2}(?=[\"'])")
# A quoted value, to its closing quote: "…", '…', `…`, or \"…\" inside a JSON string.
_QUOTED = re.compile(
    r"(?P<q>[\"'`])(?P<body>(?:(?!(?P=q))[^\\\n]|\\.)*)(?P=q)"
    r"|(?P<e>\\+[\"'])(?P<ebody>[^\n]*?)(?<!\\)(?P=e)"
)
_OPEN_QUOTE = re.compile(r"\\*[\"'`]")
_BARE = re.compile(r"[^\s,;\"'`}]+")
_WORD = re.compile(r"\S+")
# A header's value: the rest of its line, or of the quoted text it is in.
_HEADER_VALUE = re.compile(r"[^\n\"'`]*")
_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*[ \t]+(?=\S)")
# A reference to a secret kept elsewhere, not the secret: $TOKEN, ${TOKEN}, $(cat key).
_SHELL_REF = re.compile(r"\$(?:[A-Z_][A-Z0-9_]*(?![A-Za-z0-9_])|[{(])")
# Code or a placeholder where a literal would be: get_token(), os.environ["X"], <token>,
# and what opens a list, dict or call (read on: its members may be labelled).
_NOT_LITERAL = re.compile(
    _SHELL_REF.pattern + r"|[A-Za-z_][\w.]*(?:\([^()\n]*\)|\[[^\[\]\n]*\])|<[^<>\s]+>|[{\[(]"
)
# Unquoted words that say something about a secret instead of being one ("password: required").
_PLAIN_VALUES = frozenset({
    "none", "null", "nil", "undefined", "true", "false", "yes", "no", "on", "off", "required", "optional",
    "enabled", "disabled", "missing", "invalid", "expired", "unset", "empty", "redacted", "hidden",
    "str", "string", "int", "bool", "bytes", "text", "include", "omit", "same-origin",
})


def _is_plain(value: str) -> bool:
    return value.rstrip(").]:.").lower() in _PLAIN_VALUES


def _quoted_span(text: str, start: int) -> tuple[int, int] | None:
    """The inside of the quoted text at *start*: to its closing quote, or to
    the end of the line when it has none (a cut-off output). None if no quote
    opens there."""
    quoted = _QUOTED.match(text, start)
    if quoted is not None:
        return quoted.span("body" if quoted["q"] else "ebody")
    opener = _OPEN_QUOTE.match(text, start)
    if opener is None:
        return None
    end = text.find("\n", opener.end())
    return opener.end(), len(text) if end < 0 else end


def _labelled_span(text: str, label: re.Match, kind: str) -> tuple[int, int] | None:
    """Where the secret after *label* is, or None when what follows is no
    literal secret (nothing, a placeholder, code, another flag)."""
    start = label.end()
    if NO_VALUE.match(text, start):
        return None  # "DB_PASSWORD: unbound variable" says that there is none
    prefix = _STRING_PREFIX.match(text, start)
    if prefix is not None:
        start = prefix.end()
    span = _quoted_span(text, start)
    quoted = span is not None
    if span is None:
        # In the text, not the value: os.environ["X"] runs past the quote the
        # value ends at. And before its end is looked for: one long line of
        # "token=[token=[…" took time by the square of its length.
        scheme = _SCHEME.match(text, start) if kind == "authorization" else None
        if _NOT_LITERAL.match(text, scheme.end() if scheme else start):
            return None
        value = (_BARE if kind == "secret" else _HEADER_VALUE).match(text, start)
        if value is None:
            return None
        span = start, start + len(value.group().rstrip(" \t\r\\"))
    start, end = span
    if kind == "authorization":
        # "Basic dXNl…": the scheme stays, the credentials go.
        scheme = _SCHEME.match(text, start, end)
        if scheme is not None:
            start = scheme.end()
    value = text[start:end]
    if not value.strip() or _SHELL_REF.match(value):
        return None
    if not quoted:
        if _is_plain(value):
            return None
        if label["sep"] is None and value.startswith("-"):
            return None  # --no-password -h host: the next flag
        if label["label"].lower() == "pwd" and value[0] in "/~":
            return None  # the shell's working directory
    return start, end


def _replace(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    parts, done = [], 0
    for start, end in spans:
        parts += (text[done:start], REDACTED)
        done = end
    parts.append(text[done:])
    return "".join(parts)


def _redact_labelled(text: str) -> str:
    spans, position = [], 0
    while (label := _LABEL.search(text, position)) is not None:
        kind = _label_kind(label["label"][-64:])
        if not kind:
            position = label.end("label")
            continue
        span = _labelled_span(text, label, kind)
        if span is None:
            position = label.end()  # read on: get_token(password="…")
            continue
        spans.append(span)
        position = span[1]
    return _replace(text, spans)


# ---- other shapes -----------------------------------------------------------------------

# -----BEGIN … PRIVATE KEY----- to its END line; without one (a cut-off output), the key text after it.
_PRIVATE_KEY = re.compile(
    r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
    r"(?:((?:[^-]|-(?!----))*)(-----END [A-Z0-9 ]*PRIVATE KEY-----)|([A-Za-z0-9+/=\s\\]*))"
)
# scheme://user:password@host, the password up to the host's "@".
_URL_PASSWORD = re.compile(r"(://[^\s:/@]*:)([^\s/?#\"'`<>|,]+)(@)")
_QUERY_PARAM = re.compile(r"([?&](?:amp;)?)([A-Za-z0-9_.~%\[\]-]+)=([^&#\s\"'`<>]+)")
_CURL_LINE = re.compile(r"\bcurl\b[^\n]*")
_CURL_USER = re.compile(r"(?<![\w-])(?:-u|--user)(?:=|[ \t]+)")
# sshpass's own options, then -p and the password (attached or not): never the -p of the command it runs.
_SSHPASS = re.compile(r"\bsshpass(?:[ \t]+-[vVhe]|[ \t]+-[fdP][ \t]*\S+)*[ \t]+-p[ \t]*")
# Not "Bearer undefined": JavaScript's word for a variable that isn't there.
_BEARER = re.compile(r"(?i)(\bBearer[ \t]+)(?!undefined(?![\w.~+/=-]))[A-Za-z0-9._~+/=-]{6,}")
# Tokens known by their shape, wherever they stand.
_TOKENS = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"(?P<sk>sk-[A-Za-z0-9_-]{20,})"                                    # OpenAI, Anthropic, OpenRouter
    r"|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"         # GitHub
    r"|glpat-[A-Za-z0-9_-]{20,}"                                        # GitLab
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"                                    # Slack
    r"|(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])"                           # AWS access key id
    r"|AIza[A-Za-z0-9_-]{35}"                                           # Google API key
    r"|eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"      # JWT
    r")"
)


def _private_key(found: re.Match) -> str:
    begin, end = found[1], found[3] or ""
    body = found[2] if found[3] else found[4]
    key = body.strip()
    if not key:
        return found[0]
    lead = body[: len(body) - len(body.lstrip())]
    return f"{begin}{lead}{REDACTED}{body[len(lead) + len(key):]}{end}"


def _url_password(found: re.Match) -> str:
    return found[0] if _SHELL_REF.match(found[2]) else f"{found[1]}{REDACTED}{found[3]}"


def _query_param(found: re.Match) -> str:
    name, value = found[2], found[3]
    words = _WORDS.findall(name)
    secret = name.lower() == "key" or (words and words[-1].lower() in _QUERY_NAMES) or _label_kind(name[-64:])
    if not secret or _NOT_LITERAL.match(value) or _is_plain(value):
        return found[0]
    return f"{found[1]}{name}={REDACTED}"


def _token(found: re.Match) -> str:
    # sk-fading-circle is a CSS class: a key has digits.
    if found["sk"] and not any(char.isdigit() for char in found["sk"]):
        return found[0]
    return REDACTED


def _shell_word(text: str, start: int) -> tuple[int, int] | None:
    """The command-line word at *start*, without its quotes."""
    span = _quoted_span(text, start)
    if span is None:
        word = _WORD.match(text, start)
        span = word.span() if word is not None else None
    return span


def _redact_command_passwords(text: str) -> str:
    spans = []
    if "curl" in text:
        for line in _CURL_LINE.finditer(text):
            for flag in _CURL_USER.finditer(text, line.start(), line.end()):
                word = _shell_word(text, flag.end())  # user:password
                colon = text.find(":", *word) if word is not None else -1
                if colon >= 0 and colon + 1 < word[1] and not _SHELL_REF.match(text, colon + 1):
                    spans.append((colon + 1, word[1]))
    if "sshpass" in text:
        for flag in _SSHPASS.finditer(text):
            word = _shell_word(text, flag.end())
            if word is not None and word[0] < word[1] and not _SHELL_REF.match(text, word[0]):
                spans.append(word)
    return _replace(text, sorted(spans))


def redact_sensitive_text(value: object) -> str:
    """*value* as text, with the credentials it holds in a known shape (see
    the module's list) replaced by [REDACTED]."""
    text = str(value or "")
    if "PRIVATE KEY-----" in text:
        text = _PRIVATE_KEY.sub(_private_key, text)
    if "://" in text:
        text = _URL_PASSWORD.sub(_url_password, text)
    if "=" in text:
        text = _QUERY_PARAM.sub(_query_param, text)
    text = _redact_command_passwords(text)
    # Before the labels: "Bearer" alone on the first line is a label's value.
    text = scrub_wrapped_bearer(text, REDACTED)
    text = _redact_labelled(text)
    text = _BEARER.sub(r"\1" + REDACTED, text)
    return _TOKENS.sub(_token, text)


# ---- data -------------------------------------------------------------------------------

# Data nested deeper than this is scrubbed whole instead of walked.
_MAX_DEPTH = 64
_JSON_START = re.compile(r"\s*[\[{]")


class _RepeatedKey(ValueError):
    """A JSON object names a key twice: reading it would drop a value."""


def _json_object(pairs: list[tuple[str, object]]) -> dict:
    members = dict(pairs)
    if len(members) != len(pairs):
        raise _RepeatedKey
    return members


def _redact_string(value: str, depth: int) -> str:
    """Text that is a JSON object or array is read, scrubbed as data (so by
    key, and through JSON nested in its strings) and written back as JSON;
    it is left as it was when nothing in it was scrubbed. Any other text is
    scrubbed as text."""
    if _JSON_START.match(value):
        try:
            parsed = json.loads(value, object_pairs_hook=_json_object)
        except (ValueError, RecursionError):
            parsed = None
        if isinstance(parsed, (dict, list)):
            scrubbed = _redact_data(parsed, False, depth + 1)
            if scrubbed == parsed:
                return value
            return json.dumps(scrubbed, ensure_ascii=False, indent=2 if "\n" in value.strip() else None)
    return redact_sensitive_text(value)


def _redact_data(value, secret: bool, depth: int):
    if depth > _MAX_DEPTH and isinstance(value, (str, dict, list, tuple)):
        return REDACTED
    if isinstance(value, str):
        if secret:
            return REDACTED if value.strip() else value
        return _redact_string(value, depth)
    if isinstance(value, dict):
        return {
            (redact_sensitive_text(key) if isinstance(key, str) else key):
                _redact_data(item, secret or bool(_key_kind(key)), depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_data(item, secret, depth + 1) for item in value]
    if secret and isinstance(value, (int, float)) and not isinstance(value, bool):
        return REDACTED
    return value


def redact_sensitive_data(value, key: str = ""):
    """*value* (text, numbers, lists and dicts: a row, a tool result) with its
    credentials replaced by [REDACTED]; *key* is the name it is stored
    under, when it has one.

    - Text is scrubbed as redact_sensitive_text does. Text that is JSON is
      scrubbed as the data it holds and stays JSON.
    - A value under a secret-like key ("password", "X-Api-Key",
      "OPENAI_API_KEY", "Authorization") is scrubbed whatever it looks
      like: text and numbers become [REDACTED]. A list or dict under such
      a key keeps its shape and keys, and everything in it is scrubbed the
      same way. Nothing (None), true/false and empty text stay: they hold
      no secret.
    - Data nested more than _MAX_DEPTH levels deep is replaced whole.
    """
    return _redact_data(value, bool(_key_kind(key)), 0)
