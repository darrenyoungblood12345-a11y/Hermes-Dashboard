"""MoneroOcean pool data for one wallet: hashrate, devices, pending and paid XMR.

Source: https://api.moneroocean.stream (keyless JSON; see crypto.py for the
fetch pattern). Every call goes through `_get_json`, the one seam tests
replace (tests/conftest.py `_no_moneroocean` fails a test that reaches the
pool). Paths used, with `<w>` the wallet address:

- `miner/<w>/stats`: hash (raw H/s), hash2 (pay H/s), amtDue, amtPaid,
  txnCount; amounts are atomic units, `ATOMIC_PER_XMR` to one XMR.
- `miner/<w>/stats/allWorkers`: per device, keyed by name, plus "global"
  (lts = last share, epoch seconds; hash, hash2, validShares, invalidShares).
- `miner/<w>/chart/hashrate/allWorkers`: per device and "global", about 72 h
  of `{ts (epoch ms), hs (raw), hs2 (pay)}`, newest first.
- `miner/<w>/payments`: `{ts (epoch s), amount (atomic), txnHash}`, newest first.
- `user/<w>`: payout_threshold (atomic).
- `pool/stats`: pool_statistics.price.usd, .activePort and
  .coinProfit[<port>] (XMR per H/s per day).

Values are never invented: a part that can't be fetched is None (or empty)
and named in "errors"; while the pool can't be reached the last good answer
comes back marked stale; None only when there never was one.

A wallet the pool has never seen answers 200 with false in place of numbers:
that is a good answer of zeros, so figures are coerced to 0 rather than the
call counted as failed. An answer of the wrong shape (a list where a dict is
due, the pool's {"error": "..."}) is a failure of that call. Each call is
cached on its own (app.cache.ttl_cache), so a slow-moving figure like the
price isn't fetched every minute with the hashrate, and a failure is kept
only FAILURE_RETRY_SECONDS.
"""
import itertools
import math
import re
import threading
import time

import httpx

from app.cache import ttl_cache
from app.services import hashrate_chart

API_BASE = "https://api.moneroocean.stream"
ATOMIC_PER_XMR = 1e12
# A device whose last share is older than this is shown as offline.
ONLINE_SECONDS = 15 * 60
# How long a good answer is kept, and a failed one before the next try.
STATS_TTL_SECONDS = 60
PRICE_TTL_SECONDS = 300
FAILURE_RETRY_SECONDS = 30
# The newest payments a snapshot lists.
PAYMENTS_SHOWN = 10

# Monero's base58 alphabet: no 0, O, I or l.
_BASE58 = "1-9A-HJ-NP-Za-km-z"
# A standard address or subaddress (95 characters, 4 or 8), or an integrated
# address (106, 4). Shape only: no checksum.
_ADDRESS = re.compile(rf"(?:[48][{_BASE58}]{{94}}|4[{_BASE58}]{{105}})")
# The address in a pool dashboard link, up to the next path or query mark.
_WALLET_LINK = re.compile(r"moneroocean\.stream/#/wallet/([^/?#&\s]+)")

NO_DEVICES = "The pool's device list could not be read, so no devices are shown."
NO_PAYMENTS = "The pool's payment history could not be read, so no payments are shown."
NO_THRESHOLD = "The pool's payout threshold could not be read, so progress to the next payout is unavailable."
NO_RATES = ("The pool's price and earnings rate could not be read, so dollar figures "
            "and estimates are unavailable.")
NO_PRICE = "The pool's price could not be read, so dollar figures are unavailable."
NO_RATE = "The pool's earnings rate could not be read, so estimates are unavailable."
NO_STATS = ("The pool's current figures for this wallet could not be read, so its devices "
            "and its pending and paid amounts are unavailable.")
NO_HISTORY = "The pool's hashrate history could not be read, so no chart is shown."
# The pool's own figures: XMR's price, and its XMR per H/s per day.
RATE_KEYS = ("xmr_usd", "xmr_per_hs_day")


def _get_json(path: str):
    """GET `API_BASE/path` as parsed JSON; raises when the pool can't be
    reached or answers with something that isn't JSON."""
    response = httpx.get(f"{API_BASE}/{path}", timeout=5)
    response.raise_for_status()
    return response.json()


