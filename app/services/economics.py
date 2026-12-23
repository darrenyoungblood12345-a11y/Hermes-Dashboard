"""The Economics tab's ledger: recurring costs and income sources, kept in
economics.json in the dashboard's data folder, and the balance they add up to.

The file is the user's (and the Hermes agent's) to edit by hand as well as
through the tab; deploy/ECONOMICS.md documents it:

    {
      "version": 1,
      "costs":  [{"id": "c-1a2b3c4d", "name": "…", "amount_usd": 20.0,
                  "cadence": "monthly", "note": ""}],
      "income": [{"id": "i-…", "kind": "manual", "name": "…", "amount_usd": 1.5,
                  "cadence": "daily", "note": ""},
                 {"id": "i-…", "kind": "moneroocean", "name": "Monero pool mining",
                  "wallet": "4…"}]
    }

It is read again whenever it changes on disk, validated row by row (a bad
row is left out and named in "problems"), and written whole through a temp
file and os.replace. A file that isn't JSON is reported and never
overwritten. With no file the tab is empty; the first save creates it.

Because people and an agent write it by hand, a save never throws away what
it doesn't understand: keys it doesn't know, fields of a row it doesn't
know, and rows that fail validation are written back exactly as they were.
A save reads the file from disk under a lock, not from what the tab last
showed, so a hand edit made a moment before is kept: a lock this process's
threads share, and an flock of the file's folder that another process (a
second dashboard on the same data folder, or an agent as ECONOMICS.md says)
takes too. A save also checks the file just before its rename: if one was
renamed in without the lock since the save read it, the save starts again
from that file. The same rules check a row in the file and a row typed into
the tab's forms.
"""
import contextlib
import copy
import fcntl
import hashlib
import itertools
import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import unicodedata

from app import config
from app.services import cost, moneroocean

logger = logging.getLogger(__name__)

ECONOMICS_FILE = config.DASHBOARD_DATA_DIR / "economics.json"

# How often an amount recurs, and how many of them make a month.
DAYS_PER_MONTH = 365 / 12
CADENCES = ("daily", "weekly", "monthly", "yearly")
INCOME_KINDS = ("manual", "moneroocean")
MAX_ROWS = 200
MAX_NAME = 60
MAX_NOTE = 120
MAX_AMOUNT_USD = 1_000_000
# The cost row the tab adds itself: what Hermes tracked in the sessions
# started in the last 30 days (the Cost card's month).
AI_USAGE_ROW_ID = "auto-ai-usage"
# Average hashrate window a pool source's income estimate uses.
ESTIMATE_HOURS = 24

# A row's id goes into the tab's addresses and element ids.
ROW_ID = re.compile(r"[a-z0-9-]{1,32}")
# A Monero address (as moneroocean.parse_wallet takes one). The pool's API
# puts the wallet in its paths, so one from the file is held to this too.
_BASE58 = "1-9A-HJ-NP-Za-km-z"
WALLET = re.compile(rf"[48][{_BASE58}]{{94}}|4[{_BASE58}]{{105}}")
# What a form or a hand-written row may write as an amount: 20, 20.50, $20,
# 1,200.00 (commas only between groups of three digits), with a sign so a
# negative one is told it is out of range rather than not a number.
_AMOUNT_TEXT = re.compile(r"(-?)\$?\s*(\d{1,3}(?:,\d{3})+(?:\.\d*)?|\d+(?:\.\d*)?|\.\d+)")

LISTS = ("costs", "income")
_ID_PREFIX = {"costs": "c-", "income": "i-"}
_ROW_LABEL = {"costs": "Cost", "income": "Income"}
_LIST_WORDS = {"costs": "costs", "income": "income sources"}
_PER = {"daily": "a day", "weekly": "a week", "monthly": "a month", "yearly": "a year"}
_TO_MONTHLY = {
    "daily": lambda amount: amount * DAYS_PER_MONTH,
    "weekly": lambda amount: amount * DAYS_PER_MONTH / 7,
    "monthly": lambda amount: amount,
    "yearly": lambda amount: amount / 12,
}

