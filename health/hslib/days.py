"""Active waking-day management.

Rule: an entry belongs to the most recent wake-up at or before its timestamp.
A day therefore never ends at midnight: a 1 AM dinner belongs to the day that
started with that morning's wake-up. A new day only begins when a new wake-up
is recorded (by the user, or confirmed from WHOOP).
"""
from __future__ import annotations

import datetime as dt

from .db import insert, mark_stale, user_tz
from .util import stamp, utcnow_str, from_utc, parse_when, fmt_local

MAX_DAY_HOURS = 22  # beyond this since wake-up, an entry is ambiguous and we ask


class AmbiguousDay(Exception):
    pass


def get_day(con, day_id):
    return con.execute("SELECT * FROM active_days WHERE day_id=?", (day_id,)).fetchone()


def current_day(con):
    return con.execute("SELECT * FROM active_days ORDER BY wake_ts_utc DESC LIMIT 1").fetchone()


def open_day(con, wake: dt.datetime, source: str = "user", notes: str | None = None) -> dict:
    """Start a new waking day at `wake`. Closes the previous open day (close_reason='new_day')."""
    s = stamp(wake)
    day_id = s["ts_local"][:10]
    existing = get_day(con, day_id)
    msgs = []
    if existing:
        if existing["wake_ts_utc"] != s["ts_utc"]:
            con.execute("UPDATE active_days SET wake_ts_local=?, tz=?, wake_ts_utc=?, wake_source=?, updated_at=? "
                        "WHERE day_id=?", (s["ts_local"], s["tz"], s["ts_utc"], source, utcnow_str(), day_id))
            msgs.append(f"Updated wake time for {day_id} to {s['ts_local']}")
            _reassign_around(con, day_id)
        else:
            msgs.append(f"Day {day_id} already open with this wake time")
        con.commit()
        return {"day_id": day_id, "messages": msgs}
    prev = con.execute("SELECT * FROM active_days WHERE wake_ts_utc < ? ORDER BY wake_ts_utc DESC LIMIT 1",
                       (s["ts_utc"],)).fetchone()
    if prev and prev["status"] == "open":
        con.execute("UPDATE active_days SET status='closed', closed_at=?, close_reason='new_day', updated_at=? "
                    "WHERE day_id=?", (utcnow_str(), utcnow_str(), prev["day_id"]))
        msgs.append(f"Previous day {prev['day_id']} was still open; closed it automatically (no report yet — "
                    f"generate it with `report daily {prev['day_id']}`).")
    insert(con, "active_days", {"day_id": day_id, "wake_ts_local": s["ts_local"], "tz": s["tz"],
                                "wake_ts_utc": s["ts_utc"], "wake_source": source, "status": "open", "notes": notes})
    moved = _reassign_around(con, day_id)
    if moved:
        msgs.append(f"Re-assigned {moved} entr{'y' if moved == 1 else 'ies'} timestamped after this wake-up to {day_id}")
    con.commit()
    msgs.insert(0, f"Opened active day {day_id} (woke {s['ts_local']} {s['tz']}, source: {source})")
    return {"day_id": day_id, "messages": msgs}


def close_day(con, day_id: str | None = None, bedtime: str | None = None) -> str:
    d = get_day(con, day_id) if day_id else current_day(con)
    if d is None:
        raise ValueError("No active day to close")
    bt = None
    if bedtime:
        bt = fmt_local(parse_when(bedtime, d["tz"]))
    con.execute("UPDATE active_days SET status='closed', closed_at=?, close_reason='user_close', "
                "bedtime_ts_local=COALESCE(?, bedtime_ts_local), report_stale=0, updated_at=? WHERE day_id=?",
                (utcnow_str(), bt, utcnow_str(), d["day_id"]))
    con.commit()
    return d["day_id"]


def reopen_day(con, day_id: str) -> None:
    d = get_day(con, day_id)
    if d is None:
        raise ValueError(f"No day {day_id}")
    con.execute("UPDATE active_days SET status='open', reopened_count=reopened_count+1, updated_at=? WHERE day_id=?",
                (utcnow_str(), day_id))
    con.commit()


