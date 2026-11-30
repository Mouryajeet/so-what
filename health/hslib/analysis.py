"""One place that assembles everything known about an active day, plus scoring and evidence-based findings.

Nothing here invents data: absent inputs produce `None` / "not recorded", never zero.
"""
from __future__ import annotations

import datetime as dt

from .db import get_targets, get_profile
from .intake import day_totals, SUGARY
from .whoop import day_metrics, baseline
from .util import clock, hm, fmt, minutes_after_noon

MAIN_MEALS = ("breakfast", "lunch", "dinner")


def _rows(con, sql, args):
    return [dict(r) for r in con.execute(sql, args)]


def bedtime_for(con, day_id):
    """Best-known bedtime ending this waking day: user-reported, else next WHOOP sleep onset."""
    d = con.execute("SELECT bedtime_ts_local FROM active_days WHERE day_id=?", (day_id,)).fetchone()
    if d and d["bedtime_ts_local"]:
        return d["bedtime_ts_local"], "user"
    c = con.execute("SELECT cycle_start_local FROM whoop_cycles WHERE day_id=? ORDER BY COALESCE(asleep_min,0) DESC",
                    (day_id,)).fetchone()
    if c:
        nxt = con.execute("SELECT sleep_onset_local FROM whoop_cycles WHERE cycle_start_local>? AND sleep_onset_local "
                          "IS NOT NULL ORDER BY cycle_start_local LIMIT 1", (c["cycle_start_local"],)).fetchone()
        if nxt:
            return nxt["sleep_onset_local"], "whoop"
    return None, None


def _hours_between(a, b):
    fa = dt.datetime.strptime(a[:19], "%Y-%m-%d %H:%M:%S")
    fb = dt.datetime.strptime(b[:19], "%Y-%m-%d %H:%M:%S")
    return (fb - fa).total_seconds() / 3600


def day_summary(con, day_id) -> dict:
    day = con.execute("SELECT * FROM active_days WHERE day_id=?", (day_id,)).fetchone()
    foods = _rows(con, "SELECT * FROM food_entries WHERE day_id=? AND deleted=0 ORDER BY ts_utc", (day_id,))
    bevs = _rows(con, "SELECT * FROM beverage_entries WHERE day_id=? AND deleted=0 ORDER BY ts_utc", (day_id,))
    sups = _rows(con, "SELECT * FROM supplement_entries WHERE day_id=? AND deleted=0 ORDER BY ts_utc", (day_id,))
    weights = _rows(con, "SELECT * FROM weight_entries WHERE day_id=? AND deleted=0 ORDER BY ts_utc", (day_id,))
    obs = _rows(con, "SELECT * FROM observations WHERE day_id=? AND deleted=0 ORDER BY ts_utc", (day_id,))
    meas = _rows(con, "SELECT * FROM body_measurements WHERE day_id=? AND deleted=0", (day_id,))
    workouts = _rows(con, "SELECT * FROM workout_entries WHERE day_id=? AND deleted=0 ORDER BY id", (day_id,))
    for w in workouts:
        w["sets"] = _rows(con, "SELECT * FROM exercise_sets WHERE workout_id=? ORDER BY exercise, set_no", (w["id"],))
    whoop_w = _rows(con, "SELECT * FROM whoop_workouts WHERE day_id=? ORDER BY start_local", (day_id,))
    meal_status = {r["meal_category"]: dict(r) for r in con.execute("SELECT * FROM meal_status WHERE day_id=?", (day_id,))}
    wm = day_metrics(con, day_id)
    bl = {k: baseline(con, k, day_id) for k in ("recovery", "hrv", "rhr", "asleep_min", "strain", "sleep_perf")}
    bed, bed_src = bedtime_for(con, day_id)
    targets = get_targets(con, day_id)
    totals = day_totals(con, day_id) if day else None
    # meal timing
    eats = sorted([f["ts_local"] for f in foods] + [b["ts_local"] for b in bevs
                                                     if b["category"] not in ("water", "tea", "coffee") and (b["kcal"] or 0) >= 50])
    meals_logged = sorted({f["meal_category"] for f in foods})
    timing = {"first_intake": eats[0] if eats else None, "last_intake": eats[-1] if eats else None,
              "bedtime": bed, "bedtime_source": bed_src}
    if eats and bed:
        timing["last_intake_to_bed_h"] = round(_hours_between(eats[-1], bed), 2)
    if day and eats:
        timing["wake_to_first_h"] = round(_hours_between(day["wake_ts_local"], eats[0]), 2)
    gaps = [_hours_between(a, b) for a, b in zip(eats, eats[1:])]
    timing["longest_gap_h"] = round(max(gaps), 1) if gaps else None
    after_midnight = [f for f in foods if day and f["ts_local"][:10] > day_id]
    caf = [b for b in bevs if (b["caffeine_mg"] or 0) > 0]
    timing["last_caffeine"] = caf[-1]["ts_local"] if caf else None
    if caf and bed:
        timing["last_caffeine_to_bed_h"] = round(_hours_between(caf[-1]["ts_local"], bed), 2)
    # protein distribution per meal
    per_meal = {}
    for f in foods:
        m = per_meal.setdefault(f["meal_category"], {"kcal": 0, "protein_g": 0, "items": 0, "first_ts": f["ts_local"]})
        m["kcal"] += f["kcal"] or 0
        m["protein_g"] += f["protein_g"] or 0
        m["items"] += 1
    for b in bevs:
        if b["category"] != "water" and ((b["kcal"] or 0) > 0 or (b["protein_g"] or 0) > 0):
            key = "beverages"
            m = per_meal.setdefault(key, {"kcal": 0, "protein_g": 0, "items": 0, "first_ts": b["ts_local"]})
            m["kcal"] += b["kcal"] or 0
            m["protein_g"] += b["protein_g"] or 0
            m["items"] += 1
    return {"day_id": day_id, "day": dict(day) if day else None, "foods": foods, "beverages": bevs,
            "supplements": sups, "weights": weights, "observations": obs, "measurements": meas,
            "workouts": workouts, "whoop_workouts": whoop_w, "meal_status": meal_status, "whoop": wm,
            "baselines": bl, "targets": targets, "totals": totals, "timing": timing, "meals_logged": meals_logged,
            "after_midnight_foods": after_midnight, "per_meal": per_meal, "profile": get_profile(con)}