POOL_NAME = "Monero pool mining"
POOL_BASIS = f"{ESTIMATE_HOURS:g} h average hashrate"
AI_USAGE_NAME = "AI usage tracked by Hermes"
# The Cost card's own words for its month: Hermes keeps no dated usage, so
# the figure is all the usage of the sessions that started in the 30 days.
AI_USAGE_BASIS = cost.PERIOD_SESSIONS_LABEL["month"]
FORMULA = (
    f"Every amount is counted per month (daily × {DAYS_PER_MONTH:.2f}, weekly × {DAYS_PER_MONTH / 7:.2f}, "
    f"yearly ÷ 12), mining income is the {POOL_BASIS} × the pool's XMR per H/s per day × the XMR price "
    f"× {DAYS_PER_MONTH:.2f} days, and a year is 12 months."
)

# What a form shows when it can't save. Each is one sentence; a row in the
# file that breaks a rule is named in "problems" with the same words.
NAME_MISSING = "Enter a name."
NAME_TOO_LONG = f"Shorten the name to {MAX_NAME} characters or fewer."
NAME_CONTROL = "Take the line breaks, tabs and other control characters out of the name."
AMOUNT_NOT_DOLLARS = "Enter an amount in dollars, like 20 or 19.99."
AMOUNT_OUT_OF_RANGE = f"Enter an amount from 0 to {MAX_AMOUNT_USD:,} dollars."
CADENCE_UNKNOWN = "Set how often it recurs to daily, weekly, monthly or yearly."
NOTE_TOO_LONG = f"Shorten the note to {MAX_NOTE} characters or fewer."
NOTE_NOT_TEXT = "Write the note as text."
KIND_UNKNOWN = 'Set its kind to "manual" or "moneroocean".'
NOT_A_ROW = 'Write it as an object with a "name", an "amount_usd" and a "cadence".'
WALLET_UNKNOWN = "That isn't a Monero address or a MoneroOcean wallet link."
WALLET_LISTED = "That wallet is already listed."
WALLET_LISTED_ABOVE = "An earlier row lists the same wallet."
TOO_MANY = f"A list holds at most {MAX_ROWS} rows: remove one before adding another."
COST_GONE = "That cost isn't in the list any more."
INCOME_GONE = "That income source isn't in the list any more."
COST_CHANGED = "That cost changed since the page showed it, so nothing was changed: check the list and try again."
INCOME_CHANGED = ("That income source changed since the page showed it, so nothing was changed: check the list "
                  "and try again.")
BROKEN = "The ledger file economics.json can't be read: fix it or remove it first."
KEPT_CHANGING = "The ledger file economics.json kept changing while this was saved, so nothing changed: try again."

# (path, inode, mtime_ns, size) the file was last read at, and what load() made of it.
_loaded: tuple = (None, None)
# One read-modify-write at a time: two saves never undo each other. The
# thread lock queues this process's saves; the flock of the ledger's folder
# (_writing) queues other processes'.
_lock = threading.Lock()
# A save that finds the file renamed in under it starts again this often.
_ATTEMPTS = 5
# The flock's descriptor is opened through these, bound here: a test puts a
# stand-in for `os` in place to watch a save's rename.
_open_folder, _close_folder, _FOLDER_FLAGS = os.open, os.close, os.O_RDONLY


class EconomicsError(Exception):
    """A change that can't be made; str() is a plain sentence for the form."""


class RowChanged(EconomicsError):
    """An edit or a removal refused because the row now under its id isn't
    the one the page showed: the page should show the list again."""


def _ai_usage_month() -> tuple[float | None, list[str]]:
    """USD Hermes tracked in the sessions started in the last 30 days
    (cost.get_cost_summary("month")["total_cost_usd"]), or None when it can't
    be read, and the labels of the agents whose usage it leaves out: a mirror
    whose copy couldn't be read (its share is zeros with "available" False).
    A mirror read from a stale copy is counted: that copy is a real figure.
    The seam tests replace (tests/conftest.py `_no_ai_usage`)."""
    try:
        # Whatever goes wrong in the Cost card's reading of Hermes's usage
        # costs this one row its figure, never the ledger.
        summary = cost.get_cost_summary("month")
        value = float(summary["total_cost_usd"])
        missing = [str(share["label"]) for share in summary.get("agents") or [] if share.get("available") is False]
    except Exception as error:
        logger.info("Couldn't read Hermes's AI usage for the Economics tab: %s", error)
        return None, []
    return (value, missing) if math.isfinite(value) else (None, [])