def resolve_day(con, when: dt.datetime, explicit_day: str | None = None, force: bool = False) -> tuple[str, list[str]]:
    """Return (day_id, notices) for an entry at `when`. Raises AmbiguousDay when we must ask."""
    notices = []
    if explicit_day:
        if get_day(con, explicit_day) is None:
            raise AmbiguousDay(f"Day {explicit_day} has not been opened. Open it first with its wake-up time.")
        return explicit_day, notices
    ts_utc = stamp(when)["ts_utc"]
    d = con.execute("SELECT * FROM active_days WHERE wake_ts_utc <= ? ORDER BY wake_ts_utc DESC LIMIT 1",
                    (ts_utc,)).fetchone()
    if d is None:
        raise AmbiguousDay("No waking day covers this time. When did you wake up? (open a day first)")
    hours = (when - from_utc(d["wake_ts_utc"])).total_seconds() / 3600
    if hours > MAX_DAY_HOURS and not force:
        raise AmbiguousDay(
            f"This entry is {hours:.0f}h after the last recorded wake-up ({d['wake_ts_local']}, day {d['day_id']}). "
            "Did you sleep and wake up again since then? If so, open the new day with its wake time; "
            "if you've genuinely been awake the whole time, re-run with --force.")
    if d["status"] == "closed":
        notices.append(f"Day {d['day_id']} was already closed; this entry was added to it and its report is marked "
                       "for regeneration.")
        mark_stale(con, d["day_id"])
    return d["day_id"], notices


ENTRY_TABLES = ("food_entries", "beverage_entries", "supplement_entries", "weight_entries", "observations",
                "body_measurements")


def _reassign_around(con, day_id: str) -> int:
    """After inserting/moving a wake-up, move entries whose timestamps now fall into this day."""
    d = get_day(con, day_id)
    nxt = con.execute("SELECT wake_ts_utc FROM active_days WHERE wake_ts_utc > ? ORDER BY wake_ts_utc LIMIT 1",
                      (d["wake_ts_utc"],)).fetchone()
    hi = nxt["wake_ts_utc"] if nxt else "9999"
    moved = 0
    for t in ENTRY_TABLES:
        cur = con.execute(f"UPDATE {t} SET day_id=? WHERE ts_utc >= ? AND ts_utc < ? AND day_id IS NOT ? ",
                          (day_id, d["wake_ts_utc"], hi, day_id))
        moved += cur.rowcount
    cur = con.execute("UPDATE workout_entries SET day_id=? WHERE ts_utc IS NOT NULL AND ts_utc >= ? AND ts_utc < ? "
                      "AND day_id IS NOT ?", (day_id, d["wake_ts_utc"], hi, day_id))
    return moved + cur.rowcount


def whoop_wake_suggestion(con, near: dt.datetime):
    """If WHOOP has a wake-up near this time that has no active day, suggest it."""
    lo = (near - dt.timedelta(hours=20)).strftime("%Y-%m-%d %H:%M:%S")
    hi = fmt_local(near)
    r = con.execute("SELECT wake_onset_local, tz, day_id FROM whoop_cycles WHERE wake_onset_local BETWEEN ? AND ? "
                    "ORDER BY wake_onset_local DESC LIMIT 1", (lo, hi)).fetchone()
    if r and get_day(con, r["day_id"]) is None:
        return dict(r)
    return None


def day_bounds(con, day_id: str):
    d = get_day(con, day_id)
    if d is None:
        return None
    nxt = con.execute("SELECT * FROM active_days WHERE wake_ts_utc > ? ORDER BY wake_ts_utc LIMIT 1",
                      (d["wake_ts_utc"],)).fetchone()
    return d, nxt


def tz_for(con, day_id: str | None = None) -> str:
    if day_id:
        d = get_day(con, day_id)
        if d:
            return d["tz"]
    return user_tz(con)