# ------------------------------------------------------------------ daily scores (Part 26.6)
SCORE_METHOD = {
    "protein": "min(100, protein ÷ protein target × 100). Needs a protein target and logged food.",
    "calories": "100 at target; −2 points per 1% away from the calorie target, floor 0. Only for closed days "
                "with all main meals logged or explicitly skipped (otherwise intake is incomplete).",
    "hydration": "min(100, plain water ÷ water target × 100). Other beverages do not count as plain water.",
    "food_quality": "60% fibre (min(1, fibre ÷ fibre target)) + 40% sugary drinks (100% with none, −50% per sugary "
                    "drink, floor 0). Needs a fibre target.",
    "workout": "Planned & completed = 100, partial = 60, skipped as 'avoidable' or 'unknown' = 0. Rest days, "
               "justified skips and days with no plan are not scored.",
    "sleep": "WHOOP sleep performance (hours asleep ÷ sleep need) for the night before this day.",
    "recovery": "WHOOP recovery % (an outcome, shown for context; not a behaviour score).",
    "overall": "Unweighted mean of the behaviour scores that could be computed today (protein, calories, hydration, "
               "food quality, workout, sleep). Missing categories are excluded, never counted as 0.",
}


def complete_intake(s) -> bool:
    if not s["day"] or s["day"]["status"] != "closed":
        return False
    for m in MAIN_MEALS:
        if m not in s["meals_logged"] and s["meal_status"].get(m, {}).get("status") not in ("skipped",):
            return False
    return True