# --- the rules a row is held to ------------------------------------------------

def _name(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        raise EconomicsError(NAME_MISSING)
    if len(text) > MAX_NAME:
        raise EconomicsError(NAME_TOO_LONG)
    if any(unicodedata.category(char) == "Cc" for char in text):
        raise EconomicsError(NAME_CONTROL)
    return text


def _pool_name(value) -> str:
    """A pool source's name: the default one when it has none."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return POOL_NAME
    return _name(value)


def _amount(value) -> float:
    """USD from a number or a form's text, kept to 4 decimals (income can be
    cents a day)."""
    if isinstance(value, str):
        match = _AMOUNT_TEXT.fullmatch(value.strip())
        if not match:
            raise EconomicsError(AMOUNT_NOT_DOLLARS)
        number = float(match[1] + match[2].replace(",", ""))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
    else:
        raise EconomicsError(AMOUNT_NOT_DOLLARS)
    if math.isnan(number):
        raise EconomicsError(AMOUNT_NOT_DOLLARS)
    if not 0 <= number <= MAX_AMOUNT_USD:
        raise EconomicsError(AMOUNT_OUT_OF_RANGE)
    # + 0.0 turns -0.0 (from "-0") into 0.0.
    return round(number, 4) + 0.0


def _cadence(value) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    if text not in CADENCES:
        raise EconomicsError(CADENCE_UNKNOWN)
    return text


def _note(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise EconomicsError(NOTE_NOT_TEXT)
    text = value.strip()
    if len(text) > MAX_NOTE:
        raise EconomicsError(NOTE_TOO_LONG)
    return text


def _kind(value) -> str:
    if value is None:
        return "manual"
    text = value.strip().lower() if isinstance(value, str) else ""
    if text not in INCOME_KINDS:
        raise EconomicsError(KIND_UNKNOWN)
    return text


def _wallet(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not WALLET.fullmatch(text):
        raise EconomicsError(WALLET_UNKNOWN)
    return text


def _cost_fields(row) -> dict:
    """A cost row's fields as the tab shows them. Raises EconomicsError."""
    if not isinstance(row, dict):
        raise EconomicsError(NOT_A_ROW)
    return {
        "name": _name(row.get("name")),
        "amount_usd": _amount(row.get("amount_usd")),
        "cadence": _cadence(row.get("cadence")),
        "note": _note(row.get("note")),
    }


def _income_fields(row) -> dict:
    """An income row's fields as the tab shows them. Raises EconomicsError."""
    if not isinstance(row, dict):
        raise EconomicsError(NOT_A_ROW)
    kind = _kind(row.get("kind"))
    if kind == "moneroocean":
        return {
            "kind": kind,
            "name": _pool_name(row.get("name")),
            "wallet": _wallet(row.get("wallet")),
            "note": _note(row.get("note")),
        }
    return {"kind": kind, **_cost_fields(row)}


def _fields(key: str, row) -> dict:
    return _cost_fields(row) if key == "costs" else _income_fields(row)


# --- ids --------------------------------------------------------------------------

def _row_ids(lists: dict) -> dict[tuple[str, int], str]:
    """Each object row's id, by (list, position). A row keeps its own when it
    is a usable one no row before it took (costs before income); any other
    row gets one made from its list, position and content, the same on every
    read of the same file, which a save through the tab then writes in."""
    ids, taken = {}, {AI_USAGE_ROW_ID}
    for key in LISTS:
        for index, row in enumerate(lists[key]):
            given = row.get("id") if isinstance(row, dict) else None
            if isinstance(given, str) and ROW_ID.fullmatch(given) and given not in taken:
                ids[key, index] = given
                taken.add(given)
    for key in LISTS:
        for index, row in enumerate(lists[key]):
            if isinstance(row, dict) and (key, index) not in ids:
                ids[key, index] = _derived_id(key, index, row, taken)
                taken.add(ids[key, index])
    return ids


