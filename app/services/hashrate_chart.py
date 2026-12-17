"""The Economics tab's hashrate chart, drawn on the server as SVG geometry.

`build_chart` turns moneroocean.get_hashrate_history's answer into what
templates/partials/economics_chart.html draws: a line, its area, axis ticks,
and the list of points static/js/econ-chart.js reads for its crosshair and
readout. Pure functions: no fetch, no clock but the `now` passed in.

Time runs left to right from `now - hours` to `now` whatever the data holds,
so a miner that stopped an hour ago leaves the right end of the plot empty
instead of stretching its last hours across it. Every time the chart shows,
on the axis and in the readout, is formatted here, in the server's local
time, so the two always agree and the script never formats a time itself.
"""
import math
import time
from bisect import bisect_left
from datetime import datetime

# Hours a chart can show; the pool keeps about 72.
RANGES = (12, 24, 72)
DEFAULT_RANGE = 12
WIDTH, HEIGHT = 640, 164
# Two points further apart than this are not joined: the miner was off.
GAP_SECONDS = 30 * 60

# The plot inside the box: room on the left for the y labels (with the unit
# above them, in the band over the plot) and below it for the times.
PLOT_X0, PLOT_X1, PLOT_Y0, PLOT_Y1 = 44.0, 632.0, 20.0, 140.0
# A device's value is read beside the total's when the pool sampled it this
# close in time; the pool samples every 2 to 6 minutes.
MATCH_SECONDS = 3 * 60
# The same steps as the human_hashrate filter (app/deps.py), largest first.
UNITS = ((1e18, "EH/s"), (1e15, "PH/s"), (1e12, "TH/s"), (1e9, "GH/s"), (1e6, "MH/s"), (1e3, "KH/s"))
# Below 1 KH/s the axis counts in whole H/s: a scale under 10 would need
# fractions of one.
MIN_Y_MAX_HS = 10.0
# Four whole local hours this far apart mark each range's time axis.
TICK_HOURS = {12: 3, 24: 6, 72: 18}
RANGE_WORDS = {12: "12 hours", 24: "24 hours", 72: "3 days"}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_WALL_EPOCH = datetime(1970, 1, 1)


def valid_range(hours) -> int:
    """`hours` as one of RANGES, else DEFAULT_RANGE."""
    return int(hours) if hours in RANGES and not isinstance(hours, bool) else DEFAULT_RANGE


def _local(at: float) -> datetime:
    """`at` (epoch seconds) on the server's wall clock. The one place the
    time zone comes in (tests pin it here)."""
    return datetime.fromtimestamp(at)


def _wall_seconds(at: float) -> float:
    """Seconds from 1970-01-01 00:00 on the wall clock to `at` on it: whole
    local hours are its multiples of 3600, in any zone and either side of a
    change to summer time."""
    return (_local(at).replace(tzinfo=None) - _WALL_EPOCH).total_seconds()


def clock_label(at: float, hours: int) -> str:
    """`at` as the chart writes it: "14:32", or "Mon 14:32" on the 3 day
    range, where one time of day comes round three times."""
    moment = _local(at)
    text = f"{moment:%H:%M}"
    return f"{WEEKDAYS[moment.weekday()]} {text}" if hours > 24 else text


def _series(raw) -> list[tuple[float, float]]:
    """`[[ts_ms, hs], ...]` as (epoch seconds, H/s) pairs, oldest first. A
    pair that is not two finite numbers, or a negative rate, is left out:
    nothing is drawn that the pool did not say."""
    pairs = []
    for item in raw if isinstance(raw, (list, tuple)) else ():
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        ts, hs = item[0], item[1]
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (ts, hs)):
            continue
        if hs >= 0:
            pairs.append((ts / 1000, float(hs)))
    return sorted(pairs)


def _within(series: list, start: float, end: float) -> list:
    return [(at, hs) for at, hs in series if start <= at <= end]


def _unit(peak: float) -> tuple[float, str]:
    """The factor and unit human_hashrate would write `peak` in: the whole
    chart, axis, summary and readout, counts in it."""
    for factor, name in UNITS:
        if peak >= factor:
            return factor, name
    return 1.0, "H/s"


# The steps an axis may count in, times a power of ten, and how many of them
# at most reach its top.
STEPS = (1.0, 2.0, 2.5, 5.0)
MAX_STEPS = 3


def _scale(peak: float) -> tuple[float, float]:
    """The top of the y axis and the step between its ticks, in the chart's
    unit: the smallest round step (1, 2, 2.5 or 5 times a power of ten) that
    climbs strictly above `peak` in MAX_STEPS or fewer. A top fitted this
    closely keeps the line in the upper part of the plot: 706 reads on 0,
    250, 500, 750, where a top of the next single round number, 1000, left
    a third of the plot empty."""
    if peak <= 0:
        return 1.0, 0.5
    decade = 10.0 ** (math.floor(math.log10(peak)) - 1)
    for power in (decade, decade * 10, decade * 100):
        for mantissa in STEPS:
            step = mantissa * power
            # Strictly above, with a float's error to spare: a peak of 2
            # (2000 H/s counted in KH/s) is not under a top of 2.
            count = math.floor(peak * (1 + 1e-9) / step) + 1
            if count <= MAX_STEPS:
                return count * step, step
    # Not reached: one step of the decade above the peak's always fits.
    return decade * 100, decade * 100


