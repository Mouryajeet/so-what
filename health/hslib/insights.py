"""Personal Health Intelligence Engine.

Looks for associations in the user's own longitudinal data, with honest statistics:
* group comparisons use a permutation test + Cohen's d; correlations use Spearman's rho
* many tests are run, so p-values are corrected with Benjamini–Hochberg (q-values) before labelling confidence
* every result states n, effect size, alternatives (confounders) and an optional self-experiment
* results are stored with history so we can see whether a pattern keeps holding
Associations are NOT causes. The engine never reports a pattern from fewer than 5 observations per group.
"""
from __future__ import annotations

import datetime as dt

from .stats import spearman, permutation_p, cohens_d, confidence_label
from .util import mean, median, pct, minutes_after_noon, mins_to_clock_after_noon, hm, utcnow_str, jdump
from .whoop_report import PRIVATE_QUESTIONS

MIN_GROUP = 5

ALT = {
    "journal": "Behaviours logged in the WHOOP Journal cluster together (e.g. late screens, late food, caffeine and "
               "late bedtimes often co-occur), and journalling itself was intermittent. Day-of-week, training load, "
               "illness and travel can drive both the behaviour and the outcome.",
    "strain": "High-strain days often coincide with late nights, travel or social events; recovery also depends on "
              "the following night's sleep length.",
    "sleep": "Sleep length and recovery share drivers (illness, alcohol, stress, late meals). WHOOP recovery partly "
             "uses sleep data, so some association is built in.",
    "timing": "Late bedtimes often coincide with shorter sleep, late meals, screens and social events.",
    "travel": "Very few travel days; flights, schedule changes and different food/alcohol are all mixed together.",
    "logs": "Daily logs are self-reported estimates; other habits that day may explain the difference.",
}


def _cycles(con):
    return [dict(r) for r in con.execute("SELECT * FROM whoop_cycles ORDER BY cycle_start_utc")]


def _next_map(cycles):
    """cycle_start_utc -> the following cycle (the night after that waking day), if contiguous."""
    out = {}
    for a, b in zip(cycles, cycles[1:]):
        if a["cycle_end_local"] and b["cycle_start_local"] and a["cycle_end_local"][:16] == b["cycle_start_local"][:16]:
            out[a["cycle_start_utc"]] = b
    return out


def bh(pvals):
    """Benjamini–Hochberg q-values (same order as input; None preserved)."""
    idx = [i for i, p in enumerate(pvals) if p is not None]
    m = len(idx)
    q = [None] * len(pvals)
    order = sorted(idx, key=lambda i: pvals[i])
    prev = 1.0
    for rank in range(m, 0, -1):
        i = order[rank - 1]
        prev = min(prev, pvals[i] * m / rank)
        q[i] = prev
    return q


def _group(key, domain, title, a, b, label_a, label_b, outcome, unit, alt, experiment=None, fmtf=None):
    if len(a) < MIN_GROUP or len(b) < MIN_GROUP:
        return None
    ma, mb = mean(a), mean(b)
    d = cohens_d(a, b)
    p = permutation_p(a, b)
    fmtf = fmtf or (lambda v: f"{v:.1f}{unit}")
    diff = ma - mb
    obs = (f"{outcome} averaged {fmtf(ma)} when {label_a} (n={len(a)}) vs {fmtf(mb)} when {label_b} (n={len(b)}); "
           f"difference {'+' if diff >= 0 else '−'}{fmtf(abs(diff))}.")
    return {"insight_key": key, "domain": domain, "title": title, "observation": obs, "n_total": len(a) + len(b),
            "n_a": len(a), "n_b": len(b), "effect": round(diff, 2), "effect_unit": unit, "effect_size": None if d is None else round(d, 2),
            "p_value": p, "alternatives": alt, "experiment": experiment, "small": min(len(a), len(b))}


def _corr(key, domain, title, xs, ys, xlabel, ylabel, alt, experiment=None):
    rho, p, n = spearman(xs, ys)
    if rho is None:
        return None
    direction = "higher" if rho > 0 else "lower"
    obs = (f"Across {n} days, {xlabel} was associated with {direction} {ylabel} (Spearman ρ = {rho:+.2f}). "
           f"{'Weak' if abs(rho) < .2 else 'Modest' if abs(rho) < .4 else 'Moderate' if abs(rho) < .6 else 'Strong'} "
           "monotonic association.")
    return {"insight_key": key, "domain": domain, "title": title, "observation": obs, "n_total": n, "n_a": None,
            "n_b": None, "effect": round(rho, 3), "effect_unit": "rho", "effect_size": round(rho * 2, 2),  # ~d scale
            "p_value": p, "alternatives": alt, "experiment": experiment, "small": n}