def _derived_id(key: str, index: int, row: dict, taken: set[str]) -> str:
    seed = json.dumps([key, index, row], sort_keys=True)
    for attempt in itertools.count():
        digest = hashlib.sha256(f"{seed}#{attempt}".encode()).hexdigest()
        candidate = _ID_PREFIX[key] + digest[:8]
        if candidate not in taken:
            return candidate


def _new_id(key: str, taken: set[str]) -> str:
    while True:
        candidate = _ID_PREFIX[key] + secrets.token_hex(4)
        if candidate not in taken:
            return candidate


# --- reading ----------------------------------------------------------------------

def _shown_name(row) -> str:
    """A bad row's name as a problem sentence may quote it, or ''."""
    name = row.get("name") if isinstance(row, dict) else None
    if not isinstance(name, str):
        return ""
    text = "".join(char for char in name.strip() if unicodedata.category(char) != "Cc")
    return text if len(text) <= MAX_NAME else text[:MAX_NAME] + "…"


def _problem(key: str, index: int, row, error: EconomicsError) -> str:
    name = _shown_name(row)
    named = f' "{name}"' if name else ""
    reason = str(error)
    return f"{_ROW_LABEL[key]} row {index + 1}{named} in economics.json is left out: {reason[:1].lower()}{reason[1:]}"


def _ledger(data: dict) -> tuple[dict, dict[str, tuple[str, int]]]:
    """What load() shows of a ledger file's object, and where each row it
    shows is in it: {id: (list, position)}."""
    lists = {key: data.get(key, []) for key in LISTS}
    ids = _row_ids(lists)
    ledger, places, wallets = {"costs": [], "income": [], "problems": []}, {}, set()
    for key in LISTS:
        for index, row in enumerate(lists[key][:MAX_ROWS]):
            try:
                fields = _fields(key, row)
                if fields.get("wallet") in wallets:
                    raise EconomicsError(WALLET_LISTED_ABOVE)
            except EconomicsError as error:
                ledger["problems"].append(_problem(key, index, row, error))
                continue
            if "wallet" in fields:
                wallets.add(fields["wallet"])
            row_id = ids[key, index]
            ledger[key].append({"id": row_id, **fields})
            places[row_id] = (key, index)
        if len(lists[key]) > MAX_ROWS:
            ledger["problems"].append(
                f"The ledger file lists {len(lists[key])} {_LIST_WORDS[key]}: only the first {MAX_ROWS} are shown."
            )
    return ledger, places


def _read_file(path) -> tuple[dict | None, str]:
    """The file's object and '', (None, '') when there is no file, or None
    and why it can't be used."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, ""
    except UnicodeDecodeError:
        return None, "it isn't UTF-8 text"
    except OSError as error:
        return None, f"it can't be opened ({error.strerror or type(error).__name__})"
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        return None, f"it isn't JSON (line {error.lineno}, column {error.colno})"
    except (ValueError, RecursionError):
        return None, "it isn't JSON"
    if not isinstance(data, dict):
        return None, "it isn't a JSON object"
    for key in LISTS:
        if key in data and not isinstance(data[key], list):
            return None, f'its "{key}" isn\'t a list'
    return data, ""


def _empty(exists: bool) -> dict:
    return {"exists": exists, "broken": False, "costs": [], "income": [], "problems": []}


def _view(path) -> dict:
    data, why = _read_file(path)
    if why:
        logger.warning("%s can't be read because %s: the Economics tab shows no rows and saves nothing until it "
                       "is fixed or removed", path, why)
        return {**_empty(True), "broken": True, "problems": [
            f"The ledger file economics.json can't be read because {why}: fix it or remove it to save changes here.",
        ]}
    if data is None:
        return _empty(False)
    return {"exists": True, "broken": False, **_ledger(data)[0]}


def _file_key(path) -> tuple | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    # The inode too: a save replaces the file, which a size and an mtime
    # taken within one clock tick might not tell apart.
    return (str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size)


def load() -> dict:
    """The ledger as it is on disk:

        {
          "exists": bool,       # the file is there
          "broken": bool,       # there, but not readable as the format above: writes are refused
          "costs":  [{"id", "name", "amount_usd", "cadence", "note"}],
          "income": [{"id", "kind", "name", "note",
                      "amount_usd", "cadence",    # kind "manual"
                      "wallet"}],                 # kind "moneroocean"
          "problems": [str],    # plain sentences: rows left out, a broken file
        }

    Every row has a unique "id" matching [a-z0-9-]{1,32}, safe in a URL; a
    row written by hand without one gets a stable id from its content."""
    global _loaded
    path = ECONOMICS_FILE
    key = _file_key(path)
    if key is None:
        return _view(path)
    loaded = _loaded
    if loaded[0] != key:
        loaded = _loaded = (key, _view(path))
    # A copy: a caller that changes what it was given changes nothing here.
    return copy.deepcopy(loaded[1])


def monthly_usd(amount_usd: float, cadence: str) -> float:
    """`amount_usd` every `cadence`, as USD per month (DAYS_PER_MONTH days)."""
    if cadence not in _TO_MONTHLY:
        raise EconomicsError(CADENCE_UNKNOWN)
    return float(_TO_MONTHLY[cadence](amount_usd))


# --- writing ----------------------------------------------------------------------

def _on_disk() -> dict:
    """The file's object as it is now, read past load()'s copy so a hand edit
    made a moment ago is kept; a new ledger when there is no file. Raises
    EconomicsError for a file that can't be read: it is never overwritten."""
    data, why = _read_file(ECONOMICS_FILE)
    if why:
        raise EconomicsError(BROKEN)
    if data is None:
        return {"version": 1, "costs": [], "income": []}
    data.setdefault("version", 1)
    for key in LISTS:
        data.setdefault(key, [])
    return data


