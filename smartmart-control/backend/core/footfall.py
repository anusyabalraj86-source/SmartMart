"""Time-bucket statistics for the webcam / manual footfall counter."""
import datetime as dt
from collections import defaultdict, namedtuple

from .models import FootEntry
from .util import day_start, local

Count = namedtuple("Count", "time direction")   # direction: "in" | "out"

PERIODS = [   # (key, label, first hour, last hour+1)
    ("morning", "Morning (6 AM - 12 PM)", 6, 12),
    ("afternoon", "Afternoon (12 PM - 5 PM)", 12, 17),
    ("evening", "Evening (5 PM - 10 PM)", 17, 22),
    ("night", "Night / early hours (10 PM - 6 AM)", 22, 30),
]


def period_of(hour):
    for key, _, a, b in PERIODS:
        if a <= hour < b or a <= hour + 24 < b:
            return key
    return "night"


def app_counts(shop, start_dt, end_dt):
    """Counts made by the existing app (webcam counter / manual log)."""
    rows = FootEntry.objects.filter(shop=shop, time__gte=start_dt, time__lt=end_dt).order_by("time").values_list("time", "direction")
    return [Count(t, d) for t, d in rows], {}


def get_counts(shop, source, from_date, to_date):
    return app_counts(shop, day_start(from_date), day_start(to_date + dt.timedelta(days=1)))


# ------------------------------------------------------------------ bucketing
def _bucket_key(t, gran):
    t = local(t)
    if gran == "hour":
        return t.strftime("%Y-%m-%d %H:00")
    if gran == "day":
        return t.strftime("%Y-%m-%d")
    if gran == "week":
        return (t.date() - dt.timedelta(days=t.weekday())).strftime("%Y-%m-%d")
    return t.strftime("%Y-%m")


def _bucket_keys(from_date, to_date, gran):
    keys = []
    if gran == "hour":
        t = dt.datetime.combine(from_date, dt.time.min)
        end = dt.datetime.combine(to_date, dt.time.max)
        while t <= end:
            keys.append(t.strftime("%Y-%m-%d %H:00"))
            t += dt.timedelta(hours=1)
    elif gran == "day":
        d = from_date
        while d <= to_date:
            keys.append(d.strftime("%Y-%m-%d"))
            d += dt.timedelta(days=1)
    elif gran == "week":
        d = from_date - dt.timedelta(days=from_date.weekday())
        while d <= to_date:
            keys.append(d.strftime("%Y-%m-%d"))
            d += dt.timedelta(days=7)
    else:
        y, m = from_date.year, from_date.month
        while (y, m) <= (to_date.year, to_date.month):
            keys.append(f"{y:04d}-{m:02d}")
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return keys


def summarize(counts, stats, from_date, to_date, gran):
    if gran not in ("hour", "day", "week", "month"):
        raise ValueError("granularity must be hour, day, week or month")
    if to_date < from_date:
        raise ValueError("'to' date is before 'from' date")
    if gran == "hour" and (to_date - from_date).days > 31:
        raise ValueError("Hourly view is limited to 32 days. Pick a shorter range or use the daily view.")
    if (to_date - from_date).days > 3700:
        raise ValueError("Date range is too long.")
    keys = _bucket_keys(from_date, to_date, gran)
    series = {k: {"label": k, "entries": 0, "exits": 0} for k in keys}
    periods = {k: {"key": k, "label": lbl, "entries": 0, "exits": 0} for k, lbl, _, _ in PERIODS}
    hours = [0] * 24
    total_in = total_out = 0
    for c in counts:
        row = series.get(_bucket_key(c.time, gran))
        h = local(c.time).hour
        p = periods[period_of(h)]
        if c.direction == "in":
            total_in += 1
            hours[h] += 1
            p["entries"] += 1
            if row:
                row["entries"] += 1
        else:
            total_out += 1
            p["exits"] += 1
            if row:
                row["exits"] += 1
    for p in periods.values():
        p["share"] = round(100 * p["entries"] / total_in, 1) if total_in else 0
    peak = max(range(24), key=lambda h: hours[h]) if total_in else None
    return {
        "granularity": gran, "from": str(from_date), "to": str(to_date),
        "totals": {"entries": total_in, "exits": total_out, **stats},
        "series": list(series.values()), "periods": list(periods.values()),
        "hour_profile": hours, "peak_hour": peak,
    }
