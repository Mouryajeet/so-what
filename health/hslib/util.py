"""Shared helpers: time handling, hashing, formatting.

Time model
----------
Every record keeps BOTH:
  * ts_local  - wall-clock time where it happened, 'YYYY-MM-DD HH:MM:SS'
  * tz        - UTC offset at that moment, e.g. '+05:30'
  * ts_utc    - the same instant in UTC, ISO 'YYYY-MM-DDTHH:MM:SSZ' (for ordering)
and, where relevant, an assigned active-day id (day_id = local date of wake-up).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import statistics
from pathlib import Path

HEALTH_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("HS_DATA", HEALTH_ROOT / "data"))
DB_DEFAULT = HEALTH_ROOT / "database" / "health.db"
DEFAULT_TZ = "+05:30"


# ---------------------------------------------------------------- time
def tzinfo(offset: str) -> dt.timezone:
    offset = normalize_offset(offset)
    sign = 1 if offset[0] == "+" else -1
    h, m = offset[1:].split(":")
    return dt.timezone(sign * dt.timedelta(hours=int(h), minutes=int(m)))


def normalize_offset(label: str | None) -> str:
    """'UTC+05:30' / '+0530' / '+5:30' -> '+05:30'."""
    if not label:
        return DEFAULT_TZ
    s = label.strip().upper().replace("UTC", "").replace("GMT", "")
    if s in ("", "Z"):
        return "+00:00"
    m = re.fullmatch(r"([+-])(\d{1,2}):?(\d{2})?", s)
    if not m:
        raise ValueError(f"Unrecognised UTC offset: {label!r}")
    return f"{m.group(1)}{int(m.group(2)):02d}:{int(m.group(3) or 0):02d}"


def now_local(tz: str = DEFAULT_TZ) -> dt.datetime:
    return dt.datetime.now(tz=tzinfo(tz)).replace(microsecond=0)


def parse_local(ts_local: str, tz: str) -> dt.datetime:
    """'YYYY-MM-DD HH:MM[:SS]' + offset -> aware datetime."""
    ts_local = ts_local.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return dt.datetime.strptime(ts_local, fmt).replace(tzinfo=tzinfo(tz))
        except ValueError:
            continue
    raise ValueError(f"Bad local timestamp: {ts_local!r}")


_REL_DAY = {"today": 0, "yesterday": -1, "tomorrow": 1}


def parse_when(text: str | None, tz: str = DEFAULT_TZ, now: dt.datetime | None = None) -> dt.datetime:
    """Parse natural-ish time input into an aware datetime in `tz`.

    Accepts: 'now', '10:30', '10:30pm', '12:45 am', 'yesterday 23:40',
    '2026-11-30 00:45', '2026-11-30T00:45:00'.
    A bare clock time that would be more than 15 min in the future is taken
    to mean the previous date (e.g. at 10:00 'dinner at 23:30' = last night).
    """
    now = (now or now_local(tz)).astimezone(tzinfo(tz))
    if text is None or text.strip().lower() in ("", "now"):
        return now
    s = text.strip().lower()
    day_shift = None
    for word, shift in _REL_DAY.items():
        if s.startswith(word):
            day_shift = shift
            s = s[len(word):].strip()
            break
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})[ t](\d{1,2}):(\d{2})(?::(\d{2}))?", s)
    if m:
        d = dt.datetime.strptime(m.group(1), "%Y-%m-%d")
        return d.replace(hour=int(m.group(2)), minute=int(m.group(3)), second=int(m.group(4) or 0),
                         tzinfo=tzinfo(tz))
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s)
    if not m:
        raise ValueError(f"Could not understand time {text!r}")
    hour, minute, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm:
        if not 1 <= hour <= 12:
            raise ValueError(f"Bad 12-hour time {text!r}")
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    elif m.group(2) is None:
        raise ValueError(f"Ambiguous time {text!r}: give minutes or am/pm")
    cand = now.replace(hour=hour, minute=minute, second=0)
    if day_shift is not None:
        return cand + dt.timedelta(days=day_shift)
    if cand > now + dt.timedelta(minutes=15):
        cand -= dt.timedelta(days=1)
    return cand


def offset_of(d: dt.datetime) -> str:
    off = d.utcoffset() or dt.timedelta(0)
    total = int(off.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"{sign}{total // 60:02d}:{total % 60:02d}"


def fmt_local(d: dt.datetime) -> str:
    return d.strftime("%Y-%m-%d %H:%M:%S")


def fmt_utc(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp(d: dt.datetime) -> dict:
    """Return the three timestamp columns for an aware datetime."""
    return {"ts_local": fmt_local(d), "tz": offset_of(d), "ts_utc": fmt_utc(d)}


def from_utc(ts_utc: str) -> dt.datetime:
    return dt.datetime.strptime(ts_utc, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def utcnow_str() -> str:
    return fmt_utc(dt.datetime.now(dt.timezone.utc))


def clock(ts_local: str | None) -> str:
    """'2026-11-30 00:45:00' -> '12:45 AM'."""
    if not ts_local:
        return "-"
    d = dt.datetime.strptime(ts_local[:19], "%Y-%m-%d %H:%M:%S")
    return d.strftime("%I:%M %p").lstrip("0")


def minutes_after_noon(ts_local: str) -> float:
    """Clock time as minutes after 12:00, wrapping so 02:00 -> 840 (handles post-midnight bedtimes)."""
    d = dt.datetime.strptime(ts_local[:19], "%Y-%m-%d %H:%M:%S")
    m = d.hour * 60 + d.minute + d.second / 60 - 720
    return m + 1440 if m < 0 else m


def mins_to_clock_after_noon(m: float) -> str:
    total = (m + 720) % 1440
    h, mi = int(total // 60), int(round(total % 60))
    if mi == 60:
        h, mi = (h + 1) % 24, 0
    return dt.time(h, mi).strftime("%I:%M %p").lstrip("0")


# ---------------------------------------------------------------- misc
def sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def num(v):
    """CSV cell -> float/None."""
    if v is None:
        return None
    v = str(v).strip()
    if v == "" or v.lower() in ("nan", "none", "null"):
        return None
    try:
        return float(v)
    except ValueError:
        return None


def jdump(o) -> str:
    return json.dumps(o, ensure_ascii=False, sort_keys=True, default=str)


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.fmean(xs) if xs else None


def median(xs):
    xs = [x for x in xs if x is not None]
    return statistics.median(xs) if xs else None


def stdev(xs):
    xs = [x for x in xs if x is not None]
    return statistics.stdev(xs) if len(xs) > 1 else None


def pct(xs, q):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    f, c = math.floor(k), math.ceil(k)
    return xs[f] if f == c else xs[f] + (xs[c] - xs[f]) * (k - f)


def r1(x, n=1):
    return None if x is None else round(x, n)


def fmt(x, n=0, unit=""):
    if x is None:
        return "—"
    s = f"{x:,.{n}f}"
    return f"{s}{unit}"


def hm(minutes):
    if minutes is None:
        return "—"
    minutes = int(round(minutes))
    return f"{minutes // 60}h {minutes % 60:02d}m"


def md_table(headers, rows) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        out.append("| " + " | ".join("" if c is None else str(c).replace("|", "/") for c in r) + " |")
    return "\n".join(out)


# ---------------------------------------------------------------- circular clock statistics
def minute_of_day(ts_local: str) -> float:
    d = dt.datetime.strptime(ts_local[:19], "%Y-%m-%d %H:%M:%S")
    return d.hour * 60 + d.minute + d.second / 60


def best_anchor(mins) -> float:
    """Start the 24h clock in the middle of the largest empty gap, so a cluster of times never wraps."""
    xs = sorted(m % 1440 for m in mins)
    if not xs:
        return 720.0
    gaps = [(xs[i + 1] - xs[i], xs[i]) for i in range(len(xs) - 1)] + [(xs[0] + 1440 - xs[-1], xs[-1])]
    g, start = max(gaps)
    return (start + g / 2) % 1440


def clock_stats(ts_list):
    """(median clock string, SD in minutes) for clock times that may straddle midnight or noon."""
    mins = [minute_of_day(t) for t in ts_list if t]
    if not mins:
        return "—", None
    a = best_anchor(mins)
    rel = [(m - a) % 1440 for m in mins]
    med = (statistics.median(rel) + a) % 1440
    h, mi = int(med // 60), int(round(med % 60))
    if mi == 60:
        h, mi = (h + 1) % 24, 0
    return dt.time(h, mi).strftime("%I:%M %p").lstrip("0"), (statistics.stdev(rel) if len(rel) > 1 else None)
