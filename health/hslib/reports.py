"""Daily report + journal, weekly report + behaviour scorecard, monthly transformation report.

Reports are deterministic summaries of stored records. Coaching judgement written by the assistant is passed in
as `coach` (dict) and stored alongside, clearly separated from the computed numbers.
"""
from __future__ import annotations

import datetime as dt
import json

from .analysis import day_summary, daily_scores, findings, SCORE_METHOD, complete_intake, bedtime_for
from .db import insert, get_targets
from .intake import SUGARY
from .util import clock_stats, DATA_DIR, clock, hm, fmt, md_table, mean, median, utcnow_str, jdump, minutes_after_noon, \
    mins_to_clock_after_noon

CONF = {"high": "H", "medium": "M", "low": "L"}
VER = {"estimated": "est.", "reference": "ref.", "label_verified": "✔ label"}


def _save(con, kind, start, end, md, data, coach=None):
    prev = con.execute("SELECT MAX(version) FROM reports WHERE kind=? AND period_start=? AND period_end=?",
                       (kind, start, end)).fetchone()[0]
    ver = (prev or 0) + 1
    folder = DATA_DIR / "reports" / kind
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{start}.md" if start == end else f"{start}_to_{end}.md"
    path = folder / name
    path.write_text(md, encoding="utf-8")
    insert(con, "reports", {"kind": kind, "period_start": start, "period_end": end, "version": ver,
                            "file_path": str(path), "content_md": md, "data_json": jdump(data),
                            "coach_notes": jdump(coach) if coach else None})
    con.commit()
    return path, ver


def _w(s, key, unit="", n=0):
    v = s["whoop"].get(key)
    if not v:
        return "not available"
    val = v["value"]
    txt = hm(val) if key.endswith("_min") else fmt(val, n, unit)
    return txt + (" (screenshot)" if v["source"] == "whoop_screenshot" else "")


def _vs_base(s, key, unit="", n=0):
    v, b = s["whoop"].get(key), s["baselines"].get(key)
    if not v or not b:
        return ""
    diff = v["value"] - b["median"]
    if key.endswith("_min"):
        return f" ({'+' if diff >= 0 else '−'}{hm(abs(diff))} vs 30-day median {hm(b['median'])})"
    return f" ({diff:+.{n}f}{unit} vs 30-day median {b['median']:.{n}f}{unit})"