@contextlib.contextmanager
def _writing():
    """Hold the ledger for one read-modify-write: _lock against this
    process's other saves, then an flock of the folder economics.json is in
    against other processes, which deploy/ECONOMICS.md tells an agent to take
    too. A folder can be flocked, so no lock file sits beside the ledger."""
    with _lock:
        folder = ECONOMICS_FILE.parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
            handle = _open_folder(folder, _FOLDER_FLAGS)
        except OSError as error:
            logger.warning("Couldn't lock %s: %s", folder, error)
            raise EconomicsError(
                f"The ledger file couldn't be saved ({error.strerror or type(error).__name__}), so nothing changed."
            ) from error
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            _close_folder(handle)  # closing the descriptor lets go of the flock


def _change(apply):
    """`apply(data)` made to the ledger as it is on disk, and saved: its
    answer. `apply` changes `data` in place and returns (answer, whether to
    save). A file renamed in without the lock after the read is caught by
    the check just before the save's own rename: the change is made again on
    that file, so neither side's row is lost. One renamed in between that
    check and the rename, an instant, is overwritten: only the lock rules
    that out."""
    with _writing():
        for _ in range(_ATTEMPTS):
            seen = _file_key(ECONOMICS_FILE)
            data = _on_disk()
            answer, changed = apply(data)
            if not changed or _save(data, seen):
                return answer
    logger.warning("%s kept changing during a save: gave up after %d attempts", ECONOMICS_FILE, _ATTEMPTS)
    raise EconomicsError(KEPT_CHANGING)


