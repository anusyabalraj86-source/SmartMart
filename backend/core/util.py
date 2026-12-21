"""Small helpers shared by the backend modules."""
import datetime as dt
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime


def now():
    return timezone.now()


def local(d):
    """Aware datetime -> datetime in the store's time zone."""
    return timezone.localtime(d)


def today_local():
    return timezone.localtime().date()


def day_start(date):
    """Local midnight of a date, as an aware datetime."""
    return timezone.make_aware(dt.datetime.combine(date, dt.time.min))


def parse_any_datetime(value):
    """Accept ISO strings (with/without Z, space or T), plain dates and epoch numbers. Returns aware datetime or None."""
    if value is None or value == "":
        return None
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            v = float(value)
            if v > 1e11:          # milliseconds
                v /= 1000.0
            return dt.datetime.fromtimestamp(v, tz=dt.timezone.utc)
        s = str(value).strip()
        d = parse_datetime(s)
        if d is None:
            day = parse_date(s[:10])
            if day is None:
                return None
            d = dt.datetime.combine(day, dt.time.min)
        if timezone.is_naive(d):
            d = timezone.make_aware(d)
        return d
    except (ValueError, OverflowError, OSError):
        return None


def to_decimal(value, default=Decimal("0")):
    try:
        if value is None or value == "":
            return default
        d = Decimal(str(value))
        return d if d.is_finite() else default
    except (InvalidOperation, ValueError):
        return default


def to_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def date_arg(value, default):
    """Parse a YYYY-MM-DD query value; return default if missing. Raises ValueError if present but invalid."""
    if value in (None, ""):
        return default
    d = parse_date(str(value))
    if d is None:
        raise ValueError(f"'{value}' is not a valid date. Use YYYY-MM-DD.")
    return d


def money(x):
    return float(round(Decimal(x), 2))
