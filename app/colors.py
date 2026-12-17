"""Single source of truth for usage-level color thresholds (bars, gauges)."""


def pct_color(used: float, limit: float) -> str:
    if not limit:
        return "green"
    pct = used / limit * 100
    if pct < 70:
        return "green"
    if pct < 90:
        return "yellow"
    return "red"
