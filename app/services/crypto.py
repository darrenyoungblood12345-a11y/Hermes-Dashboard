"""Live crypto prices and Kryptex pool data for project widgets.

Sources (keyless, short timeouts, cached; see cost.py for the fetch pattern):
- CoinGecko — PEARL (`pearl-2`, the Pearl Network coin Kryptex mines) and
  Bitcoin: current prices and 1/7/30/90-day history.
- Kryptex pool API (documented at https://pool.kryptex.com/openapi.yaml) —
  PRL pool stats including the pool's own `estimated_profit_day`
  (PRL per H/s per day), plus a PEARL price-chart fallback (for the chart
  and the mining calculator's price).

Every fetch returns None on failure — the UI shows "Unavailable"; values are
never invented. A failure is cached only FAILURE_RETRY_SECONDS (a good result
for the full TTL), so one CoinGecko 429 no longer blanks a widget for five
minutes; meanwhile a chart shows its last good data, and the mining
calculator its last good PEARL price, marked stale.
"""
import math
import time

import httpx

from app.cache import ttl_cache

COINGECKO_BASE = "https://api.coingecko.com/api/v3"
KRYPTEX_BASE = "https://pool.kryptex.com"

ASSETS = {
    "pearl": {"coingecko_id": "pearl-2", "label": "PEARL"},
    "bitcoin": {"coingecko_id": "bitcoin", "label": "BTC"},
}
CHART_DAYS = (1, 7, 30, 90)
# Kryptex price-chart ranges usable as a PEARL fallback (no 90-day range).
_KRYPTEX_RANGE = {1: "day", 7: "week", 30: "month"}
# How long a failed fetch (None) is cached before the next request retries.
FAILURE_RETRY_SECONDS = 30

PERIODS = ("hour", "day", "month")
_PERIOD_DAYS = {"hour": 1 / 24, "day": 1.0, "month": 30.0}

FORMULA = (
    "raw: est_PRL/day = your_hashrate / net_hashrate × (86400 / block_time) "
    "× block_reward × (1 − pool_fee); USD = est_PRL × PEARL price. "
    "The pool-reported estimate is Kryptex's own estimated_profit_day × your "
    "hashrate and may include fee/luck adjustments."
)


