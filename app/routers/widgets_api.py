"""JSON endpoints backing widget data (charts, mining estimates). External
APIs are only ever called server-side (see services/crypto.py); these routes
never 500 on live-data failure — they return ok:false per item instead."""
from fastapi import APIRouter

from app.services import crypto
from app.services.widgets import HASHRATE_RANGE_TEXT, valid_hashrate_ths

router = APIRouter(prefix="/api/widgets")

VALID_PERIODS = {"hour", "day", "month"}


@router.get("/crypto/prices")
def crypto_prices(assets: str = "pearl,bitcoin", days: int = 30):
    if days not in crypto.CHART_DAYS:
        days = 30
    result = {}
    for key in [a.strip() for a in assets.split(",") if a.strip()]:
        if key not in crypto.ASSETS:
            result[key] = {"ok": False, "error": "unknown asset"}
            continue
        chart = crypto.get_market_chart(key, days)
        if chart is None:
            result[key] = {"ok": False, "error": "live data unavailable"}
            continue
        result[key] = {
            "ok": True,
            "price": chart["price"],
            "change_pct": chart["change_pct"],
            "series": chart["series"],
            "source": chart["source"],
            "fetched_at": chart["fetched_at"],
            "stale": chart["stale"],
        }
    return {"days": days, "assets": result}


@router.get("/mining/pearl-estimate")
def pearl_estimate(hashrate_ths: float = 1.0, period: str = "day"):
    # float() accepts "nan"/"inf", which the JSON encoder then refuses (500),
    # as it does the inf that a huge hashrate (1e300) overflowed the estimate to.
    valid = valid_hashrate_ths(hashrate_ths)
    estimate = crypto.estimate_pearl_mining(valid or 0.0)
    if valid is None:
        estimate["errors"].append(f"hashrate_ths must be {HASHRATE_RANGE_TEXT}.")
    if period in VALID_PERIODS:
        for key in ("pool_estimate", "raw_estimate"):
            if estimate[key] is not None:
                estimate[key] = {period: estimate[key][period]}
    return estimate