def _answer(path: str, shape: type):
    """The pool's answer at `path` if it is a `shape` (dict or list) and not
    the pool's error; None for anything else, a failed request included."""
    try:
        # Looked up on the module each call: tests replace _get_json.
        data = _get_json(path)
    except Exception:
        return None
    if not isinstance(data, shape):
        return None
    # A device named "error" would map to a dict (or a list of points); the
    # pool's own error is a bare message.
    if isinstance(data, dict) and "error" in data and not isinstance(data["error"], (dict, list)):
        return None
    return data


def _is_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an integer too big for a float
        return False


def _number(value) -> float:
    """`value` as a float, or 0 for false, None, a string or nothing: the pool
    sends false in place of numbers for a wallet it has never seen."""
    return float(value) if _is_number(value) else 0.0


def _positive(value) -> float | None:
    """`value` as a float when it is a number above 0, else None."""
    number = _number(value)
    return number if number > 0 else None


def _is_address(wallet) -> bool:
    return isinstance(wallet, str) and _ADDRESS.fullmatch(wallet) is not None


def parse_wallet(text: str) -> str | None:
    """The Monero address in `text`, or None. `text` is a bare address or a
    moneroocean.stream wallet link (…/#/wallet/<address>/overview?…).
    An address is 95 characters starting with 4 or 8, or 106 starting with 4,
    in Monero's base58 alphabet."""
    if not isinstance(text, str):
        return None
    text = text.strip()
    if _is_address(text):
        return text
    link = _WALLET_LINK.search(text)
    if link and _is_address(link.group(1)):
        return link.group(1)
    return None