def _finite(value) -> float | None:
    """`value` as a float, or None for anything that isn't a finite number."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _all_finite(series: list) -> bool:
    return all(math.isfinite(value) for point in series for value in point)


def _coingecko_series(coin_id: str, days: int) -> list | None:
    try:
        data = httpx.get(
            f"{COINGECKO_BASE}/coins/{coin_id}/market_chart",
            params={"vs_currency": "usd", "days": days},
            timeout=5,
        ).json()
        series = [[float(t), float(p)] for t, p in data["prices"]]
        return series if series and _all_finite(series) else None
    except Exception:
        return None


def _kryptex_series(time_range: str) -> list | None:
    try:
        data = httpx.get(
            f"{KRYPTEX_BASE}/api/v1/coin/prl/price/chart",
            params={"time_range": time_range},
            timeout=5,
        ).json()
        # Kryptex timestamps are already epoch milliseconds, like CoinGecko's.
        series = [[float(p["timestamp"]), float(p["price"])] for p in data]
        return series if series and _all_finite(series) else None
    except Exception:
        return None


@ttl_cache(300, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_market_chart(asset: str, days: int) -> dict | None:
    """Live price history + current price/change for one asset, or None."""
    info = ASSETS.get(asset)
    if info is None or days not in CHART_DAYS:
        return None
    series = _coingecko_series(info["coingecko_id"], days)
    source = "CoinGecko"
    if series is None and asset == "pearl" and days in _KRYPTEX_RANGE:
        series = _kryptex_series(_KRYPTEX_RANGE[days])
        source = "Kryptex"
    if not series:
        return None
    first, last = series[0][1], series[-1][1]
    return {
        "series": series,
        "price": last,
        "change_pct": ((last - first) / first * 100) if first else 0.0,
        "source": source,
        "fetched_at": time.time(),
        "stale": False,
    }


def _or_last_good(store: dict, key, live: dict | None) -> dict | None:
    """`live`, kept in `store` as the last good result for `key`. While live
    fetches fail (None), the last good result comes back with "stale": True;
    None if there never was one."""
    if live is not None:
        store[key] = live
        return live
    last_good = store.get(key)
    return {**last_good, "stale": True} if last_good else None


# The last good chart per (asset, days), for when a live fetch fails.
_last_good_charts: dict[tuple[str, int], dict] = {}


def get_market_chart(asset: str, days: int) -> dict | None:
    """Price history + current price/change for one asset. If the live fetch
    fails, the last good chart for that range comes back with "stale": True
    (PEARL's Kryptex fallback has no 90-day range, and BTC has none at all);
    None if there never was one."""
    return _or_last_good(_last_good_charts, (asset, days), _fetch_market_chart(asset, days))


def _clear_market_charts() -> None:
    _fetch_market_chart.cache_clear()
    _last_good_charts.clear()


get_market_chart.cache_clear = _clear_market_charts


@ttl_cache(300, none_seconds=FAILURE_RETRY_SECONDS)
def get_simple_prices() -> dict | None:
    """Current USD price + 24h change for each known asset the reply has a
    usable price for, or None when it has none."""
    ids = ",".join(a["coingecko_id"] for a in ASSETS.values())
    try:
        data = httpx.get(
            f"{COINGECKO_BASE}/simple/price",
            params={
                "ids": ids,
                "vs_currencies": "usd",
                "include_24hr_change": "true",
                "include_last_updated_at": "true",
            },
            timeout=5,
        ).json()
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    prices = {}
    fetched_at = time.time()
    for key, info in ASSETS.items():
        entry = data.get(info["coingecko_id"])
        price = _finite(entry.get("usd")) if isinstance(entry, dict) else None
        if price is None:
            continue
        prices[key] = {
            "price": price,
            "change_24h_pct": _finite(entry.get("usd_24h_change")) or 0.0,
            "last_updated_at": entry.get("last_updated_at"),
            "fetched_at": fetched_at,
        }
    return prices or None


@ttl_cache(300, none_seconds=FAILURE_RETRY_SECONDS)
def _fetch_kryptex_pearl_price() -> dict | None:
    """PEARL's newest USD price on Kryptex's 1-day price chart, or None."""
    series = _kryptex_series(_KRYPTEX_RANGE[1])
    if not series:
        return None
    return {"price": series[-1][1], "source": "Kryptex price chart",
            "fetched_at": time.time(), "stale": False}


# The last good PEARL price, for the mining calculator while fetches fail.
_last_good_prices: dict[str, dict] = {}


def get_pearl_price() -> dict | None:
    """PEARL's USD price for the mining calculator, as {"price", "source",
    "fetched_at", "stale"}: CoinGecko's, else the newest point on Kryptex's
    price chart (the PEARL chart falls back to it too). While both fail, the
    last good price comes back with "stale": True; None if there never was one."""
    coingecko = (get_simple_prices() or {}).get("pearl")
    if coingecko:
        live = {"price": coingecko["price"], "source": "CoinGecko",
                "fetched_at": coingecko["fetched_at"], "stale": False}
    else:
        live = _fetch_kryptex_pearl_price()
    return _or_last_good(_last_good_prices, "pearl", live)


def _clear_pearl_price() -> None:
    _fetch_kryptex_pearl_price.cache_clear()
    _last_good_prices.clear()


get_pearl_price.cache_clear = _clear_pearl_price


@ttl_cache(120, none_seconds=FAILURE_RETRY_SECONDS)
def get_pearl_pool_info() -> dict | None:
    """Kryptex PRL pool stats, or None. Keys verified against the live API."""
    try:
        data = httpx.get(f"{KRYPTEX_BASE}/prl/api/v1/pool/info", timeout=5).json()
        return {
            "pool_hashrate": float(data["hashrate"]),
            "net_hashrate": float(data["net_hashrate"]),
            "miners": int(data.get("miners") or 0),
            "workers": int(data.get("workers") or 0),
            "block_time": float(data["block_time"]),
            "block_reward": float(data["block_reward"]),
            "fee": float(data.get("fee") or 0.0),
            "fee_type": str(data.get("fee_type") or ""),
            # Pool-reported PRL per H/s per day — the primary estimate.
            "estimated_profit_day": float(data["estimated_profit_day"]),
            "fetched_at": time.time(),
        }
    except Exception:
        return None


def _per_periods(prl_per_day: float, price: float | None) -> dict:
    return {
        period: {
            "prl": prl_per_day * factor,
            "usd": prl_per_day * factor * price if price is not None else None,
        }
        for period, factor in _PERIOD_DAYS.items()
    }


def estimate_pearl_mining(hashrate_ths: float) -> dict:
    """PEARL mining revenue estimate for a hashrate, from live pool + price
    data. Always returns a dict; missing inputs become None + an error note."""
    errors = []
    pool = get_pearl_pool_info()
    if pool is None:
        errors.append("Could not fetch live Kryptex pool stats.")
    pearl = get_pearl_price()
    pearl_price = pearl["price"] if pearl else None
    if pearl is None:
        errors.append("Could not fetch live PEARL price — USD amounts unavailable.")
    elif pearl["stale"]:
        errors.append("Could not fetch live PEARL price — USD amounts use the last price, marked stale.")

    user_hs = max(hashrate_ths, 0.0) * 1e12
    pool_est = raw_est = None
    if pool is not None:
        pool_est = _per_periods(pool["estimated_profit_day"] * user_hs, pearl_price)
        # The pool API can report 0 while a network stat is (re)computing.
        if pool["net_hashrate"] and pool["block_time"]:
            raw_prl_day = (
                user_hs / pool["net_hashrate"]
                * (86_400 / pool["block_time"])
                * pool["block_reward"]
                * (1 - pool["fee"])
            )
            raw_est = _per_periods(raw_prl_day, pearl_price)

    sources = []
    if pool is not None:
        sources.append("Kryptex pool API")
    if pearl is not None and not pearl["stale"]:
        sources.append(pearl["source"])
    return {
        "ok": pool_est is not None,
        "hashrate_ths": hashrate_ths,
        "pool_estimate": pool_est,
        "raw_estimate": raw_est,
        "pool": pool,
        "pearl_price": pearl_price,
        "pearl_price_source": pearl["source"] if pearl else None,
        "pearl_price_stale": bool(pearl and pearl["stale"]),
        "pearl_price_fetched_at": pearl["fetched_at"] if pearl else None,
        "btc_price": (get_simple_prices() or {}).get("bitcoin", {}).get("price"),
        "sources": sources,
        "fetched_at": time.time(),
        "formula": FORMULA,
        "errors": errors,
    }


def svg_polyline_points(series: list, width: int = 300, height: int = 72,
                        pad: float = 3.0) -> str:
    """Map a [[ts, value], ...] series onto SVG polyline points, normalized
    to the series' own min/max (flat series draws a midline)."""
    if not series:
        return ""
    values = [v for _, v in series]
    t0, t1 = series[0][0], series[-1][0]
    lo, hi = min(values), max(values)
    t_span = (t1 - t0) or 1.0
    v_span = (hi - lo) or 1.0
    points = []
    for t, v in series:
        x = pad + (t - t0) / t_span * (width - 2 * pad)
        y = height - pad - (v - lo) / v_span * (height - 2 * pad)
        points.append(f"{x:.1f},{y:.1f}")
    return " ".join(points)
