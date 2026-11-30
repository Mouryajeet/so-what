"""Missing-data detector: finds meaningful gaps in the current waking day and turns them into short questions.

* Respects the waking-day model (hours are counted from wake-up, not midnight).
* Never treats missing as zero; it only asks.
* Each question has a stable dedupe key, so it is not asked again once answered, dismissed or snoozed,
  and is not re-surfaced within `REASK_HOURS` of the last time it was shown.
"""
from __future__ import annotations

import datetime as dt

from .analysis import day_summary
from .days import current_day
from .db import user_tz
from .util import now_local, from_utc, utcnow_str, fmt_utc, clock, parse_local

REASK_HOURS = 3
RESOLVED = ("answered", "skipped", "forgot", "unknown", "ignored")


def _hours_since(a_local, tz, now):
    return (now - parse_local(a_local, tz)).total_seconds() / 3600


def detect(con, now: dt.datetime | None = None, day_id: str | None = None) -> list[dict]:
    tz = user_tz(con)
    now = now or now_local(tz)
    items = []
    d = con.execute("SELECT * FROM active_days WHERE day_id=?", (day_id,)).fetchone() if day_id else current_day(con)
    if d is None:
        return [{"key": "no_day", "rule": "no_active_day", "priority": 1, "day_id": None,
                 "question": "I don't have a waking day open yet. What time did you wake up today?"}]
    hrs = (now - from_utc(d["wake_ts_utc"])).total_seconds() / 3600
    if hrs > 22 and d["status"] == "open" and not day_id:
        items.append({"key": f"{d['day_id']}:new_day", "rule": "stale_day", "priority": 1, "day_id": d["day_id"],
                      "question": f"Your last recorded wake-up was {clock(d['wake_ts_local'])} on {d['wake_ts_local'][:10]} "
                                  f"({hrs:.0f} h ago). Have you slept since? If so, what time did you wake up?"})
        return items
    s = day_summary(con, d["day_id"])
    ms = s["meal_status"]
    foods, bevs = s["foods"], s["beverages"]
    cats = set(s["meals_logged"])
    closing = d["status"] == "closed"

    def add(rule, priority, q, target=""):
        items.append({"key": f"{d['day_id']}:{rule}{':' + target if target else ''}", "rule": rule,
                      "priority": priority, "day_id": d["day_id"], "question": q})
    # meals
    if hrs >= 3.5 and not foods and "breakfast" not in ms:
        add("first_meal", 1, f"It's been {hrs:.0f} h since you woke up and I have no food logged. Have you eaten "
                             "anything yet, or skipped your first meal?")
    if hrs >= 7.5 and "lunch" not in cats and "lunch" not in ms and len(foods) >= 1:
        logged = ", ".join(sorted(c.replace("_", " ") for c in cats)) or "nothing"
        add("lunch", 1, f"You've logged {logged}, but I don't have a lunch entry yet. Did you eat lunch, or skip it?",
            "lunch")
    if (closing or hrs >= 14) and "dinner" not in cats and "late_night" not in cats and "dinner" not in ms:
        add("dinner", 1 if closing else 2, "I don't have dinner logged. Did you eat dinner (even after midnight), or skip it?",
            "dinner")
    # water
    waters = [b for b in bevs if b["category"] == "water"]
    last_w = waters[-1]["ts_local"] if waters else None
    since_w = _hours_since(last_w, d["tz"], now) if last_w else hrs
    if hrs >= 3 and since_w >= 4 and not closing:
        add(f"water_{int(hrs // 4)}", 2, (f"No water logged for {since_w:.0f} h" if last_w else "No water logged yet today")
            + ". Roughly how much plain water have you had?")
    # weight (gentle, once)
    if hrs >= 2 and not s["weights"]:
        add("weight", 3, "Did you weigh yourself this morning? If yes, the reading (and whether before/after tea, "
                         "water and the washroom). If not, that's fine — I'll mark it as not measured.")
    # planned workout
    for w in s["workouts"]:
        if w["status"] == "planned":
            ref = w["ts_local"] or d["wake_ts_local"]
            if _hours_since(ref, d["tz"], now) >= 2 or closing:
                add("workout", 1, f"You planned {w['workout_type']} today. Did you do it? If yes: duration and "
                                  "how it felt; if not, what got in the way?", str(w["id"]))
    # WHOOP recovery for the day
    if not s["whoop"].get("recovery") and hrs >= 1:
        add("whoop_recovery", 3, "I don't have today's WHOOP recovery/sleep. If you'd like it included, share a "
                                 "screenshot of the Recovery and Sleep screens.")
    # morning check-in subjective
    if hrs >= 1.5 and not any(o["category"] in ("energy", "soreness", "fatigue") for o in s["observations"]):
        add("morning_feel", 3, "How's your energy (1–10), and any soreness or unusual symptoms today?")
    # incomplete entries
    for f in foods:
        if f["kcal"] is None or (f["confidence"] == "low" and not f["portion"] and not f["quantity"]):
            add("portion", 2, f"How much {f['food_name']} did you have at {clock(f['ts_local'])}? "
                              "(e.g. small/medium/large bowl, number of pieces)", str(f["id"]))
        if f["ts_confidence"] == "uncertain":
            add("timestamp", 2, f"Roughly what time did you have {f['food_name']}?", f"f{f['id']}")
    for b in bevs:
        if b["category"] in ("soft_drink", "diet_soft_drink", "energy_drink", "juice_packaged") and not b["brand"] \
                and not b["reference_key"] and not b["product_id"]:
            add("brand", 3, f"Which brand/size was the {b['name']} at {clock(b['ts_local'])}?", str(b["id"]))
        if b["category"] != "water" and b["volume_ml"] is None:
            add("bev_volume", 2, f"How much {b['name']} was it (glass/cup/can size)?", str(b["id"]))
        if b["ts_confidence"] == "uncertain":
            add("timestamp", 2, f"Roughly what time did you drink the {b['name']}?", f"b{b['id']}")
    for p in con.execute("SELECT id, brand, name FROM products WHERE kcal IS NULL AND id IN "
                         "(SELECT product_id FROM food_entries WHERE day_id=? UNION SELECT product_id FROM beverage_entries "
                         "WHERE day_id=?)", (d["day_id"], d["day_id"])):
        add("product_info", 3, f"I don't have nutrition facts for {p['brand'] or ''} {p['name']}. Could you send a "
                               "photo of the label?", str(p["id"]))
    return items