@ttl_cache(STATS_TTL_SECONDS, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_stats(wallet: str) -> dict | None:
    data = _answer(f"miner/{wallet}/stats", dict)
    if data is None:
        return None
    return {
        "hashrate": _number(data.get("hash2")),
        "raw_hashrate": _number(data.get("hash")),
        "pending_xmr": _number(data.get("amtDue")) / ATOMIC_PER_XMR,
        "paid_xmr": _number(data.get("amtPaid")) / ATOMIC_PER_XMR,
        "payment_count": int(_number(data.get("txnCount"))),
        "fetched_at": time.time(),
    }


def _worker(name: str, info: dict) -> dict:
    return {
        "name": name,
        "hashrate": _number(info.get("hash2")),
        "raw_hashrate": _number(info.get("hash")),
        "last_share_at": _positive(info.get("lts")),
        "valid_shares": int(_number(info.get("validShares"))),
        "invalid_shares": int(_number(info.get("invalidShares"))),
    }


@ttl_cache(STATS_TTL_SECONDS, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_workers(wallet: str) -> list | None:
    """The wallet's devices, fastest first, without "online" (that depends
    on the clock when they are shown, not when they were fetched)."""
    data = _answer(f"miner/{wallet}/stats/allWorkers", dict)
    if data is None:
        return None
    workers = [_worker(name, info) for name, info in data.items()
               if name != "global" and isinstance(info, dict)]
    return sorted(workers, key=lambda worker: (-worker["hashrate"], worker["name"]))


def _payment(entry) -> dict | None:
    """One payment, or None for an entry with no time to show it at."""
    if not isinstance(entry, dict):
        return None
    at = _positive(entry.get("ts"))
    if at is None:
        return None
    tx = entry.get("txnHash")
    return {"at": at, "xmr": _number(entry.get("amount")) / ATOMIC_PER_XMR,
            "tx": tx if isinstance(tx, str) else ""}


@ttl_cache(PRICE_TTL_SECONDS, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_payments(wallet: str) -> list | None:
    data = _answer(f"miner/{wallet}/payments?page=0&limit={PAYMENTS_SHOWN}", list)
    if data is None:
        return None
    payments = [payment for payment in map(_payment, data) if payment is not None]
    return sorted(payments, key=lambda payment: payment["at"], reverse=True)[:PAYMENTS_SHOWN]


@ttl_cache(PRICE_TTL_SECONDS, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_threshold(wallet: str) -> float | None:
    """The wallet's payout threshold in XMR. A missing or zero one counts as
    unread: a threshold of 0 would be a figure the pool never gave."""
    data = _answer(f"user/{wallet}", dict)
    threshold = _positive(data.get("payout_threshold")) if data is not None else None
    return threshold / ATOMIC_PER_XMR if threshold is not None else None


@ttl_cache(PRICE_TTL_SECONDS, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_rates() -> dict | None:
    """XMR's dollar price and the pool's XMR per H/s per day for the coin it
    mines now, each None when the answer lacks it; None when it has neither.
    A rate of 0 counts as missing: the pool reports one while it recomputes.

    Two wallets' polls can ask at once, and the one that asked first be
    answered last: a figure the other has read meanwhile stays, in the last
    good rates and in what is returned here, which is cached for everyone."""
    asked = next(_rates_asked)
    data = _answer("pool/stats", dict)
    stats = data.get("pool_statistics") if data is not None else None
    rates = _rates_in(stats) if isinstance(stats, dict) else dict.fromkeys(RATE_KEYS)
    with _rates_lock:
        for key, value in rates.items():
            if _rates_asked_at.get(key, 0) > asked:
                rates[key] = _last_good_rates[key]
            elif value is not None:
                _last_good_rates[key], _rates_asked_at[key] = value, asked
    return rates if any(value is not None for value in rates.values()) else None


def _rates_in(stats: dict) -> dict:
    """The two figures of RATE_KEYS in the pool's statistics."""
    price, profit, port = stats.get("price"), stats.get("coinProfit"), stats.get("activePort")
    return {
        "xmr_usd": _positive(price.get("usd")) if isinstance(price, dict) else None,
        "xmr_per_hs_day": (_positive(profit.get(str(int(port))))
                           if isinstance(profit, dict) and _is_number(port) else None),
    }


def _rates_errors(rates: dict | None) -> list[str]:
    if rates is None:
        return [NO_RATES]
    return [sentence for key, sentence in (("xmr_usd", NO_PRICE), ("xmr_per_hs_day", NO_RATE))
            if rates[key] is None]


def _live_snapshot(wallet: str) -> dict | None:
    """The snapshot from live (or freshly cached) answers, without each
    device's "online"; None when the stats call fails."""
    stats = _fetch_stats(wallet)
    if stats is None:
        return None
    workers = _fetch_workers(wallet)
    payments = _fetch_payments(wallet)
    threshold = _fetch_threshold(wallet)
    rates = _fetch_rates()
    errors = [sentence for failed, sentence in (
        (workers is None, NO_DEVICES),
        (payments is None, NO_PAYMENTS),
        (threshold is None, NO_THRESHOLD),
    ) if failed] + _rates_errors(rates)
    return {
        "hashrate": stats["hashrate"],
        "raw_hashrate": stats["raw_hashrate"],
        "workers": workers or [],
        "pending_xmr": stats["pending_xmr"],
        "paid_xmr": stats["paid_xmr"],
        "payment_count": stats["payment_count"],
        "payout_threshold_xmr": threshold,
        "payments": payments or [],
        "xmr_usd": rates["xmr_usd"] if rates else None,
        "xmr_per_hs_day": rates["xmr_per_hs_day"] if rates else None,
        "fetched_at": stats["fetched_at"],
        "stale": False,
        "errors": errors,
    }


def _or_last_good(store: dict, key, live: dict | None) -> dict | None:
    """`live`, kept in `store` as the last good answer for `key`. While live
    calls fail (None), the last good answer comes back with "stale": True;
    None if there never was one (crypto.py's rule)."""
    if live is not None:
        store[key] = live
        return live
    last_good = store.get(key)
    return {**last_good, "stale": True} if last_good else None


def _with_last_rates(snapshot: dict) -> dict:
    """The last good `snapshot` with the pool's price and earnings rate as
    last read, each on its own. They are the pool's figures, not the
    wallet's: they may answer while the wallet's stats fail, and may have
    failed when those last answered."""
    if not _last_good_rates:
        return snapshot
    rates = {key: _last_good_rates.get(key) for key in RATE_KEYS}
    errors = [error for error in snapshot["errors"] if error not in (NO_RATES, NO_PRICE, NO_RATE)]
    return {**snapshot, **rates, "errors": errors + _rates_errors(rates)}


def _online(last_share_at: float | None, now: float) -> bool:
    return last_share_at is not None and now - last_share_at <= ONLINE_SECONDS


def _as_shown(snapshot: dict, now: float) -> dict:
    """`snapshot` with each device online or not as of `now`, in lists of its
    own, so nothing a caller changes reaches the cache."""
    return {
        **snapshot,
        "workers": [{**worker, "online": _online(worker["last_share_at"], now)}
                    for worker in snapshot["workers"]],
        "payments": [dict(payment) for payment in snapshot["payments"]],
        "errors": list(snapshot["errors"]),
    }


# The last good snapshot and history per wallet, for while the pool is down.
_last_good_snapshots: dict[str, dict] = {}
_last_good_histories: dict[str, dict] = {}
# The pool's price and earnings rate as last read. Not kept in the snapshots:
# a poll that put them into the one it had read, after waiting for the pool,
# undid a newer snapshot another poll had stored meanwhile.
_last_good_rates: dict[str, float] = {}
# Which request to the pool each of them is from, by the order they were asked
# in. Both change together, under the lock.
_rates_asked_at: dict[str, int] = {}
_rates_asked = itertools.count(1)
_rates_lock = threading.Lock()


def get_pool_snapshot(wallet: str) -> dict | None:
    """What the pool says about `wallet` now:

        {
          "hashrate": float,        # pay hashrate now, H/s (hash2)
          "raw_hashrate": float,    # raw hashrate now, H/s (hash)
          "workers": [              # devices, highest pay hashrate first; no "global"
            {"name": str, "hashrate": float, "raw_hashrate": float,
             "last_share_at": float | None,   # epoch seconds
             "online": bool,                  # a share within ONLINE_SECONDS
             "valid_shares": int, "invalid_shares": int},
          ],
          "pending_xmr": float,     # amtDue
          "paid_xmr": float,        # amtPaid
          "payment_count": int,     # txnCount
          "payout_threshold_xmr": float | None,
          "payments": [{"at": float, "xmr": float, "tx": str}],  # newest first, at most 10
          "xmr_usd": float | None,
          "xmr_per_hs_day": float | None,   # the pool's own earnings rate
          "fetched_at": float,      # time.time() of the stats call
          "stale": bool,            # the live call failed: this is the last good answer
          "errors": [str],          # plain sentences naming what is missing
        }

    None when the stats call fails and there is no earlier answer. The other
    calls failing only empties their own fields, and while the stats fail the
    earlier answer has the pool's price and rate of now (_with_last_rates).
    Has `.cache_clear()`."""
    # Not an address: nothing to ask, and nothing of the text reaches a URL.
    if not _is_address(wallet):
        return None
    live = _live_snapshot(wallet)
    if live is None and wallet in _last_good_snapshots:
        # Asked before the last good answer is read: another poll may store
        # a newer one while this one waits.
        _fetch_rates()
    snapshot = _or_last_good(_last_good_snapshots, wallet, live)
    if live is None and snapshot:
        snapshot = _with_last_rates(snapshot)
    return _as_shown(snapshot, time.time()) if snapshot else None


def _clear_snapshots() -> None:
    for fetch in (_fetch_stats, _fetch_workers, _fetch_payments, _fetch_threshold, _fetch_rates):
        fetch.cache_clear()
    _last_good_snapshots.clear()
    with _rates_lock:
        _last_good_rates.clear()
        _rates_asked_at.clear()


get_pool_snapshot.cache_clear = _clear_snapshots


def _point(point) -> list[float] | None:
    """`[ts_ms, pay H/s]`, or None for a point without both."""
    if not isinstance(point, dict):
        return None
    ts, hs = point.get("ts"), point.get("hs2")
    if not (_is_number(ts) and ts > 0 and _is_number(hs) and hs >= 0):
        return None
    return [float(ts), float(hs)]


def _series(points) -> list[list[float]]:
    """A chart series oldest first, malformed points left out."""
    if not isinstance(points, list):
        return []
    return sorted(point for point in map(_point, points) if point is not None)


@ttl_cache(STATS_TTL_SECONDS, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_history(wallet: str) -> dict | None:
    data = _answer(f"miner/{wallet}/chart/hashrate/allWorkers", dict)
    if data is None:
        return None
    points = data.get("global")
    total = _series(points)
    workers = {name: _series(points) for name, points in data.items()
               if name != "global" and isinstance(points, list)}
    # Not an answer to put in place of the last good one: devices with points
    # and none of the wallet's own, a wallet's series with no point that
    # reads, or nothing at all after a history with points. An empty series,
    # or nothing at all before one, is a wallet with no history yet.
    had_points = bool((_last_good_histories.get(wallet) or {}).get("total"))
    if not total and (any(workers.values()) or (points != [] if data else had_points)):
        return None
    return {
        "total": total,
        "workers": workers,
        "fetched_at": time.time(),
        "stale": False,
    }


def get_hashrate_history(wallet: str) -> dict | None:
    """The pool's hashrate history for `wallet` (about 72 hours):

        {
          "total": [[ts_ms, hs], ...],             # pay hashrate, oldest first
          "workers": {name: [[ts_ms, hs], ...]},   # the same per device; no "global"
          "fetched_at": float,
          "stale": bool,
        }

    None when it can't be fetched and there is no earlier answer. Has
    `.cache_clear()`."""
    if not _is_address(wallet):
        return None
    return _or_last_good(_last_good_histories, wallet, _fetch_history(wallet))


def _clear_histories() -> None:
    _fetch_history.cache_clear()
    _last_good_histories.clear()


get_hashrate_history.cache_clear = _clear_histories


def _window(history: dict | None, hours: float, now: float | None = None) -> tuple[float, float] | None:
    """(average H/s, share of the window covered) of `history["total"]` over
    the last `hours` (up to `now`, epoch seconds; default the present), or
    None when no point covers any of it.

    The average is over the whole window, weighted by time: each point stands
    for the time until the next one, but for at most the chart's GAP_SECONDS
    (two points further apart the chart doesn't join: the miner was off), and
    a point from before the window carries into it the same way. Time no
    point covers counts as 0 H/s, so a miner seen for 2 hours of 24 earns a
    twelfth of a day at its rate, never a whole day."""
    if not isinstance(history, dict) or hours <= 0:
        return None
    now = time.time() if now is None else now
    start, end = now - hours * 3600, now
    # Looked up at each call: the chart's rule is the one definition of a gap.
    gap = hashrate_chart.GAP_SECONDS
    points = sorted((ts / 1000, hs) for ts, hs in history.get("total") or [] if ts / 1000 <= end)
    nexts = [at for at, _ in points[1:]] + [end]
    spans = [(hs, max(0.0, min(following, at + gap) - max(at, start)))
             for (at, hs), following in zip(points, nexts)]
    covered = sum(seconds for _, seconds in spans)
    if covered <= 0:
        return None
    window = end - start
    return sum(hs * seconds for hs, seconds in spans) / window, covered / window


def average_hashrate(history: dict | None, hours: float, now: float | None = None) -> float | None:
    """The time-weighted average of `history["total"]` over the whole of the
    last `hours` (up to `now`, epoch seconds; default the present), time no
    point covers counting as 0 (`_window`); None when no point covers any
    of it."""
    window = _window(history, hours, now)
    return window[0] if window else None


def get_mining_estimate(wallet: str, hours: float = 24) -> dict | None:
    """What `wallet` earns at its average hashrate over the last `hours`:

        {
          "hashrate": float,        # that average, H/s, over the whole window
          "hours": float,
          "coverage": float,        # 0 to 1: the share of the window the history covers
          "xmr_day": float,         # hashrate x the pool's xmr_per_hs_day
          "usd_day": float | None,  # None without a price
          "xmr_usd": float | None,
          "stale": bool,            # the snapshot or the history is stale
        }

    The average is taken over the `hours` up to when the history was
    fetched, not up to now: while the pool is down the last good history
    gives the same figure it gave, marked stale, instead of one that drifts
    as its points age out of a window sliding past them.

    The rate and the price are the snapshot's when there is one; without
    one (the wallet's stats can't be read) they are asked of the pool on
    their own: they are the pool's figures, not the wallet's.

    None when the average or the pool's rate is missing."""
    if not _is_address(wallet):
        return None
    snapshot = get_pool_snapshot(wallet)
    rates = snapshot or _fetch_rates() or {}
    rate = rates.get("xmr_per_hs_day")
    if rate is None:
        return None
    history = get_hashrate_history(wallet)
    window = _window(history, hours, now=history["fetched_at"]) if history else None
    if window is None:
        return None
    hashrate, coverage = window
    xmr_day = hashrate * rate
    price = rates.get("xmr_usd")
    return {
        "hashrate": hashrate,
        "hours": float(hours),
        "coverage": coverage,
        "xmr_day": xmr_day,
        "usd_day": xmr_day * price if price is not None else None,
        "xmr_usd": price,
        "stale": bool((snapshot and snapshot["stale"]) or history["stale"]),
    }


def clear_caches() -> None:
    """Forget every cached answer and last good answer (tests)."""
    # Not through the public getters: a test may have replaced them.
    _clear_snapshots()
    _clear_histories()