def run(con, include_private=False) -> list[dict]:
    cycles = _cycles(con)
    nxt = _next_map(cycles)
    scored = [c for c in cycles if c["recovery"] is not None]
    res = []

    # ---- 1. WHOOP Journal behaviours -> the following night / next morning
    qs = [r[0] for r in con.execute("SELECT DISTINCT question FROM whoop_journal")]
    jrows = {}
    for r in con.execute("SELECT cycle_start_utc, question, answered_yes FROM whoop_journal WHERE answered_yes IS NOT NULL"):
        jrows.setdefault(r["question"], []).append((r["cycle_start_utc"], r["answered_yes"]))
    for q in qs:
        if q in PRIVATE_QUESTIONS and not include_private:
            continue
        for outcome, ok, unit, label in (("recovery", "recovery", "%", "Next-morning recovery"),
                                         ("asleep_min", "asleep_min", " min", "Following night's sleep")):
            yes, no = [], []
            for cyc_utc, ans in jrows.get(q, []):
                n = nxt.get(cyc_utc)
                if n and n[ok] is not None:
                    (yes if ans else no).append(n[ok])
            short = q.rstrip("?")
            g = _group(f"journal:{q}:{outcome}", "journal", f"{short} → {label.lower()}", yes, no,
                       f"'{short.lower()}' = yes", "no", label, unit, ALT["journal"],
                       f"For 2 weeks, deliberately alternate this behaviour (where safe) and keep logging it.",
                       fmtf=(lambda v: hm(v)) if outcome == "asleep_min" else None)
            if g:
                res.append(g)

    # ---- 2. Strain today -> next recovery
    xs, ys = [], []
    for c in cycles:
        n = nxt.get(c["cycle_start_utc"])
        if n and c["strain"] is not None and n["recovery"] is not None:
            xs.append(c["strain"])
            ys.append(n["recovery"])
    r = _corr("strain:next_recovery", "training", "Day strain → next-morning recovery", xs, ys, "a higher day strain",
              "next-morning recovery", ALT["strain"])
    if r:
        res.append(r)
    if xs:
        p75 = pct(xs, .75)
        g = _group("strain_high:next_recovery", "training", "High-strain days (top 25%) → next recovery",
                   [y for x, y in zip(xs, ys) if x >= p75], [y for x, y in zip(xs, ys) if x < p75],
                   f"day strain ≥ {p75:.1f}", "lower strain", "Next-morning recovery", "%", ALT["strain"])
        if g:
            res.append(g)

    # ---- 3. Workout day -> next recovery
    wdays = {r[0] for r in con.execute("SELECT DISTINCT cycle_start_utc FROM whoop_workouts WHERE activity IN "
                                       "('Weightlifting','Powerlifting')")}
    a, b = [], []
    for c in cycles:
        n = nxt.get(c["cycle_start_utc"])
        if n and n["recovery"] is not None:
            (a if c["cycle_start_utc"] in wdays else b).append(n["recovery"])
    g = _group("lift_day:next_recovery", "training", "Strength-training day → next recovery", a, b, "you lifted",
               "you didn't", "Next-morning recovery", "%", ALT["strain"])
    if g:
        res.append(g)

    # ---- 4. Sleep duration / timing / consistency -> recovery (same cycle)
    r = _corr("asleep:recovery", "sleep", "Hours asleep → recovery", [c["asleep_min"] for c in scored],
              [c["recovery"] for c in scored], "more time asleep", "recovery", ALT["sleep"])
    if r:
        res.append(r)
    onset = [(minutes_after_noon(c["sleep_onset_local"]), c) for c in scored if c["sleep_onset_local"]]
    r = _corr("bedtime:recovery", "sleep", "Later bedtime → recovery", [o for o, _ in onset], [c["recovery"] for _, c in onset],
              "a later sleep onset", "recovery", ALT["timing"])
    if r:
        res.append(r)
    r = _corr("bedtime:asleep", "sleep", "Later bedtime → sleep length", [o for o, _ in onset], [c["asleep_min"] for _, c in onset],
              "a later sleep onset", "time asleep", ALT["timing"],
              "Pick a fixed lights-out time for 14 days and compare sleep length with your previous 14 days.")
    if r:
        res.append(r)
    if onset:
        early = [c for o, c in onset if o <= minutes_after_noon("2000-01-01 03:00:00")]
        late = [c for o, c in onset if o >= minutes_after_noon("2000-01-01 05:00:00")]
        g = _group("bedtime_bins:recovery", "sleep", "Asleep by 3 AM vs after 5 AM → recovery",
                   [c["recovery"] for c in early], [c["recovery"] for c in late], "asleep by 3 AM",
                   "asleep after 5 AM", "Recovery", "%", ALT["timing"],
                   "Try a 2-week block with sleep onset before 3 AM and compare recovery and sleep length.")
        if g:
            res.append(g)
        g = _group("bedtime_bins:asleep", "sleep", "Asleep by 3 AM vs after 5 AM → sleep length",
                   [c["asleep_min"] for c in early], [c["asleep_min"] for c in late], "asleep by 3 AM",
                   "asleep after 5 AM", "Time asleep", " min", ALT["timing"], fmtf=lambda v: hm(v))
        if g:
            res.append(g)
    r = _corr("consistency:recovery", "sleep", "Sleep consistency → recovery", [c["consistency"] for c in scored],
              [c["recovery"] for c in scored], "a more consistent sleep schedule", "recovery", ALT["sleep"])
    if r:
        res.append(r)

    # ---- 5. Weekday vs weekend sleep
    wk = [c for c in scored if dt.date.fromisoformat(c["day_id"]).weekday() < 5]
    we = [c for c in scored if dt.date.fromisoformat(c["day_id"]).weekday() >= 5]
    g = _group("weekend:asleep", "lifestyle", "Weekend vs weekday sleep length", [c["asleep_min"] for c in we],
               [c["asleep_min"] for c in wk], "waking on Sat/Sun", "on weekdays", "Time asleep", " min", ALT["timing"],
               fmtf=lambda v: hm(v))
    if g:
        res.append(g)

    # ---- 6. Travel
    g = _group("travel:recovery", "lifestyle", "Travel (non-IST time zone) → recovery",
               [c["recovery"] for c in scored if c["tz"] != "+05:30"], [c["recovery"] for c in scored if c["tz"] == "+05:30"],
               "travelling", "at home", "Recovery", "%", ALT["travel"])
    if g:
        res.append(g)

    # ---- 7. Daily-log driven analyses (activate automatically as logs accumulate)
    res += _log_insights(con, nxt, cycles)

    # ---- multiple-comparison correction + labelling
    qv = bh([x["p_value"] for x in res])
    now = utcnow_str()
    for x, q in zip(res, qv):
        x["q_value"] = q
        x["confidence"] = confidence_label(q, x["small"], x["effect_size"])
        old = con.execute("SELECT * FROM insights WHERE insight_key=?", (x["insight_key"],)).fetchone()
        ev = jdump({"q_value": q})
        if old:
            confirmed = old["times_confirmed"] + (1 if x["confidence"] in ("high", "moderate") else 0)
            con.execute("UPDATE insights SET title=?, observation=?, n_total=?, n_a=?, n_b=?, effect=?, effect_unit=?, "
                        "effect_size=?, p_value=?, confidence=?, alternatives=?, experiment=?, evidence_json=?, "
                        "last_seen=?, times_confirmed=? WHERE insight_key=?",
                        (x["title"], x["observation"], x["n_total"], x["n_a"], x["n_b"], x["effect"], x["effect_unit"],
                         x["effect_size"], x["p_value"], x["confidence"], x["alternatives"], x["experiment"], ev, now,
                         confirmed, x["insight_key"]))
        else:
            con.execute("INSERT INTO insights(insight_key,domain,title,observation,n_total,n_a,n_b,effect,effect_unit,"
                        "effect_size,p_value,confidence,alternatives,experiment,evidence_json,first_seen,last_seen,"
                        "times_confirmed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (x["insight_key"], x["domain"], x["title"], x["observation"], x["n_total"], x["n_a"], x["n_b"],
                         x["effect"], x["effect_unit"], x["effect_size"], x["p_value"], x["confidence"],
                         x["alternatives"], x["experiment"], ev, now, now, 1 if x["confidence"] in ("high", "moderate") else 0))
        con.execute("INSERT INTO insight_history(insight_key,run_at,n_total,effect,p_value,confidence) VALUES (?,?,?,?,?,?)",
                    (x["insight_key"], now, x["n_total"], x["effect"], x["p_value"], x["confidence"]))
    con.commit()
    order = {"high": 0, "moderate": 1, "low": 2, "insufficient": 3}
    res.sort(key=lambda x: (order[x["confidence"]], -(abs(x["effect_size"] or 0))))
    return res