def daily_scores(s) -> dict:
    t, tg = s["totals"], s["targets"]
    sc = {}

    def target(k):
        return tg.get(k, {}).get("value")
    if t and t["food_entries"] and target("protein_g") and t["protein_g"] is not None:
        sc["protein"] = min(100, round(t["protein_g"] / target("protein_g") * 100))
    if t and target("kcal") and t["kcal"] is not None and complete_intake(s):
        dev = abs(t["kcal"] - target("kcal")) / target("kcal") * 100
        sc["calories"] = max(0, round(100 - 2 * dev))
    if t and target("water_ml") and (t["water_entries"] or (s["day"] and s["day"]["status"] == "closed")):
        sc["hydration"] = min(100, round(t["water_ml"] / target("water_ml") * 100))
    if t and t["food_entries"] and target("fibre_g") and t["fibre_g"] is not None:
        fibre_part = min(1, t["fibre_g"] / target("fibre_g"))
        sugar_part = max(0, 1 - 0.5 * t["sugary_drinks"])
        sc["food_quality"] = round(100 * (0.6 * fibre_part + 0.4 * sugar_part))
    scored_w = []
    for w in s["workouts"]:
        if w["status"] == "completed":
            scored_w.append(100)
        elif w["status"] == "partial":
            scored_w.append(60)
        elif w["status"] == "skipped" and w["skip_judgement"] in ("avoidable", "unknown", None):
            scored_w.append(0)
        elif w["status"] == "planned" and s["day"] and s["day"]["status"] == "closed":
            scored_w.append(0)
    if scored_w:
        sc["workout"] = round(sum(scored_w) / len(scored_w))
    sp = s["whoop"].get("sleep_perf")
    if sp:
        sc["sleep"] = round(min(100, sp["value"]))
    rec = s["whoop"].get("recovery")
    behaviour = [v for k, v in sc.items() if k in ("protein", "calories", "hydration", "food_quality", "workout", "sleep")]
    if len(behaviour) >= 2:
        sc["overall"] = round(sum(behaviour) / len(behaviour))
    if rec:
        sc["recovery"] = round(rec["value"])
    return sc