def _number(value: float) -> str:
    """A tick's label: a plain number, no trailing zeros ("0.5", "250")."""
    return f"{round(value, 6):g}"


def _value(hs: float, factor: float) -> str:
    """A reading in the chart's unit: whole H/s, else two decimals."""
    return f"{hs:.0f}" if factor == 1.0 else f"{hs / factor:.2f}"


def _x_ticks(start: float, end: float, hours: int, to_x) -> list[dict]:
    """Four whole local hours in (start, end], TICK_HOURS[hours] apart and
    counted from midnight, so the marks stay put from one poll to the next.
    Each whole hour is checked on the wall clock, which keeps them round
    across a change to summer time and in zones half an hour off UTC."""
    step = TICK_HOURS[hours] * 3600
    wall = _wall_seconds(start)
    at = start + (math.ceil(wall / 3600) * 3600 - wall)
    ticks = []
    while at <= end:
        wall_at = round(_wall_seconds(at))
        if at > start and wall_at % step == 0:
            ticks.append({"x": to_x(at), "label": clock_label(at, hours)})
        at += 3600
    return ticks


def _runs(points: list) -> list[list]:
    """`points` ((at, x, y), oldest first) cut where two are more than
    GAP_SECONDS apart."""
    runs = []
    for point in points:
        if runs and point[0] - runs[-1][-1][0] <= GAP_SECONDS:
            runs[-1].append(point)
        else:
            runs.append([point])
    return runs


def _xy(x: float, y: float) -> str:
    return f"{x:.1f},{y:.1f}"


def _line(runs: list) -> str:
    """An SVG path through each run; a run of one point is a segment of no
    length, which the line's round cap draws as a dot."""
    parts = []
    for run in runs:
        steps = [f"M{_xy(run[0][1], run[0][2])}"] + [f"L{_xy(x, y)}" for _, x, y in run[1:]]
        if len(run) == 1:
            steps.append(f"L{_xy(run[0][1], run[0][2])}")
        parts.append(" ".join(steps))
    return " ".join(parts)


def _area(runs: list, baseline: float) -> str:
    """Each run of two points or more closed down to the baseline."""
    parts = []
    for run in (run for run in runs if len(run) > 1):
        top = " ".join(f"L{_xy(x, y)}" for _, x, y in run)
        parts.append(f"M{_xy(run[0][1], baseline)} {top} L{_xy(run[-1][1], baseline)} Z")
    return " ".join(parts)


def _nearest(series: list, times: list, at: float) -> tuple[float, float] | None:
    """The point of `series` (oldest first; `times` its times) nearest `at`,
    if the pool sampled it within MATCH_SECONDS of it."""
    index = bisect_left(times, at)
    near = [series[i] for i in (index - 1, index) if 0 <= i < len(series)]
    best = min(near, key=lambda point: abs(point[0] - at), default=None)
    return best if best and abs(best[0] - at) <= MATCH_SECONDS else None


def _stretch(values: list, factor: float, unit: str) -> str:
    """"between 121 and 706 H/s, 390 H/s on average", or "401 H/s" when every
    value reads the same."""
    low, high = _value(min(values), factor), _value(max(values), factor)
    if low == high:
        return f"{low} {unit}"
    return f"between {low} and {high} {unit}, {_value(sum(values) / len(values), factor)} {unit} on average"


def _summary(hours: int, total: list, worker: str, worker_points: list, factor: float, unit: str) -> str:
    """One sentence for the chart's aria-label."""
    lead = f"Pool hashrate over the last {RANGE_WORDS[hours]}"
    stretch = _stretch([hs for _, hs in total], factor, unit)
    if not worker:
        return f"{lead}: {stretch}."
    own = _stretch([hs for _, hs in worker_points], factor, unit) if worker_points else "has no reading"
    return f"{lead}: all devices {stretch}; {worker} {own}."


def _empty(hours: int) -> dict:
    return {
        "hours": hours,
        "ranges": [{"hours": r, "label": "3D" if r == 72 else f"{r}H", "active": r == hours} for r in RANGES],
        "empty": True, "width": WIDTH, "height": HEIGHT,
        "plot": {"x0": PLOT_X0, "x1": PLOT_X1, "y0": PLOT_Y0, "y1": PLOT_Y1},
        "y_max": 0.0, "y_ticks": [], "x_ticks": [], "line": "", "area": "",
        "worker": "", "worker_line": "", "points": [], "summary": "", "unit": "",
    }