def _log_insights(con, nxt, cycles):
    """Patterns from daily logs. Each analysis needs ≥MIN_GROUP days per group, so early on they simply don't appear."""
    from .analysis import day_summary
    days = [r[0] for r in con.execute("SELECT day_id FROM active_days ORDER BY day_id")]
    if len(days) < 2 * MIN_GROUP:
        return []
    by_day = {c["day_id"]: c for c in cycles}
    nxt_day = {}
    for c in cycles:
        n = nxt.get(c["cycle_start_utc"])
        if n:
            nxt_day[c["day_id"]] = n
    rows = []
    for d in days:
        s = day_summary(con, d)
        n = nxt_day.get(d)
        energy = [o["value_num"] for o in s["observations"] if o["category"] == "energy" and o["value_num"] is not None]
        rows.append({"day": d, "t": s["totals"], "tm": s["timing"], "next": n, "energy": mean(energy)})
    out = []
    late = [r for r in rows if r["tm"].get("last_intake_to_bed_h") is not None and r["next"] and r["next"]["efficiency"] is not None]
    g = _group("logs:late_meal:efficiency", "nutrition", "Eating within 2 h of sleep → sleep efficiency",
               [r["next"]["efficiency"] for r in late if r["tm"]["last_intake_to_bed_h"] < 2],
               [r["next"]["efficiency"] for r in late if r["tm"]["last_intake_to_bed_h"] >= 2],
               "the last intake was <2 h before sleep", "≥2 h", "Sleep efficiency", "%", ALT["logs"],
               "For 10 days finish eating 2.5 h before sleep; compare sleep efficiency and recovery.")
    if g:
        out.append(g)
    g = _group("logs:late_meal:recovery", "nutrition", "Eating within 2 h of sleep → next recovery",
               [r["next"]["recovery"] for r in late if r["tm"]["last_intake_to_bed_h"] < 2 and r["next"]["recovery"] is not None],
               [r["next"]["recovery"] for r in late if r["tm"]["last_intake_to_bed_h"] >= 2 and r["next"]["recovery"] is not None],
               "the last intake was <2 h before sleep", "≥2 h", "Next recovery", "%", ALT["logs"])
    if g:
        out.append(g)
    caf = [r for r in rows if r["tm"].get("last_caffeine_to_bed_h") is not None and r["next"] and r["next"]["asleep_min"]]
    g = _group("logs:late_caffeine:asleep", "beverages", "Caffeine within 8 h of sleep → sleep length",
               [r["next"]["asleep_min"] for r in caf if r["tm"]["last_caffeine_to_bed_h"] < 8],
               [r["next"]["asleep_min"] for r in caf if r["tm"]["last_caffeine_to_bed_h"] >= 8],
               "caffeine <8 h before sleep", "≥8 h", "Sleep length", " min", ALT["logs"],
               "Two weeks with a caffeine cut-off 8 h before planned sleep.", fmtf=lambda v: hm(v))
    if g:
        out.append(g)
    lg = [r for r in rows if r["t"]["food_entries"] and r["t"]["kcal"]]
    g = _group("logs:sugary:kcal", "beverages", "Days with sugary drinks → total calories",
               [r["t"]["kcal"] for r in lg if r["t"]["sugary_drinks"]], [r["t"]["kcal"] for r in lg if not r["t"]["sugary_drinks"]],
               "a sugary drink was consumed", "none", "Daily calories", " kcal", ALT["logs"])
    if g:
        out.append(g)
    en = [r for r in rows if r["energy"] is not None and r["t"]["water_entries"]]
    r = _corr("logs:water:energy", "hydration", "Plain water → subjective energy", [x["t"]["water_ml"] for x in en],
              [x["energy"] for x in en], "more plain water", "self-rated energy", ALT["logs"])
    if r:
        out.append(r)
    pr = [r for r in rows if r["energy"] is not None and r["t"]["food_entries"]]
    r = _corr("logs:protein:energy", "nutrition", "Protein intake → subjective energy", [x["t"]["protein_g"] for x in pr],
              [x["energy"] for x in pr], "more protein", "self-rated energy", ALT["logs"])
    if r:
        out.append(r)
    return out


def to_markdown(res, limit=None) -> str:
    from .util import md_table
    L = ["# Personal Health Intelligence — patterns in your own data", "",
         "_Associations, not causes. q = p-value corrected for running many comparisons (Benjamini–Hochberg). "
         "Confidence: high = q<0.01, |effect|≥0.4 SD, ≥20 per group; moderate = q<0.05, ≥10 per group; "
         "low = suggestive only. 'insufficient' results are kept and re-tested as data accumulates._", ""]
    shown = [r for r in res if r["confidence"] != "insufficient"]
    for r in (shown[:limit] if limit else shown):
        L += [f"### {r['title']}  —  confidence: **{r['confidence']}**", "", r["observation"],
              f"Evidence: n={r['n_total']}, effect size {r['effect_size']}, p={r['p_value']:.3g}, q={r['q_value']:.3g}.",
              f"Other explanations: {r['alternatives']}"]
        if r.get("experiment"):
            L.append(f"Possible experiment: {r['experiment']}")
        L.append("")
    insuff = [r for r in res if r["confidence"] == "insufficient"]
    L += [f"{len(insuff)} other tested relationships showed no reliable pattern yet (kept for re-testing).", ""]
    return "\n".join(L)