# ------------------------------------------------------------------ daily
def daily_report(con, day_id, coach: dict | None = None, save=True):
    s = day_summary(con, day_id)
    if not s["day"]:
        raise ValueError(f"Day {day_id} was never opened")
    t, tg, tm = s["totals"], s["targets"], s["timing"]
    sc = daily_scores(s)
    fnd = findings(s)
    coach = coach or {}
    d = s["day"]
    status = "closed" if d["status"] == "closed" else "OPEN (provisional)"
    dates = sorted({d["wake_ts_local"][:10]} | {x["ts_local"][:10] for x in s["foods"] + s["beverages"]})
    L = [f"# Daily report — active day {day_id}", "",
         f"_Status: {status}. Calendar dates covered: {', '.join(dates)}. Woke {clock(d['wake_ts_local'])} "
         f"({d['wake_source']}). Bedtime: {clock(tm['bedtime']) + ' (' + tm['bedtime_source'] + ')' if tm['bedtime'] else 'not recorded'}. "
         f"Nutrition values are estimates unless marked ✔ label._", ""]
    # A overview
    mains = [m for m in s["meals_logged"] if "snack" not in m and m not in ("dessert",)]
    snacks = [f for f in s["foods"] if "snack" in f["meal_category"] or f["meal_category"] == "dessert"]
    w = s["weights"][0] if s["weights"] else None
    L += ["## A. Overview", "", md_table(["Item", "Value"], [
        ["Morning weight", f"{w['weight']:g} {w['unit']} ({_weigh_cond(w)})" if w else "not recorded"],
        ["Meals / snacks / beverages", f"{len(mains)} meals · {len(snacks)} snack items · "
                                       f"{t['other_bev_count']} non-water drinks"],
        ["Estimated calories", _kcal(t)], ["Protein", _vs(t["protein_g"], tg, "protein_g", " g")],
        ["Plain water", _vs(t["water_ml"] / 1000 if t["water_entries"] else None, tg, "water_ml", " L", 2, 1000)],
        ["WHOOP recovery", _w(s, "recovery", "%") + _vs_base(s, "recovery", "%")],
        ["Sleep before this day", _w(s, "asleep_min") + _vs_base(s, "asleep_min")],
        ["Day strain", _w(s, "strain", "", 1)],
        ["Workout", "; ".join(f"{x['workout_type']} — {x['status']}" for x in s["workouts"]) or
                    ("WHOOP: " + ", ".join(f"{x['activity']} {x['duration_min']:.0f} min" for x in s["whoop_workouts"])
                     if s["whoop_workouts"] else "none recorded")],
    ]), ""]
    # B timeline
    L += ["## B. Food & drink timeline", ""]
    rows = []
    for e in sorted(s["foods"] + s["beverages"], key=lambda x: x["ts_utc"]):
        if "food_name" in e:
            rows.append([clock(e["ts_local"]), e["meal_category"].replace("_", " "), e["food_name"],
                         e["portion"] or (f"{e['quantity']:g} {e['unit'] or ''}" if e["quantity"] else "?"),
                         _range(e), fmt(e["protein_g"], 0, " g"),
                         f"{CONF.get(e['confidence'], '?')} · {VER.get(e['verification'], e['verification'])}"
                         + (f" · {e['notes']}" if e["notes"] else "")])
        else:
            rows.append([clock(e["ts_local"]), "drink" if e["category"] != "water" else "water", e["name"],
                         f"{e['volume_ml']:.0f} ml" if e["volume_ml"] else "?", fmt(e["kcal"], 0),
                         fmt(e["protein_g"], 0, " g") if e["protein_g"] else "—",
                         f"{CONF.get(e['confidence'], '?')} · {VER.get(e['verification'], '')}" +
                         (f" · caffeine {e['caffeine_mg']:.0f} mg" if e["caffeine_mg"] else "") +
                         (f" · sugar {e['sugar_g']:.0f} g" if e["sugar_g"] else "")])
    L += [md_table(["Time", "Meal", "Item", "Quantity", "kcal", "Protein", "Confidence / notes"], rows) if rows
          else "_Nothing logged._", ""]
    ms = [f"{k.replace('_', ' ')}: {v['status']}" for k, v in s["meal_status"].items()]
    if ms:
        L += ["Meal status notes: " + "; ".join(ms), ""]
    if s["after_midnight_foods"]:
        L += [f"{len(s['after_midnight_foods'])} item(s) were eaten after midnight and are counted in this waking day.", ""]
    # C nutrition
    L += ["## C. Nutrition summary", "", md_table(["Nutrient", "Total", "Target"], [
        ["Calories", _kcal(t), _tg(tg, "kcal", " kcal")], ["Protein", fmt(t["protein_g"], 0, " g"), _tg(tg, "protein_g", " g")],
        ["Carbohydrates", fmt(t["carbs_g"], 0, " g"), _tg(tg, "carbs_g", " g")],
        ["Fat", fmt(t["fat_g"], 0, " g"), _tg(tg, "fat_g", " g")], ["Fibre", fmt(t["fibre_g"], 0, " g"), _tg(tg, "fibre_g", " g")],
        ["Sugar (total)", fmt(t["sugar_g"], 0, " g"), "—"], ["Sodium", fmt(t["sodium_mg"], 0, " mg"), "—"]]), "",
        f"Item sources: {t['items_verified']} label-verified, {t['items_reference']} reference-table, "
        f"{t['items_estimated']} estimated. {'Some foods have no calorie estimate yet.' if t['food_missing_kcal'] else ''}", ""]
    if s["per_meal"]:
        L += ["Protein by meal: " + ", ".join(f"{k.replace('_', ' ')} {v['protein_g']:.0f} g" for k, v in
                                               sorted(s["per_meal"].items(), key=lambda kv: kv[1]["first_ts"])), ""]
    # D hydration
    L += ["## D. Hydration", "", md_table(["Item", "Value"], [
        ["Plain water", f"{t['water_ml'] / 1000:.2f} L in {t['water_entries']} entries" if t["water_entries"] else "none logged"],
        ["Other beverages", f"{t['other_bev_count']} drinks, {t['other_bev_ml'] / 1000:.2f} L, ~{t['bev_kcal']:.0f} kcal"],
        ["Sugary soft drinks / juices / energy drinks", t["sugary_drinks"]], ["Diet / zero-sugar drinks", t["diet_drinks"]],
        ["Caffeine", f"~{t['caffeine_mg']:.0f} mg" + (f", last at {clock(tm['last_caffeine'])}" if tm["last_caffeine"] else "")],
        ["Alcohol", t["alcohol_drinks"] or 0]]), ""]
    # E whoop
    L += ["## E. WHOOP", "", md_table(["Metric", "Value"], [
        ["Recovery", _w(s, "recovery", "%") + _vs_base(s, "recovery", "%")],
        ["HRV", _w(s, "hrv", " ms") + _vs_base(s, "hrv", " ms")], ["Resting HR", _w(s, "rhr", " bpm") + _vs_base(s, "rhr", " bpm")],
        ["Sleep (asleep)", _w(s, "asleep_min") + _vs_base(s, "asleep_min")], ["Sleep need", _w(s, "need_min")],
        ["Sleep performance", _w(s, "sleep_perf", "%")], ["Sleep consistency", _w(s, "consistency", "%")],
        ["Day strain", _w(s, "strain", "", 1) + _vs_base(s, "strain", "", 1)]]), ""]
    # F exercise
    L += ["## F. Exercise", ""]
    if s["workouts"] or s["whoop_workouts"]:
        for x in s["workouts"]:
            L.append(f"- **{x['workout_type']}** — {x['status']}" + (f", {x['duration_min']:.0f} min" if x["duration_min"] else "")
                     + (f", RPE {x['rpe']:g}" if x["rpe"] else "") + (f". Skip reason: {x['skip_reason']} ({x['skip_judgement']})" if x["skip_reason"] else ""))
            for st in x["sets"]:
                if st["reps"] is None and st["weight_kg"] is None:
                    L.append(f"  - {st['exercise']}" + (f": {st['notes']}" if st["notes"] else ""))
                    continue
                L.append(f"  - {st['exercise']}" + (f" set {st['set_no']}" if st["set_no"] else "")
                         + f": {fmt(st['reps'], 0)} reps × {fmt(st['weight_kg'], 1, ' kg')}"
                         + (f" @RPE {st['rpe']:g}" if st["rpe"] else ""))
        for x in s["whoop_workouts"]:
            L.append(f"- WHOOP: {x['activity']} at {clock(x['start_local'])}, {x['duration_min']:.0f} min, strain {x['strain']:.1f}, "
                     f"avg HR {x['avg_hr']:.0f}")
    else:
        L.append("No workout recorded.")
    L.append("")
    # scores
    L += ["## Daily scorecard", "", md_table(["Category", "Score", "How it's calculated"],
                                            [[k.replace("_", " ").title(), sc.get(k, "n/a"), SCORE_METHOD[k]]
                                             for k in SCORE_METHOD]), ""]
    # G/H/I/J + what could I have done better
    went = coach.get("went_well") or fnd["went_well"]
    L += ["## G. What went well", ""] + ([f"- {x}" for x in went] or ["- Not enough logged information to judge."]) + [""]
    L += ["## H. What could I have done better? (ranked)", ""]
    imp = fnd["improve"]
    if imp:
        for x in imp:
            L += [f"**{x['rank']}. {x['area']}** — {x['what']}", f"   - Why it matters: {x['why']}",
                  f"   - Better choice: {x['instead']}", f"   - Tomorrow: {x['tomorrow']}", ""]
    else:
        L += ["No problems are supported by the logged data.", ""]
    if coach.get("improve"):
        L += ["Coach's additional observations:", ""] + [f"- {x}" for x in coach["improve"]] + [""]
    if fnd["notes"]:
        L += ["Data caveats: " + " ".join(fnd["notes"]), ""]
    if coach.get("recommendations"):
        L += ["## I. Personalised recommendations", ""] + [f"- {x}" for x in coach["recommendations"]] + [""]
    tmr = coach.get("tomorrow") or _default_tomorrow(imp)
    L += ["## J. Tomorrow's priorities", "", md_table(["Area", "Action"],
                                                     [[k.title(), v] for k, v in tmr.items()]), ""]
    md = "\n".join(L)
    data = {"scores": sc, "totals": t, "findings": fnd, "timing": tm, "coach": coach}
    if save:
        path, ver = _save(con, "daily", day_id, day_id, md, data, coach)
        con.execute("UPDATE active_days SET report_stale=0 WHERE day_id=?", (day_id,))
        build_journal(con, day_id, coach.get("journal") if coach else None)
        con.commit()
        return md, path
    return md, None