# ------------------------------------------------------------------ findings (Part 26.7) — evidence only
def findings(s) -> dict:
    """Return {'improve': [...], 'went_well': [...], 'notes': [...]} — each improve item has
    rank, area, what, why, instead, tomorrow. Only data-supported items are produced."""
    t, tg, tm = s["totals"] or {}, s["targets"], s["timing"]
    improve, good, notes = [], [], []

    def target(k):
        return tg.get(k, {}).get("value")
    has_food = bool(t.get("food_entries"))
    complete = complete_intake(s)
    # protein
    if has_food and target("protein_g") and t.get("protein_g") is not None:
        ratio = t["protein_g"] / target("protein_g")
        if ratio < 0.8:
            short = target("protein_g") - t["protein_g"]
            improve.append({"weight": 90, "area": "Nutrition — protein",
                            "what": f"Protein ~{t['protein_g']:.0f} g vs target {target('protein_g'):.0f} g "
                                    f"({ratio:.0%}); about {short:.0f} g short.",
                            "why": "Protein intake that consistently falls short limits muscle retention/gain and "
                                   "satiety, whatever the goal.",
                            "instead": "Anchor each main meal on a protein source (25–40 g).",
                            "tomorrow": f"Add ~{short:.0f} g protein, e.g. at breakfast or the meal that was lowest."})
        elif ratio >= 0.95:
            good.append(f"Protein target met (~{t['protein_g']:.0f} g of {target('protein_g'):.0f} g).")
    elif has_food and not target("protein_g"):
        notes.append("Protein target not set yet — protein can't be judged against a goal.")
    # protein distribution
    meals = {k: v for k, v in s["per_meal"].items() if k != "beverages"}
    if has_food and t.get("protein_g") and t["protein_g"] > 30 and len(meals) >= 2:
        top = max(meals.items(), key=lambda kv: kv[1]["protein_g"])
        if top[1]["protein_g"] / t["protein_g"] > 0.6:
            improve.append({"weight": 45, "area": "Nutrition — protein distribution",
                            "what": f"{top[1]['protein_g'] / t['protein_g']:.0%} of the day's protein came at "
                                    f"{top[0].replace('_', ' ')}.",
                            "why": "Spreading protein over 3–4 feedings supports muscle protein synthesis better "
                                   "than one large dose.",
                            "instead": "Move part of that protein into the earlier meals.",
                            "tomorrow": "Aim for ≥25 g protein in the first meal."})
    # calories
    if complete and target("kcal") and t.get("kcal") is not None:
        dev = (t["kcal"] - target("kcal")) / target("kcal")
        rng = f"(estimated range {t['kcal_low']:.0f}–{t['kcal_high']:.0f})" if t.get("kcal_low") else ""
        if dev > 0.10:
            improve.append({"weight": 85, "area": "Nutrition — calories",
                            "what": f"~{t['kcal']:.0f} kcal {rng} vs target {target('kcal'):.0f} (+{dev:.0%}).",
                            "why": "Repeated surpluses above target slow fat loss / drive faster-than-planned gain. "
                                   "One day does not decide progress; the weekly average does.",
                            "instead": "Identify the 1–2 highest-calorie items below and trim or swap one.",
                            "tomorrow": "Keep the same structure but swap the single largest discretionary item."})
        elif dev < -0.25:
            improve.append({"weight": 70, "area": "Nutrition — under-eating",
                            "what": f"~{t['kcal']:.0f} kcal {rng} vs target {target('kcal'):.0f} ({dev:.0%}).",
                            "why": "Large deficits hurt training quality, recovery and adherence and raise rebound "
                                   "eating risk.",
                            "instead": "Add a planned, protein-rich meal or snack.",
                            "tomorrow": "Plan meals so intake lands within ±10% of target."})
        elif abs(dev) <= 0.10:
            good.append(f"Calories within ±10% of target (~{t['kcal']:.0f} kcal).")
    elif has_food and not complete:
        notes.append("Calorie total is provisional: the day isn't closed or a main meal is unlogged.")
    # sugary drinks
    sug = [b for b in s["beverages"] if b["category"] in SUGARY]
    if sug:
        kc = sum(b["kcal"] or 0 for b in sug)
        sg = sum(b["sugar_g"] or 0 for b in sug)
        improve.append({"weight": 60 + 10 * min(3, len(sug)), "area": "Beverages — sugary drinks",
                        "what": f"{len(sug)} sugary drink(s): " + ", ".join(b["name"] for b in sug) +
                                f" — ~{kc:.0f} kcal and ~{sg:.0f} g sugar with no protein or fibre.",
                        "why": "Liquid sugar adds calories without fullness; it's usually the easiest intake to cut.",
                        "instead": "A zero-sugar version, sparkling water with lime, or buttermilk (chaas).",
                        "tomorrow": "Replace one sugary drink with a zero-sugar option."})
    elif s["beverages"]:
        good.append("No sugary soft drinks or juices.")
    # water
    if target("water_ml") and (t.get("water_entries") or (s["day"] and s["day"]["status"] == "closed")):
        ratio = (t.get("water_ml") or 0) / target("water_ml")
        if ratio < 0.75:
            improve.append({"weight": 65, "area": "Hydration",
                            "what": f"Plain water {t.get('water_ml', 0) / 1000:.2f} L of {target('water_ml') / 1000:.1f} L "
                                    f"target ({ratio:.0%}).",
                            "why": "Low fluid intake can worsen perceived fatigue, training output and appetite control.",
                            "instead": "Front-load water: a bottle within an hour of waking and one with each meal.",
                            "tomorrow": f"Hit {target('water_ml') / 2000:.1f} L by mid-afternoon."})
        elif ratio >= 0.95:
            good.append(f"Water target reached ({t['water_ml'] / 1000:.2f} L).")
    elif s["day"] and not t.get("water_entries"):
        notes.append("No plain water logged — unknown, not assumed zero.")
    # fibre
    if has_food and target("fibre_g") and t.get("fibre_g") is not None:
        if t["fibre_g"] < 0.6 * target("fibre_g"):
            improve.append({"weight": 50, "area": "Nutrition — fibre / vegetables",
                            "what": f"Fibre ~{t['fibre_g']:.0f} g vs target {target('fibre_g'):.0f} g.",
                            "why": "Fibre (vegetables, fruit, legumes, whole grains) supports fullness, digestion and "
                                   "cardiometabolic health.",
                            "instead": "Add a bowl of salad or sabzi, a fruit, or dal/chana to one meal.",
                            "tomorrow": "Add one vegetable serving and one fruit."})
        elif t["fibre_g"] >= target("fibre_g"):
            good.append(f"Fibre target met (~{t['fibre_g']:.0f} g).")
    # meal timing vs bedtime
    if tm.get("last_intake_to_bed_h") is not None:
        last_kcal = 0
        if s["foods"]:
            lastf = s["foods"][-1]
            last_kcal = sum(f["kcal"] or 0 for f in s["foods"] if f["meal_category"] == lastf["meal_category"])
        if tm["last_intake_to_bed_h"] < 2 and last_kcal >= 400:
            improve.append({"weight": 55, "area": "Meal timing",
                            "what": f"Last meal ({clock(tm['last_intake'])}, ~{last_kcal:.0f} kcal) was "
                                    f"{tm['last_intake_to_bed_h'] * 60:.0f} min before sleep ({clock(tm['bedtime'])}, "
                                    f"from {tm['bedtime_source']}).",
                            "why": "Large meals shortly before sleep are associated with poorer sleep quality in some "
                                   "people; your own data will show whether it matters for you.",
                            "instead": "Finish the main meal 2–3 h before sleep, or make the late meal smaller.",
                            "tomorrow": "Try to finish dinner ≥2 h before your planned sleep time."})
        elif tm["last_intake_to_bed_h"] >= 2.5:
            good.append(f"Last meal finished {tm['last_intake_to_bed_h']:.1f} h before sleep.")
    if tm.get("last_caffeine_to_bed_h") is not None and tm["last_caffeine_to_bed_h"] < 8:
        improve.append({"weight": 40, "area": "Caffeine timing",
                        "what": f"Last caffeine at {clock(tm['last_caffeine'])}, {tm['last_caffeine_to_bed_h']:.1f} h "
                                "before sleep.",
                        "why": "Caffeine's half-life is roughly 4–6 h; intake within ~8 h of sleep can reduce "
                               "sleep quality.",
                        "instead": "Keep caffeine to the first half of your waking day.",
                        "tomorrow": "Last tea/coffee/cola at least 8 h before planned sleep."})
    if tm.get("longest_gap_h") and tm["longest_gap_h"] >= 7:
        improve.append({"weight": 35, "area": "Meal pattern",
                        "what": f"A {tm['longest_gap_h']:.0f}-hour gap between intakes.",
                        "why": "Long gaps often lead to oversized late meals and unplanned snacking.",
                        "instead": "Insert a planned protein snack mid-way.",
                        "tomorrow": "Keep gaps under ~5–6 h while awake."})
    # workouts
    for w in s["workouts"]:
        if w["status"] == "completed":
            good.append(f"Workout completed: {w['workout_type']}" +
                        (f", {w['duration_min']:.0f} min" if w["duration_min"] else "") + ".")
        elif w["status"] == "skipped":
            j = w["skip_judgement"] or "unknown"
            if j == "avoidable":
                improve.append({"weight": 75, "area": "Training",
                                "what": f"Planned {w['workout_type']} skipped ({w['skip_reason'] or 'no reason given'}).",
                                "why": "Consistency across weeks drives strength and physique change more than any "
                                       "single session.",
                                "instead": "On low-motivation days, do a shortened 'minimum session' (20–30 min).",
                                "tomorrow": "Schedule the session at a fixed time and keep it short if needed."})
            else:
                notes.append(f"Planned {w['workout_type']} skipped — reason judged {j}"
                             f"{': ' + w['skip_reason'] if w['skip_reason'] else ''}.")
        elif w["status"] == "planned" and s["day"] and s["day"]["status"] == "closed":
            notes.append(f"Planned {w['workout_type']} has no completion record (unknown whether done).")
    # sleep before this day
    asl = s["whoop"].get("asleep_min")
    if asl:
        need = s["whoop"].get("need_min", {}).get("value")
        if asl["value"] < 360:
            improve.append({"weight": 80, "area": "Sleep",
                            "what": f"Slept {hm(asl['value'])} before this day" +
                                    (f" (WHOOP sleep need {hm(need)})." if need else "."),
                            "why": "Short sleep reduces recovery, training quality and appetite regulation "
                                   "(more cravings, larger portions).",
                            "instead": "Protect a fixed sleep window long enough for 7+ h asleep.",
                            "tomorrow": "Set a lights-out time and stop eating ~2 h before it."})
        elif asl["value"] >= 420:
            good.append(f"Slept {hm(asl['value'])} before this day.")
    improve.sort(key=lambda x: -x["weight"])
    for i, x in enumerate(improve, 1):
        x["rank"] = i
    return {"improve": improve, "went_well": good, "notes": notes}