def build_chart(history: dict | None, hours: int = DEFAULT_RANGE, now: float | None = None,
                worker: str = "") -> dict:
    """The chart of `history` over the last `hours`, up to `now` (epoch
    seconds; default the present). `worker` names a device whose own line is
    drawn over the total ("" or an unknown name: none).

        {
          "hours": int,
          "ranges": [{"hours": 12, "label": "12H", "active": bool}, ...],   # 72 is "3D"
          "empty": bool,            # no point in the range: nothing below is drawn
          "width": 640, "height": 164,
          "plot": {"x0": float, "x1": float, "y0": float, "y1": float},   # the plot area
          "y_max": float,           # top of the scale: the round steps' first multiple above the highest point
          "y_ticks": [{"y": float, "label": str}],      # 0 and up, at most 4
          "x_ticks": [{"x": float, "label": str}],      # clock times, the server's local time
          "line": str,              # SVG path of the total; a gap over GAP_SECONDS starts a new "M"
          "area": str,              # the same, closed to the baseline, for the fill
          "worker": str,            # the device drawn, "" for none
          "worker_line": str,
          "points": [               # oldest first, for the script's readout
            {"x": float, "y": float, "at": float, "hs": float,
             "worker_hs": float | None, "worker_y": float | None,
             "label": str},         # its time as the axis writes it: "14:32", "Mon 14:32"
          ],
          "summary": str,           # one sentence for the chart's aria-label
          "unit": str,              # "H/s", "KH/s", ...: the axis labels' unit, said once
        }

    The y axis starts at 0. `history` None or without points gives
    "empty": True with "ranges" still filled in.

    `y_max` and the hs values are in H/s; the tick labels and the summary are
    in `unit`, the one human_hashrate would pick for the highest point drawn
    (so a miner peaking at 706 H/s reads "0, 250, 500, 750" and "394 H/s")."""
    hours = valid_range(hours)
    now = time.time() if now is None else float(now)
    start = now - hours * 3600
    history = history if isinstance(history, dict) else {}
    total = _within(_series(history.get("total")), start, now)
    if not total:
        return _empty(hours)
    workers = history.get("workers") if isinstance(history.get("workers"), dict) else {}
    worker = worker if isinstance(worker, str) and worker in workers else ""
    worker_points = _within(_series(workers.get(worker)), start, now) if worker else []

    peak = max(hs for _, hs in total + worker_points)
    factor, unit = _unit(peak)
    top, step = _scale(peak / factor)
    if factor == 1.0 and top < MIN_Y_MAX_HS:
        top, step = MIN_Y_MAX_HS, MIN_Y_MAX_HS / 2
    y_max = top * factor

    def to_x(at: float) -> float:
        return round(PLOT_X0 + (at - start) / (now - start) * (PLOT_X1 - PLOT_X0), 1)

    def to_y(hs: float) -> float:
        return round(PLOT_Y1 - hs / y_max * (PLOT_Y1 - PLOT_Y0), 1)

    y_ticks = [{"y": to_y(i * step * factor), "label": _number(i * step)}
               for i in range(round(top / step) + 1)]

    worker_times = [at for at, _ in worker_points]
    points = []
    for at, hs in total:
        match = _nearest(worker_points, worker_times, at)
        points.append({
            "x": to_x(at), "y": to_y(hs), "at": at, "hs": hs,
            "worker_hs": match[1] if match else None,
            "worker_y": to_y(match[1]) if match else None,
            "label": clock_label(at, hours),
        })
    worker_runs = _runs([(at, to_x(at), to_y(hs)) for at, hs in worker_points])
    total_runs = _runs([(p["at"], p["x"], p["y"]) for p in points])

    return {
        **_empty(hours),
        "empty": False,
        "y_max": y_max,
        "y_ticks": y_ticks,
        "x_ticks": _x_ticks(start, now, hours, to_x),
        "line": _line(total_runs),
        "area": _area(total_runs, PLOT_Y1),
        "worker": worker,
        "worker_line": _line(worker_runs),
        "points": points,
        "summary": _summary(hours, total, worker, worker_points, factor, unit),
        "unit": unit,
    }


def sparkline_points(series: list, hours: int = DEFAULT_RANGE, now: float | None = None,
                     width: int = 110, height: int = 26) -> str:
    """`series` ([[ts_ms, hs], ...], oldest first) over the last `hours` as
    SVG polyline points on a `width` x `height` box, from 0 to the series'
    own peak; "" with fewer than two points in the range.

    Time runs from `now - hours` at the left edge to `now` at the right, as
    on the chart; the peak sits 2px under the top edge so the stroke shows."""
    hours = hours if isinstance(hours, (int, float)) and not isinstance(hours, bool) and hours > 0 else DEFAULT_RANGE
    now = time.time() if now is None else float(now)
    start = now - hours * 3600
    points = _within(_series(series), start, now)
    if len(points) < 2:
        return ""
    peak = max(hs for _, hs in points)
    span = height - 2
    return " ".join(
        _xy((at - start) / (now - start) * width, height - (hs / peak * span if peak > 0 else 0))
        for at, hs in points
    )