def _default_tomorrow(imp):
    keys = {"nutrition": ("Nutrition",), "hydration": ("Hydration",), "workout": ("Training",),
            "recovery": ("Sleep", "Meal timing", "Caffeine"), "habit": ("Beverages", "Meal pattern")}
    out = {}
    for k, areas in keys.items():
        hit = next((x for x in imp if x["area"].startswith(areas)), None)
        out[k] = hit["tomorrow"] if hit else "No specific change needed from today's data."
    return out


def _weigh_cond(w):
    parts = [w["context"]]
    if w["washroom"] and w["washroom"] != "unknown":
        parts.append("after washroom" if w["washroom"] == "yes" else "before washroom")
    if w["pre_tea_cups"]:
        parts.append(f"after {w['pre_tea_cups']:g} cup(s) tea")
    if w["pre_water_ml"]:
        parts.append(f"after ~{w['pre_water_ml']:.0f} ml water")
    if w["pre_tea_cups"] == 0 and w["pre_water_ml"] == 0:
        parts.append("nothing consumed beforehand")
    return ", ".join(parts)


def _kcal(t):
    if t["kcal"] is None:
        return "—"
    if t.get("kcal_low") is not None and t.get("kcal_high") is not None:
        return f"~{t['kcal']:,.0f} kcal (range {t['kcal_low']:,.0f}–{t['kcal_high']:,.0f})"
    return f"~{t['kcal']:,.0f} kcal"