def surface(con, now=None, day_id=None, record=True) -> list[dict]:
    """Detect gaps, persist them as check-ins, and return those worth asking now."""
    tz = user_tz(con)
    now = now or now_local(tz)
    out = []
    for it in detect(con, now, day_id):
        row = con.execute("SELECT * FROM checkins WHERE dedupe_key=?", (it["key"],)).fetchone()
        if row is None:
            con.execute("INSERT INTO checkins(dedupe_key,day_id,rule,priority,question,created_at) VALUES (?,?,?,?,?,?)",
                        (it["key"], it["day_id"], it["rule"], it["priority"], it["question"], utcnow_str()))
            row = con.execute("SELECT * FROM checkins WHERE dedupe_key=?", (it["key"],)).fetchone()
        if row["status"] in RESOLVED:
            continue
        if row["status"] == "later" and row["snooze_until"] and row["snooze_until"] > fmt_utc(now):
            continue
        if row["last_asked_at"] and (now - from_utc(row["last_asked_at"])).total_seconds() < REASK_HOURS * 3600:
            continue
        out.append({**it, "id": row["id"], "times_asked": row["times_asked"]})
        if record:
            con.execute("UPDATE checkins SET times_asked=times_asked+1, last_asked_at=?, question=? WHERE id=?",
                        (fmt_utc(now), it["question"], row["id"]))
    # auto-resolve open check-ins whose gap has since been filled
    live = {it["key"] for it in detect(con, now, day_id)}
    cd = current_day(con)
    evaluated = day_id or (cd["day_id"] if cd else None)
    for r in con.execute("SELECT id, dedupe_key FROM checkins WHERE status IN ('open','later') AND day_id IS ?",
                         (evaluated,)).fetchall():
        if r["dedupe_key"] not in live:
            con.execute("UPDATE checkins SET status='answered', answer=COALESCE(answer,'resolved: data logged or no "
                        "longer applicable'), resolved_at=? WHERE id=?", (utcnow_str(), r["id"]))
    con.commit()
    out.sort(key=lambda x: x["priority"])
    return out


def answer(con, checkin_id: int, status: str, text: str | None = None, snooze_hours: float = 3):
    """status: answered | skipped | forgot | unknown | ignored | later."""
    row = con.execute("SELECT * FROM checkins WHERE id=?", (checkin_id,)).fetchone()
    if row is None:
        raise ValueError(f"No check-in {checkin_id}")
    snooze = None
    if status == "later":
        snooze = fmt_utc(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=snooze_hours))
    con.execute("UPDATE checkins SET status=?, answer=?, snooze_until=?, resolved_at=? WHERE id=?",
                (status, text, snooze, None if status == "later" else utcnow_str(), checkin_id))
    # meal questions: record the meal status so a skipped meal differs from an unlogged one
    if row["rule"] in ("lunch", "dinner", "first_meal") and status in ("skipped", "forgot", "unknown", "ignored"):
        meal = "breakfast" if row["rule"] == "first_meal" else row["rule"]
        con.execute("INSERT INTO meal_status(day_id,meal_category,status,note,recorded_at) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(day_id,meal_category) DO UPDATE SET status=excluded.status, note=excluded.note",
                    (row["day_id"], meal, status, text, utcnow_str()))
    con.commit()


def open_checkins(con):
    return [dict(r) for r in con.execute("SELECT * FROM checkins WHERE status IN ('open','later') ORDER BY priority, id")]