def _save(data: dict, seen: tuple | None) -> bool:
    """The whole ledger, through a temp file in the same folder and
    os.replace: a reader finds the old file or the new one, never part of
    one. Readable by this user only (mkstemp's 0600), two-space indented.
    False, and nothing written, when the file is no longer the one read
    (`seen`, its _file_key then)."""
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        payload = text.encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate written by hand as \ud800 has no UTF-8: kept escaped.
        payload = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    path = ECONOMICS_FILE
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        with os.fdopen(handle, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
        if _file_key(path) != seen:
            return False
        os.replace(temp, path)
        temp = None
    except OSError as error:
        logger.warning("Couldn't save %s: %s", path, error)
        raise EconomicsError(
            f"The ledger file couldn't be saved ({error.strerror or type(error).__name__}), so nothing changed."
        ) from error
    finally:
        if temp is not None:
            with contextlib.suppress(OSError):
                os.unlink(temp)
    return True


def _add(key: str, fields: dict, check=None) -> dict:
    """Append a row of already checked fields under a new id; `check(data)`
    may refuse it against the file as it is now."""
    def apply(data: dict):
        if len(data[key]) >= MAX_ROWS:
            raise EconomicsError(TOO_MANY)
        if check is not None:
            check(data)
        _shown_places(data)
        row = {"id": _new_id(key, set(_row_ids(data).values()) | {AI_USAGE_ROW_ID}), **fields}
        data[key].append(row)
        return dict(row), True

    return _change(apply)


def _shown_places(data: dict) -> dict[str, tuple[str, int]]:
    """Where each row the tab shows is in the file, {id: (list, position)},
    with its id written into every shown row whose own id an earlier row has
    too. Shown under a made-up id, such a row took its own back as soon as
    the earlier one went, and a page still showing the earlier one then
    edited or removed it; written in, an id stays with its row. A row with no
    id, or one the rules don't allow, is left as it is."""
    places = _ledger(data)[1]
    for row_id, (key, index) in places.items():
        row = data[key][index]
        given = row.get("id")
        if given != row_id and isinstance(given, str) and ROW_ID.fullmatch(given) and given != AI_USAGE_ROW_ID:
            data[key][index] = {"id": row_id, **{name: value for name, value in row.items() if name != "id"}}
    return places


def _keep_ids_below(data: dict, key: str, index: int, places: dict[str, tuple[str, int]]) -> None:
    """Write the id each row below `index` is shown under into it, when it
    has none: made from its place in the list, it would change as the row at
    `index` goes, and a page that still shows the old one would miss the row,
    or take another one like it for the one removed."""
    for row_id, (listed, place) in places.items():
        row = data[listed][place]
        if listed == key and place > index and row.get("id") in (None, ""):
            data[key][place] = {"id": row_id, **{name: value for name, value in row.items() if name != "id"}}


def _check_shown(key: str, row, shown: dict | None) -> None:
    """Refuse (RowChanged) when the row isn't what the page showed: every
    field the tab shows of it is in `shown`, the form's copy, as it is now.
    No copy (None) is a form from before forms sent one: not checked."""
    if shown is None:
        return
    fields = _fields(key, row)
    if not isinstance(shown, dict) or any(shown.get(name) != value for name, value in fields.items()):
        raise RowChanged(COST_CHANGED if key == "costs" else INCOME_CHANGED)


def _update(key: str, row_id: str, change, shown: dict | None = None) -> dict:
    """Give the row the tab shows as `row_id` the fields `change(row)`
    returns for it, keeping every field of its own the tab doesn't know, and
    write its id in when it had none. `shown`: the row as the page showed
    it (_check_shown)."""
    def apply(data: dict):
        place = _shown_places(data).get(row_id)
        if place is None or place[0] != key:
            raise EconomicsError(COST_GONE if key == "costs" else INCOME_GONE)
        old = data[key][place[1]]
        _check_shown(key, old, shown)
        row = {"id": row_id, **{name: value for name, value in old.items() if name != "id"}, **change(old)}
        data[key][place[1]] = row
        return {"id": row_id, **_fields(key, row)}, True

    return _change(apply)


def _remove(key: str, row_id: str, shown: dict | None = None) -> None:
    def apply(data: dict):
        places = _shown_places(data)
        place = places.get(row_id)
        if place is None or place[0] != key:
            return None, False
        _check_shown(key, data[key][place[1]], shown)
        _keep_ids_below(data, key, place[1], places)
        del data[key][place[1]]
        return None, True

    _change(apply)


def add_cost(name: str, amount_usd, cadence: str, note: str = "") -> dict:
    """Add a cost row and return it. Raises EconomicsError (bad input, too
    many rows, a broken file)."""
    fields = _cost_fields({"name": name, "amount_usd": amount_usd, "cadence": cadence, "note": note})
    return _add("costs", fields)


def update_cost(row_id: str, name: str, amount_usd, cadence: str, note: str = "",
                shown: dict | None = None) -> dict:
    """Replace a cost row's fields and return it. Raises EconomicsError,
    also when the row is gone, and RowChanged when `shown` (the row's
    fields as the page showed them) isn't the row now under that id."""
    fields = {"name": name, "amount_usd": amount_usd, "cadence": cadence, "note": note}
    return _update("costs", row_id, lambda old: _cost_fields(fields), shown)


def remove_cost(row_id: str, shown: dict | None = None) -> None:
    """Remove a cost row; one already gone is not an error. RowChanged when
    `shown` isn't the row now under that id: nothing is removed."""
    _remove("costs", row_id, shown)


def add_income(name: str, amount_usd, cadence: str, note: str = "") -> dict:
    """Add a hand-entered income row (kind "manual") and return it."""
    fields = _cost_fields({"name": name, "amount_usd": amount_usd, "cadence": cadence, "note": note})
    return _add("income", {"kind": "manual", **fields})


def add_pool_income(wallet_text: str, name: str = "") -> dict:
    """Add a MoneroOcean pool source (kind "moneroocean") and return it.
    `wallet_text` is an address or a moneroocean.stream wallet link
    (moneroocean.parse_wallet). A wallet already listed is an EconomicsError."""
    wallet = moneroocean.parse_wallet(wallet_text) if isinstance(wallet_text, str) else None
    if not isinstance(wallet, str) or not WALLET.fullmatch(wallet):
        raise EconomicsError(WALLET_UNKNOWN)
    fields = {"kind": "moneroocean", "name": _pool_name(name), "wallet": wallet, "note": ""}

    def not_listed(data: dict) -> None:
        # Any row naming it, a bad one too: fixed later, it would count twice.
        if any(isinstance(row, dict) and isinstance(row.get("wallet"), str) and row["wallet"].strip() == wallet
               for row in data["income"]):
            raise EconomicsError(WALLET_LISTED)

    return _add("income", fields, not_listed)


def update_income(row_id: str, name: str, amount_usd=None, cadence: str = "", note: str = "",
                  shown: dict | None = None) -> dict:
    """Replace an income row's fields and return it. A pool source takes the
    name and note only; its wallet is changed by removing it and adding
    another. `shown` as in update_cost."""
    def change(old: dict) -> dict:
        if _kind(old.get("kind")) == "moneroocean":
            return {"name": _pool_name(name), "note": _note(note)}
        return _cost_fields({"name": name, "amount_usd": amount_usd, "cadence": cadence, "note": note})

    return _update("income", row_id, change, shown)


def remove_income(row_id: str, shown: dict | None = None) -> None:
    """Remove an income row; one already gone is not an error. `shown` as
    in remove_cost."""
    _remove("income", row_id, shown)


def pool_sources() -> list[dict]:
    """The income rows of kind "moneroocean", in file order."""
    return [row for row in load()["income"] if row.get("kind") == "moneroocean"]


def find_pool_source(row_id: str) -> dict | None:
    """The pool source with this id, or None."""
    return next((row for row in pool_sources() if row["id"] == row_id), None)


# --- the balance ------------------------------------------------------------------

def _number(value) -> float | None:
    """A finite number, or None: what another module hands back is never
    taken on trust as a figure."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _money(amount: float) -> str:
    """$20, $1.50, $1,200, $0.0125: as many decimals as the amount has, up to 4."""
    if amount == int(amount):
        return f"${amount:,.0f}"
    if round(amount, 2) == amount:
        return f"${amount:,.2f}"
    return f"${amount:,.4f}".rstrip("0")


def _cost_row(row: dict) -> dict:
    return {
        "id": row["id"], "name": row["name"], "note": row["note"], "auto": False,
        "amount_usd": row["amount_usd"], "cadence": row["cadence"],
        "monthly_usd": monthly_usd(row["amount_usd"], row["cadence"]), "available": True,
    }


def _ai_usage_row() -> dict:
    """The automatic cost row. With a figure that leaves an agent's usage
    out, it is "partial" and "missing" names whose: zero from agents that
    were all read is a real zero."""
    usage, missing = _ai_usage_month()
    usage = _number(usage)
    missing = missing if usage is not None else []
    return {
        "id": AI_USAGE_ROW_ID, "name": AI_USAGE_NAME, "auto": True, "basis": AI_USAGE_BASIS,
        "monthly_usd": usage, "available": usage is not None, "partial": bool(missing), "missing": missing,
    }


def _estimate(wallet: str) -> dict:
    """The pool's estimate for `wallet`, or {} without one: a pool that can't
    be reached costs its row the figure, never the page."""
    try:
        estimate = moneroocean.get_mining_estimate(wallet, ESTIMATE_HOURS)
    except Exception as error:
        logger.warning("Couldn't estimate MoneroOcean income for the Economics tab: %s", error)
        return {}
    return estimate if isinstance(estimate, dict) else {}


def _income_row(row: dict) -> dict:
    if row["kind"] == "moneroocean":
        estimate = _estimate(row["wallet"])
        usd_day, xmr_day = _number(estimate.get("usd_day")), _number(estimate.get("xmr_day"))
        return {
            "id": row["id"], "kind": "moneroocean", "name": row["name"], "note": row["note"],
            "wallet": row["wallet"],
            "monthly_usd": None if usd_day is None else usd_day * DAYS_PER_MONTH,
            "xmr_month": None if xmr_day is None else xmr_day * DAYS_PER_MONTH,
            "available": usd_day is not None,
            "stale": estimate.get("stale") is True,
            "basis": POOL_BASIS,
        }
    return {
        "id": row["id"], "kind": "manual", "name": row["name"], "note": row["note"],
        "amount_usd": row["amount_usd"], "cadence": row["cadence"],
        "monthly_usd": monthly_usd(row["amount_usd"], row["cadence"]),
        "available": True, "stale": False,
        "basis": f"{_money(row['amount_usd'])} {_PER[row['cadence']]}",
    }


def _totals(rows: list[dict]) -> dict:
    """The rows and what they add up to; a row without a figure is left out
    and marks the total partial, and so does a row whose figure is itself
    partial (it leaves something out)."""
    monthly = sum((row["monthly_usd"] for row in rows if row["available"]), 0.0)
    return {
        "rows": rows, "monthly_usd": monthly, "yearly_usd": monthly * 12,
        "partial": not all(row["available"] and not row.get("partial") for row in rows),
    }


def get_balance() -> dict:
    """Costs, income and what is left, per month and per year:

        {
          "exists": bool, "broken": bool, "problems": [str],
          "costs": {
            "rows": [   # the file's rows in order, then the automatic one
              {"id", "name", "note", "auto": False, "amount_usd", "cadence",
               "monthly_usd": float, "available": True},
              {"id": AI_USAGE_ROW_ID, "name": "AI usage tracked by Hermes", "auto": True,
               "basis": "sessions started in the last 30 days",
               "monthly_usd": float | None, "available": bool,
               "partial": bool,     # True: the figure leaves out the agents in "missing"
               "missing": [str]},   # labels of agents whose usage couldn't be read
            ],
            "monthly_usd": float, "yearly_usd": float,
            "partial": bool,    # a row had no figure and is left out of the totals,
                                # or a row's figure is partial
          },
          "income": {
            "rows": [
              {"id", "kind": "manual", "name", "note", "amount_usd", "cadence",
               "monthly_usd": float, "available": True, "stale": False, "basis": str},
              {"id", "kind": "moneroocean", "name", "note", "wallet",
               "monthly_usd": float | None,    # usd_day x DAYS_PER_MONTH
               "xmr_month": float | None,
               "available": bool,              # False: no estimate (pool or price unreachable)
               "stale": bool, "basis": str},   # e.g. "24 h average hashrate"
            ],
            "monthly_usd": float, "yearly_usd": float, "partial": bool,
          },
          "net": {"monthly_usd": float, "yearly_usd": float,
                  "partial": bool},   # costs or income is partial
          "formula": str,       # one plain sentence saying how the figures are made
        }

    A year is twelve of the monthly figures. A pool source's estimate comes
    from moneroocean.get_mining_estimate(wallet, ESTIMATE_HOURS)."""
    ledger = load()
    costs = _totals([*(_cost_row(row) for row in ledger["costs"]), _ai_usage_row()])
    income = _totals([_income_row(row) for row in ledger["income"]])
    net = income["monthly_usd"] - costs["monthly_usd"]
    return {
        "exists": ledger["exists"], "broken": ledger["broken"], "problems": ledger["problems"],
        "costs": costs, "income": income,
        "net": {"monthly_usd": net, "yearly_usd": net * 12, "partial": costs["partial"] or income["partial"]},
        "formula": FORMULA,
    }