def _range(e):
    if e["kcal"] is None:
        return "?"
    if e["kcal_low"] is not None and e["kcal_high"] is not None and e["kcal_low"] != e["kcal_high"]:
        return f"{e['kcal']:.0f} ({e['kcal_low']:.0f}–{e['kcal_high']:.0f})"
    return f"{e['kcal']:.0f}"


def _tg(tg, k, unit):
    v = tg.get(k, {}).get("value")
    return fmt(v, 0, unit) if v else "not set"


def _vs(val, tg, k, unit, n=0, div=1):
    tv = tg.get(k, {}).get("value")
    if val is None:
        return "not logged"
    s = fmt(val, n, unit)
    return f"{s} of {fmt(tv / div, n, unit)} ({val / (tv / div):.0%})" if tv else s


# ------------------------------------------------------------------ journal (Part 25)
def build_journal(con, day_id, reflection: str | None = None):
    s = day_summary(con, day_id)
    if not s["day"]:
        raise ValueError(f"No day {day_id}")
    d, t, tm = s["day"], s["totals"], s["timing"]
    P = [f"# Journal — {dt.date.fromisoformat(day_id):%A, %d %B %Y}", ""]
    # morning
    m = [f"The day started at {clock(d['wake_ts_local'])} (wake time from {d['wake_source']})."]
    asl = s["whoop"].get("asleep_min")
    if asl:
        m.append(f"WHOOP recorded {hm(asl['value'])} of sleep beforehand"
                 + (f" with {s['whoop']['recovery']['value']:.0f}% recovery" if s["whoop"].get("recovery") else "")
                 + (f", HRV {s['whoop']['hrv']['value']:.0f} ms and resting HR {s['whoop']['rhr']['value']:.0f} bpm"
                    if s["whoop"].get("hrv") and s["whoop"].get("rhr") else "") + ".")
    else:
        m.append("No WHOOP sleep/recovery data is available for this day yet.")
    morning_bev = [b for b in s["beverages"] if _hours(d["wake_ts_local"], b["ts_local"]) <= 1.5]
    if morning_bev:
        m.append("Shortly after waking: " + ", ".join(_bev_phrase(b) for b in morning_bev) + ".")
    if s["weights"]:
        w = s["weights"][0]
        m.append(f"Morning weight was {w['weight']:g} {w['unit']} at {clock(w['ts_local'])} ({_weigh_cond(w)}).")
    else:
        m.append("No body weight was recorded.")
    for o in s["observations"]:
        if o["category"] in ("energy", "mood", "soreness", "fatigue", "stress") and _hours(d["wake_ts_local"], o["ts_local"]) < 4:
            m.append(f"Morning {o['category']}: {_obs(o)}.")
    P += ["## Morning", "", " ".join(m), ""]
    # through the day
    lines = []
    for e in sorted(s["foods"] + s["beverages"] + s["supplements"], key=lambda x: x["ts_utc"]):
        if e in morning_bev:
            continue
        if "food_name" in e:
            lines.append(f"- {clock(e['ts_local'])} — {e['meal_category'].replace('_', ' ')}: {e['food_name']}"
                         + (f" ({e['portion']})" if e["portion"] else "")
                         + (f" — ~{e['kcal']:.0f} kcal, {e['protein_g']:.0f} g protein" if e["kcal"] is not None and e["protein_g"] is not None else "")
                         + f" [{e['confidence']} confidence]" + (f". {e['notes']}" if e["notes"] else ""))
        elif "category" in e:
            lines.append(f"- {clock(e['ts_local'])} — {_bev_phrase(e)}")
        else:
            lines.append(f"- {clock(e['ts_local'])} — supplement: {e['name']}" + (f" {e['dose']:g} {e['dose_unit'] or ''}" if e["dose"] else ""))
    for w in s["workouts"]:
        lines.append(f"- {clock(w['ts_local']) if w['ts_local'] else '—'} — workout: {w['workout_type']} ({w['status']}"
                     + (f", {w['duration_min']:.0f} min" if w["duration_min"] else "") + (f", RPE {w['rpe']:g}" if w["rpe"] else "") + ")"
                     + (f" — {w['notes']}" if w["notes"] else ""))
    for o in s["observations"]:
        if not (o["category"] in ("energy", "mood", "soreness", "fatigue", "stress") and _hours(d["wake_ts_local"], o["ts_local"]) < 4):
            lines.append(f"- {clock(o['ts_local'])} — {o['category']}: {_obs(o)}")
    P += ["## Through the day", ""] + (lines or ["Nothing else was logged."]) + [""]
    skipped = [k for k, v in s["meal_status"].items() if v["status"] == "skipped"]
    if skipped:
        P += ["Meals deliberately skipped: " + ", ".join(x.replace("_", " ") for x in skipped) + ".", ""]
    # night & totals
    n = []
    if t["food_entries"]:
        n.append(f"In total I ate an estimated {_kcal(t)} with ~{t['protein_g'] or 0:.0f} g protein, "
                 f"{t['carbs_g'] or 0:.0f} g carbohydrate, {t['fat_g'] or 0:.0f} g fat and {t['fibre_g'] or 0:.0f} g fibre.")
    n.append(f"Plain water: {t['water_ml'] / 1000:.2f} L." if t["water_entries"] else "Plain water was not logged.")
    if t["other_bev_count"]:
        n.append(f"Other drinks: {t['other_bev_count']} ({t['sugary_drinks']} sugary, {t['diet_drinks']} zero-sugar), "
                 f"caffeine ~{t['caffeine_mg']:.0f} mg.")
    if s["after_midnight_foods"]:
        n.append(f"I ate after midnight ({', '.join(f['food_name'] for f in s['after_midnight_foods'])}).")
    if s["whoop"].get("strain"):
        n.append(f"WHOOP day strain was {s['whoop']['strain']['value']:.1f}.")
    if tm["bedtime"]:
        n.append(f"Sleep began around {clock(tm['bedtime'])} ({tm['bedtime_source']}).")
    P += ["## Night & totals", "", " ".join(n), ""]
    fnd = findings(s)
    if fnd["went_well"] or fnd["improve"]:
        P += ["## Coaching feedback", ""]
        if fnd["went_well"]:
            P.append("Went well: " + " ".join(fnd["went_well"]))
        if fnd["improve"]:
            P.append("Main opportunity: " + fnd["improve"][0]["what"] + " " + fnd["improve"][0]["tomorrow"])
        P.append("")
    old = con.execute("SELECT * FROM journal_entries WHERE day_id=?", (day_id,)).fetchone()
    if reflection is None and old is not None:
        reflection = old["coach_notes"]
    if reflection:
        P += ["## Reflection", "", reflection, ""]
    content = "\n".join(P)
    ver = (old["version"] + 1) if old else 1
    if old and old["content_md"] == content:
        return content
    con.execute("INSERT INTO journal_entries(day_id,content_md,coach_notes,version,generated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day_id) DO UPDATE SET content_md=excluded.content_md, coach_notes=excluded.coach_notes, "
                "version=excluded.version, generated_at=excluded.generated_at", (day_id, content, reflection, ver, utcnow_str()))
    con.execute("INSERT INTO journal_versions(day_id,version,content_md,coach_notes,generated_at) VALUES (?,?,?,?,?)",
                (day_id, ver, content, reflection, utcnow_str()))
    folder = DATA_DIR / "journal"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{day_id}.md").write_text(content, encoding="utf-8")
    con.commit()
    return content


def _hours(a, b):
    return (dt.datetime.strptime(b[:19], "%Y-%m-%d %H:%M:%S") - dt.datetime.strptime(a[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600


def _bev_phrase(b):
    s = f"{b['volume_ml']:.0f} ml {b['name'].lower() if b['category'] == 'water' else b['name']}" if b["volume_ml"] else b["name"]
    extra = []
    if b["kcal"]:
        extra.append(f"~{b['kcal']:.0f} kcal")
    if b["sugar_g"]:
        extra.append(f"{b['sugar_g']:.0f} g sugar")
    if b["caffeine_mg"]:
        extra.append(f"{b['caffeine_mg']:.0f} mg caffeine")
    return s + (f" ({', '.join(extra)})" if extra else "")


def _obs(o):
    parts = []
    if o["value_num"] is not None:
        parts.append(f"{o['value_num']:g}/10")
    if o["value_text"]:
        parts.append(o["value_text"])
    if o["notes"]:
        parts.append(o["notes"])
    return " — ".join(parts) or "noted"


# ------------------------------------------------------------------ weekly scorecard (Part 18)
SCORECARD_METHOD = {
    "protein_consistency": "% of days with logged food where protein ≥ 90% of target.",
    "calorie_consistency": "% of complete-intake days within ±10% of the calorie target.",
    "hydration_consistency": "% of days with water logged (or closed) where plain water ≥ 90% of target.",
    "sugary_drinks": "% of logged days with zero sugary drinks.",
    "meal_timing": "% of days where the last intake finished ≥2 h before sleep onset.",
    "caffeine_timing": "% of days with caffeine where the last caffeine was ≥8 h before sleep onset.",
    "workout_consistency": "Completed (+partial×0.6) sessions ÷ planned sessions, or ÷ weekly session target when no "
                           "plans are logged; capped at 100.",
    "sleep_duration": "Mean of min(100, asleep ÷ WHOOP sleep need × 100) across nights with data.",
    "sleep_consistency": "Mean WHOOP sleep-consistency % across nights with data.",
}


def week_days(end_day):
    e = dt.date.fromisoformat(end_day)
    return [(e - dt.timedelta(days=i)).isoformat() for i in range(6, -1, -1)]


def weekly_scorecard(con, end_day):
    days = week_days(end_day)
    summaries = []
    for d in days:
        s = day_summary(con, d)
        summaries.append(s)
    tg = get_targets(con, end_day)
    target = lambda k: tg.get(k, {}).get("value")
    logged = [s for s in summaries if s["day"] and s["totals"]["food_entries"]]
    cats, detail = {}, {}

    def put(key, hits, n):
        if n:
            cats[key] = round(100 * hits / n)
        detail[key] = {"hits": hits, "n": n}
    if target("protein_g"):
        put("protein_consistency", sum(1 for s in logged if (s["totals"]["protein_g"] or 0) >= 0.9 * target("protein_g")), len(logged))
    if target("kcal"):
        comp = [s for s in logged if complete_intake(s)]
        put("calorie_consistency", sum(1 for s in comp if abs((s["totals"]["kcal"] or 0) - target("kcal")) <= 0.1 * target("kcal")), len(comp))
    if target("water_ml"):
        wd = [s for s in summaries if s["day"] and (s["totals"]["water_entries"] or s["day"]["status"] == "closed")]
        put("hydration_consistency", sum(1 for s in wd if s["totals"]["water_ml"] >= 0.9 * target("water_ml")), len(wd))
    bd = [s for s in summaries if s["day"] and (s["beverages"] or s["foods"])]
    put("sugary_drinks", sum(1 for s in bd if s["totals"]["sugary_drinks"] == 0), len(bd))
    mt = [s for s in summaries if s["timing"].get("last_intake_to_bed_h") is not None]
    put("meal_timing", sum(1 for s in mt if s["timing"]["last_intake_to_bed_h"] >= 2), len(mt))
    ct = [s for s in summaries if s["timing"].get("last_caffeine_to_bed_h") is not None]
    put("caffeine_timing", sum(1 for s in ct if s["timing"]["last_caffeine_to_bed_h"] >= 8), len(ct))
    planned = sum(1 for s in summaries for w in s["workouts"] if w["status"] in ("planned", "completed", "partial", "skipped")
                  and not (w["status"] == "skipped" and w["skip_judgement"] == "justified"))
    done = sum(1 if w["status"] == "completed" else 0.6 if w["status"] == "partial" else 0
               for s in summaries for w in s["workouts"])
    whoop_sessions = sum(len(s["whoop_workouts"]) for s in summaries)
    sessions_target = target("workouts_per_week")
    if planned:
        cats["workout_consistency"] = min(100, round(100 * done / planned))
        detail["workout_consistency"] = {"done": done, "planned": planned}
    elif sessions_target:
        done_any = done or whoop_sessions
        cats["workout_consistency"] = min(100, round(100 * done_any / sessions_target))
        detail["workout_consistency"] = {"done": done_any, "target": sessions_target}
    detail["whoop_workouts"] = whoop_sessions
    sl = [(s["whoop"]["asleep_min"]["value"], s["whoop"].get("need_min", {}).get("value")) for s in summaries
          if s["whoop"].get("asleep_min")]
    sl = [(a, n) for a, n in sl if n]
    if sl:
        cats["sleep_duration"] = round(mean([min(100, a / n * 100) for a, n in sl]))
        detail["sleep_duration"] = {"n": len(sl), "mean_asleep_min": round(mean([a for a, _ in sl]))}
    cs = [s["whoop"]["consistency"]["value"] for s in summaries if s["whoop"].get("consistency")]
    if cs:
        cats["sleep_consistency"] = round(mean(cs))
        detail["sleep_consistency"] = {"n": len(cs)}
    rec = [s["whoop"]["recovery"]["value"] for s in summaries if s["whoop"].get("recovery")]
    return {"days": days, "scores": cats, "detail": detail, "summaries": summaries,
            "recovery_mean": mean(rec), "recovery_n": len(rec), "logged_days": len(logged)}


def weekly_report(con, end_day, coach=None, save=True):
    sc = weekly_scorecard(con, end_day)
    prev_end = (dt.date.fromisoformat(end_day) - dt.timedelta(days=7)).isoformat()
    prev = weekly_scorecard(con, prev_end)
    S = sc["summaries"]
    L = [f"# Weekly review & behaviour scorecard — {sc['days'][0]} to {sc['days'][-1]}", "",
         f"_Days with food logged: {sc['logged_days']}/7. WHOOP-scored days: {sc['recovery_n']}/7. "
         "Categories with no data are shown as n/a — missing data is never scored as poor behaviour._", ""]
    rows = []
    for k, method in SCORECARD_METHOD.items():
        v, pv = sc["scores"].get(k), prev["scores"].get(k)
        ch = "" if v is None or pv is None else f"{v - pv:+d}"
        n = sc["detail"].get(k, {}).get("n")
        rows.append([k.replace("_", " ").title(), "n/a" if v is None else v, "n/a" if pv is None else pv, ch,
                     "" if n is None else n, method])
    L += ["## Scorecard (0–100)", "", md_table(["Category", "This week", "Last week", "Change", "Days counted", "Definition"], rows), ""]
    # nutrition averages
    logged = [s for s in S if s["day"] and s["totals"]["food_entries"]]
    comp = [s for s in logged if complete_intake(s)]
    L += ["## Nutrition", "", md_table(["Metric", "Value"], [
        ["Days with food logged", len(logged)], ["Complete-intake days (used for calories)", len(comp)],
        ["Average calories (complete days)", fmt(mean([s["totals"]["kcal"] for s in comp]), 0, " kcal")],
        ["Average protein (logged days)", fmt(mean([s["totals"]["protein_g"] for s in logged]), 0, " g")],
        ["Average fibre", fmt(mean([s["totals"]["fibre_g"] for s in logged]), 0, " g")],
        ["Average plain water", fmt(mean([s["totals"]["water_ml"] / 1000 for s in S if s["day"] and s["totals"]["water_entries"]]), 2, " L")],
        ["Sugary drinks (total)", sum(s["totals"]["sugary_drinks"] for s in S if s["totals"])],
        ["Average caffeine", fmt(mean([s["totals"]["caffeine_mg"] for s in S if s["day"] and s["beverages"]]), 0, " mg")],
        ["Days eating after midnight", sum(1 for s in S if s["after_midnight_foods"])],
        ["Median last intake", clock_stats([s["timing"]["last_intake"] for s in S])[0]]]), ""]
    # recovery
    W = [s["whoop"] for s in S]
    L += ["## Sleep, recovery & training", "", md_table(["Metric", "This week", "Days"], [
        ["Recovery", fmt(mean([w["recovery"]["value"] for w in W if w.get("recovery")]), 0, "%"), sum(1 for w in W if w.get("recovery"))],
        ["HRV", fmt(mean([w["hrv"]["value"] for w in W if w.get("hrv")]), 0, " ms"), sum(1 for w in W if w.get("hrv"))],
        ["Resting HR", fmt(mean([w["rhr"]["value"] for w in W if w.get("rhr")]), 0, " bpm"), sum(1 for w in W if w.get("rhr"))],
        ["Asleep", hm(mean([w["asleep_min"]["value"] for w in W if w.get("asleep_min")])), sum(1 for w in W if w.get("asleep_min"))],
        ["Strain", fmt(mean([w["strain"]["value"] for w in W if w.get("strain")]), 1), sum(1 for w in W if w.get("strain"))],
        ["Workouts (logged / WHOOP)", f"{sum(1 for s in S for w in s['workouts'] if w['status'] == 'completed')} / {sc['detail']['whoop_workouts']}", "7"],
    ]), ""]
    # ranked opportunities from daily findings
    agg = {}
    for s in S:
        if not s["day"]:
            continue
        for f in findings(s)["improve"]:
            a = agg.setdefault(f["area"], {"days": 0, "weight": 0, "example": f})
            a["days"] += 1
            a["weight"] += f["weight"]
    ranked = sorted(agg.items(), key=lambda kv: -kv[1]["weight"])
    L += ["## Biggest opportunities (ranked by frequency × likely impact)", ""]
    L += [f"{i}. **{k}** — on {v['days']} day(s). {v['example']['instead']}" for i, (k, v) in enumerate(ranked[:5], 1)] or \
         ["Not enough logged days to rank opportunities."]
    L.append("")
    goods = {}
    for s in S:
        if s["day"]:
            for g in findings(s)["went_well"]:
                key = g.split("(")[0].strip()
                goods[key] = goods.get(key, 0) + 1
    L += ["## Habits to continue", ""] + ([f"- {k} ({v} day(s))" for k, v in sorted(goods.items(), key=lambda kv: -kv[1])[:3]]
                                         or ["- Not enough data yet."]) + [""]
    if coach:
        for key, title in (("change", "Three behaviours to change"), ("recurring", "Recurring mistakes"),
                           ("improved", "Improvements vs last week"), ("priorities", "Three measurable priorities for next week")):
            if coach.get(key):
                L += [f"## {title}", ""] + [f"- {x}" for x in coach[key]] + [""]
    md = "\n".join(L)
    data = {"scores": sc["scores"], "detail": sc["detail"], "prev": prev["scores"], "ranked": [k for k, _ in ranked]}
    if save:
        path, _ = _save(con, "weekly", sc["days"][0], sc["days"][-1], md, data, coach)
        return md, path
    return md, None


# ------------------------------------------------------------------ monthly
def monthly_report(con, month, coach=None, save=True):
    y, m = map(int, month.split("-"))
    first = dt.date(y, m, 1)
    nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
    pf = dt.date(y - (m == 1), (m - 2) % 12 + 1, 1)
    def stats(a, b):
        cy = [dict(r) for r in con.execute("SELECT * FROM whoop_cycles WHERE day_id>=? AND day_id<? AND recovery IS NOT NULL",
                                           (a.isoformat(), b.isoformat()))]
        wk = con.execute("SELECT COUNT(*) FROM whoop_workouts WHERE day_id>=? AND day_id<?", (a.isoformat(), b.isoformat())).fetchone()[0]
        lw = con.execute("SELECT COUNT(*) FROM workout_entries WHERE deleted=0 AND status='completed' AND day_id>=? AND day_id<?",
                         (a.isoformat(), b.isoformat())).fetchone()[0]
        wts = [r[0] for r in con.execute("SELECT weight_kg FROM weight_entries WHERE deleted=0 AND context='morning' AND "
                                         "substr(ts_local,1,10)>=? AND substr(ts_local,1,10)<? ORDER BY ts_utc", (a.isoformat(), b.isoformat()))]
        days = [r[0] for r in con.execute("SELECT day_id FROM active_days WHERE day_id>=? AND day_id<?", (a.isoformat(), b.isoformat()))]
        from .intake import day_totals
        tots = [day_totals(con, d) for d in days]
        tl = [t for t in tots if t["food_entries"]]
        return {"scored": len(cy), "recovery": mean([c["recovery"] for c in cy]), "hrv": mean([c["hrv"] for c in cy]),
                "rhr": mean([c["rhr"] for c in cy]), "asleep": mean([c["asleep_min"] for c in cy]),
                "consistency": mean([c["consistency"] for c in cy]), "strain": mean([c["strain"] for c in cy]),
                "whoop_workouts": wk, "logged_workouts": lw, "weight_first": wts[0] if wts else None,
                "weight_last": wts[-1] if wts else None, "weight_mean": mean(wts), "weigh_ins": len(wts),
                "logged_days": len(tl), "kcal": mean([t["kcal"] for t in tl]), "protein": mean([t["protein_g"] for t in tl]),
                "water": mean([t["water_ml"] for t in tots if t["water_entries"]]),
                "sugary": sum(t["sugary_drinks"] for t in tots)}
    cur, prv = stats(first, nxt), stats(pf, first)
    def row(label, k, n=0, unit="", f=None):
        a, b = cur[k], prv[k]
        fa = (f or (lambda v: fmt(v, n, unit)))(a)
        fb = (f or (lambda v: fmt(v, n, unit)))(b)
        ch = "" if a is None or b is None else (f"{a - b:+.{n}f}{unit}" if not f else "")
        return [label, fa, fb, ch]
    meas = con.execute("SELECT site, value, unit, ts_local FROM body_measurements WHERE deleted=0 AND substr(ts_local,1,7)=? "
                       "ORDER BY ts_utc", (month,)).fetchall()
    L = [f"# Monthly transformation report — {first:%B %Y}", "",
         "_Only measurements that exist are reported. Changes are associations over a month, not proof of cause._", "",
         md_table(["Metric", first.strftime("%b %Y"), pf.strftime("%b %Y"), "Change"], [
             row("Morning weigh-ins", "weigh_ins"), row("Average morning weight", "weight_mean", 1, " kg"),
             row("First → last weight", "weight_last", 1, " kg"),
             row("Days with food logged", "logged_days"), row("Avg calories (logged days)", "kcal", 0, " kcal"),
             row("Avg protein", "protein", 0, " g"), row("Avg plain water", "water", 0, " ml"), row("Sugary drinks", "sugary"),
             row("WHOOP-scored days", "scored"), row("Recovery", "recovery", 0, "%"), row("HRV", "hrv", 0, " ms"),
             row("Resting HR", "rhr", 0, " bpm"), row("Asleep", "asleep", f=hm), row("Sleep consistency", "consistency", 0, "%"),
             row("Strain", "strain", 1), row("WHOOP workouts", "whoop_workouts"), row("Logged workouts", "logged_workouts")]), ""]
    if meas:
        L += ["## Body measurements", "", md_table(["Date", "Site", "Value"], [[r["ts_local"][:10], r["site"], f"{r['value']:g} {r['unit']}"] for r in meas]), ""]
    if coach:
        for k, v in coach.items():
            L += [f"## {k.replace('_', ' ').title()}", ""] + ([f"- {x}" for x in v] if isinstance(v, list) else [str(v)]) + [""]
    md = "\n".join(L)
    if save:
        path, _ = _save(con, "monthly", first.isoformat(), (nxt - dt.timedelta(days=1)).isoformat(), md, {"cur": cur, "prev": prv}, coach)
        return md, path
    return md, None
