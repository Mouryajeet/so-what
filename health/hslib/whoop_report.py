"""Historical WHOOP analysis: coverage, baselines, 7/30/90-day comparisons, trends, best/worst periods, anomalies."""
from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict

from .stats import linear_slope
from .util import (mean, median, stdev, pct, fmt, hm, md_table, minutes_after_noon, mins_to_clock_after_noon, r1,
                   clock_stats)

METRICS = [("recovery", "Recovery", "%", 0), ("hrv", "HRV", " ms", 0), ("rhr", "Resting HR", " bpm", 0),
           ("asleep_min", "Sleep (asleep)", "", None), ("sleep_perf", "Sleep performance", "%", 0),
           ("efficiency", "Sleep efficiency", "%", 0), ("consistency", "Sleep consistency", "%", 0),
           ("debt_min", "Sleep debt", "", None), ("strain", "Day strain", "", 1), ("resp_rate", "Respiratory rate", " rpm", 1),
           ("spo2", "Blood oxygen", "%", 1), ("skin_temp_c", "Skin temp", " °C", 2), ("energy_kcal", "Energy burned", " kcal", 0)]


def _fmtm(key, v, unit, n):
    if v is None:
        return "—"
    if key in ("asleep_min", "debt_min"):
        return hm(v)
    return fmt(v, n, unit)


def load_cycles(con):
    return [dict(r) for r in con.execute("SELECT * FROM whoop_cycles ORDER BY cycle_start_utc")]


def build(con) -> tuple[str, dict]:
    cycles = load_cycles(con)
    if not cycles:
        return "No WHOOP data imported yet.", {}
    workouts = [dict(r) for r in con.execute("SELECT * FROM whoop_workouts ORDER BY start_local")]
    sleeps = [dict(r) for r in con.execute("SELECT * FROM whoop_sleeps ORDER BY sleep_onset_utc")]
    scored = [c for c in cycles if c["recovery"] is not None]
    first, last = cycles[0]["day_id"], cycles[-1]["day_id"]
    last_scored = scored[-1]["day_id"] if scored else last
    end = dt.date.fromisoformat(last_scored)
    span = (dt.date.fromisoformat(last) - dt.date.fromisoformat(first)).days + 1
    days_with = {c["day_id"] for c in scored}
    out = ["# WHOOP historical report", "",
           f"_Generated {dt.datetime.now():%Y-%m-%d %H:%M}. Source: WHOOP data export. Descriptive only — not a medical "
           f"assessment. Windows are anchored to the last scored day ({last_scored}), not to today._", ""]
    data = {"first_day": first, "last_day": last, "last_scored_day": last_scored}

    # ---------------- coverage
    out += ["## 1. Data coverage", ""]
    gaps = []
    all_days = sorted(days_with)
    for a, b in zip(all_days, all_days[1:]):
        gap = (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days - 1
        if gap >= 3:
            gaps.append((a, b, gap))
    tzs = Counter(c["tz"] for c in cycles)
    unscored = len(cycles) - len(scored)
    out += [md_table(["Item", "Value"], [
        ["Date range (cycles)", f"{first} → {last} ({span} calendar days)"],
        ["Physiological cycles", len(cycles)],
        ["Cycles with recovery/sleep scored", f"{len(scored)} ({len(scored) / span:.0%} of calendar days)"],
        ["Cycles without a recovery score", unscored],
        ["Sleep records", f"{len(sleeps)} ({sum(s['nap'] for s in sleeps)} naps)"],
        ["Workouts", len(workouts)],
        ["Journal answers", con.execute("SELECT COUNT(*) FROM whoop_journal").fetchone()[0]],
        ["Time zones", ", ".join(f"UTC{k} ({v} cycles)" for k, v in tzs.most_common())],
        ["Gaps of 3+ days without a scored cycle", len(gaps)],
    ]), ""]
    if gaps:
        out += ["Largest gaps (likely strap not worn / not synced):", ""]
        out += [md_table(["From", "To", "Missing days"],
                         [[a, b, g] for a, b, g in sorted(gaps, key=lambda x: -x[2])[:8]]), ""]
    last_any = cycles[-1]
    if last_any["recovery"] is None:
        out += [f"Note: the newest cycle ({last_any['cycle_start_local']}) is open/unscored in the export. "
                f"The last fully scored day is {last_scored}; days after that are **missing**, not zero.", ""]
    # monthly coverage
    by_month = defaultdict(list)
    for c in scored:
        by_month[c["day_id"][:7]].append(c)

    # ---------------- windows
    def window(days):
        lo = (end - dt.timedelta(days=days - 1)).isoformat()
        return [c for c in scored if lo <= c["day_id"] <= last_scored]
    wins = {"7d": window(7), "30d": window(30), "90d": window(90), "365d": window(365), "All": scored}
    out += ["## 2. Baselines and 7 / 30 / 90-day comparison", "",
            "Means shown; the median is shown for the all-time baseline. `n` = scored days in the window.", ""]
    rows = []
    data["windows"] = {}
    for key, label, unit, n in METRICS:
        vals = {w: [c[key] for c in cs if c[key] is not None] for w, cs in wins.items()}
        row = [label]
        for w in ("7d", "30d", "90d", "365d"):
            row.append(f"{_fmtm(key, mean(vals[w]), unit, n)} (n={len(vals[w])})" if vals[w] else "— (n=0)")
        row.append(f"{_fmtm(key, mean(vals['All']), unit, n)} / {_fmtm(key, median(vals['All']), unit, n)}")
        rows.append(row)
        data["windows"][key] = {w: {"mean": r1(mean(v), 2), "median": r1(median(v), 2), "n": len(v)} for w, v in vals.items()}
    out += [md_table(["Metric", "Last 7d", "Last 30d", "Last 90d", "Last 365d", "All-time mean / median"], rows), ""]

    # ---------------- sleep timing
    main = [c for c in scored if c["sleep_onset_local"] and c["wake_onset_local"]]
    out += ["## 3. Sleep timing and consistency", ""]
    trows = []
    for w in ("7d", "30d", "90d", "All"):
        cs = [c for c in wins[w] if c["sleep_onset_local"]]
        if not cs:
            continue
        on_med, on_sd = clock_stats([c["sleep_onset_local"] for c in cs])
        off_med, off_sd = clock_stats([c["wake_onset_local"] for c in cs])
        trows.append([w, on_med, off_med, f"±{on_sd:.0f} min" if on_sd else "—", f"±{off_sd:.0f} min" if off_sd else "—",
                      f"{sum(1 for c in cs if c['asleep_min'] and c['asleep_min'] >= 420) / len(cs):.0%}",
                      f"{sum(1 for c in cs if c['asleep_min'] and c['asleep_min'] < 360) / len(cs):.0%}"])
    out += [md_table(["Window", "Median sleep onset", "Median wake", "Bedtime variability (SD)", "Wake-time variability (SD)",
                      "Nights ≥7 h asleep", "Nights <6 h asleep"], trows), ""]
    stages = [(c["light_min"], c["deep_min"], c["rem_min"], c["asleep_min"]) for c in main if c["asleep_min"]]
    if stages:
        out += [f"Average sleep architecture (all-time): light {hm(mean([s[0] for s in stages]))}, "
                f"deep/SWS {hm(mean([s[1] for s in stages]))} ({mean([s[1] / s[3] for s in stages]):.0%}), "
                f"REM {hm(mean([s[2] for s in stages]))} ({mean([s[2] / s[3] for s in stages]):.0%}). "
                f"Average sleep need {hm(mean([c['need_min'] for c in main]))} vs average asleep "
                f"{hm(mean([c['asleep_min'] for c in main]))}.", ""]

    # ---------------- workouts
    out += ["## 4. Training and activity", ""]
    act = Counter(w["activity"] for w in workouts)
    wrows = []
    for w_label, days in (("Last 30d", 30), ("Last 90d", 90), ("Last 365d", 365), ("All", None)):
        lo = (end - dt.timedelta(days=days - 1)).isoformat() if days else "0000"
        ws = [w for w in workouts if lo <= w["day_id"] <= last_scored] if days else workouts
        weeks = (days or span) / 7
        lifts = [w for w in ws if w["activity"] in ("Weightlifting", "Powerlifting")]
        wrows.append([w_label, len(ws), f"{len(ws) / weeks:.1f}", f"{len(lifts) / weeks:.1f}",
                      fmt(mean([w["duration_min"] for w in ws]), 0, " min"), fmt(mean([w["strain"] for w in ws]), 1)])
    out += [md_table(["Window", "Workouts", "Per week", "Strength sessions / week", "Avg duration", "Avg workout strain"],
                     wrows), "",
            "Activity mix (all-time): " + ", ".join(f"{k} {v}" for k, v in act.most_common()), ""]
    lastw = workouts[-1] if workouts else None
    if lastw:
        out += [f"Most recent recorded workout: {lastw['start_local']} — {lastw['activity']}, "
                f"{fmt(lastw['duration_min'], 0, ' min')}, strain {fmt(lastw['strain'], 1)}.", ""]

    # ---------------- monthly trend table
    out += ["## 5. Month-by-month trend", ""]
    mrows = []
    wk_by_month = Counter(w["day_id"][:7] for w in workouts)
    data["monthly"] = []
    for m in sorted(by_month):
        cs = by_month[m]
        rec = mean([c["recovery"] for c in cs])
        rowd = {"month": m, "n": len(cs), "recovery": r1(rec), "hrv": r1(mean([c["hrv"] for c in cs])),
                "rhr": r1(mean([c["rhr"] for c in cs])), "asleep_min": r1(mean([c["asleep_min"] for c in cs])),
                "strain": r1(mean([c["strain"] for c in cs])), "workouts": wk_by_month.get(m, 0)}
        data["monthly"].append(rowd)
        mrows.append([m, len(cs), fmt(rec, 0, "%"), fmt(rowd["hrv"], 0), fmt(rowd["rhr"], 0), hm(rowd["asleep_min"]),
                      fmt(rowd["strain"], 1), rowd["workouts"]])
    out += [md_table(["Month", "Scored days", "Recovery", "HRV ms", "RHR bpm", "Asleep", "Strain", "Workouts"], mrows), ""]

    # trends (per 30 days) over the last 180 days
    out += ["### Direction of travel (last 180 days, linear trend)", ""]
    lo180 = (end - dt.timedelta(days=179)).isoformat()
    recent = [c for c in scored if c["day_id"] >= lo180]
    trend_rows = []
    data["trends"] = {}
    for key, label, unit, n in METRICS[:5] + [METRICS[8]]:
        xs = [(dt.date.fromisoformat(c["day_id"]) - end).days for c in recent]
        s = linear_slope(xs, [c[key] for c in recent])
        if s is None:
            continue
        per30 = s * 30
        data["trends"][key] = r1(per30, 2)
        shown = hm(abs(per30)) if key == "asleep_min" else f"{abs(per30):.1f}{unit}"
        trend_rows.append([label, ("+" if per30 >= 0 else "−") + shown + " per 30 days", len(recent)])
    out += [md_table(["Metric", "Trend", "n"], trend_rows),
            "", "_Linear trends over noisy daily data are indicative only; check them against the monthly table._", ""]

    # ---------------- best / worst periods
    out += ["## 6. Best and worst 7-day recovery periods", ""]
    by_day = {c["day_id"]: c for c in scored}
    periods = []
    d0, d1 = dt.date.fromisoformat(scored[0]["day_id"]), end
    d = d0
    while d + dt.timedelta(days=6) <= d1:
        span_days = [(d + dt.timedelta(days=i)).isoformat() for i in range(7)]
        cs = [by_day[x] for x in span_days if x in by_day]
        if len(cs) >= 5:
            periods.append((mean([c["recovery"] for c in cs]), span_days[0], span_days[-1], cs))
        d += dt.timedelta(days=1)

    def nonoverlap(ps, k):
        chosen = []
        for p in ps:
            if all(abs((dt.date.fromisoformat(p[1]) - dt.date.fromisoformat(c[1])).days) >= 7 for c in chosen):
                chosen.append(p)
            if len(chosen) == k:
                break
        return chosen
    best = nonoverlap(sorted(periods, key=lambda p: -p[0]), 3)
    worst = nonoverlap(sorted(periods, key=lambda p: p[0]), 3)

    def prow(tag, p):
        cs = p[3]
        return [tag, f"{p[1]} → {p[2]}", fmt(p[0], 0, "%"), fmt(mean([c["hrv"] for c in cs]), 0, " ms"),
                fmt(mean([c["rhr"] for c in cs]), 0), hm(mean([c["asleep_min"] for c in cs])),
                clock_stats([c["sleep_onset_local"] for c in cs])[0],
                fmt(mean([c["strain"] for c in cs]), 1)]
    out += [md_table(["", "Period", "Recovery", "HRV", "RHR", "Asleep", "Median bedtime", "Strain"],
                     [prow("Best", p) for p in best] + [prow("Worst", p) for p in worst]), ""]
    data["best_periods"] = [(p[1], p[2], r1(p[0])) for p in best]
    data["worst_periods"] = [(p[1], p[2], r1(p[0])) for p in worst]

    # ---------------- anomalies vs personal rolling baseline
    out += ["## 7. Anomalies against your own rolling 30-day baseline", "",
            "Flagged when a value is ≥2.5 SD from the previous 30 days (needs ≥14 prior scored days). "
            "These are signals worth noticing — commonly illness, alcohol, travel, very late nights or hard "
            "training — not diagnoses.", ""]
    anomalies = []
    rules = [("rhr", 1, "Resting HR high"), ("hrv", -1, "HRV low"), ("resp_rate", 1, "Respiratory rate high"),
             ("skin_temp_c", 1, "Skin temp high"), ("spo2", -1, "Blood oxygen low")]
    for i, c in enumerate(scored):
        lo = (dt.date.fromisoformat(c["day_id"]) - dt.timedelta(days=30)).isoformat()
        prior = [p for p in scored[max(0, i - 40):i] if p["day_id"] >= lo]
        for key, direction, label in rules:
            vals = [p[key] for p in prior if p[key] is not None]
            if len(vals) < 14 or c[key] is None:
                continue
            m, s = mean(vals), stdev(vals)
            if not s:
                continue
            z = (c[key] - m) / s
            if z * direction >= 2.5:
                anomalies.append((c["day_id"], label, c[key], m, z, c["tz"]))
    data["anomalies"] = [{"day": a[0], "flag": a[1], "value": a[2], "baseline": r1(a[3], 2), "z": r1(a[4], 1)}
                         for a in anomalies]
    by_day_flags = defaultdict(list)
    for a in anomalies:
        by_day_flags[a[0]].append(a)
    multi = {d: fl for d, fl in by_day_flags.items() if len(fl) >= 2}
    out += [f"{len(anomalies)} single-metric flags on {len(by_day_flags)} days; "
            f"{len(multi)} days had two or more metrics off-baseline at once (the more meaningful signal).", ""]
    if multi:
        rows = []
        for d in sorted(multi)[-12:]:
            rows.append([d, "; ".join(f"{a[1]} {a[2]:g} (baseline {a[3]:.1f})" for a in multi[d]),
                         f"UTC{multi[d][0][5]}"])
        out += ["Most recent multi-metric days:", "", md_table(["Day", "Flags", "Time zone"], rows), ""]

    # travel
    trav = sorted({c["day_id"] for c in cycles if c["tz"] != "+05:30"})
    if trav:
        tr_c = [c for c in scored if c["tz"] != "+05:30"]
        home = [c for c in scored if c["tz"] == "+05:30"]
        out += ["## 8. Time-zone changes (travel)", "",
                f"{len(trav)} cycles recorded outside UTC+05:30 ({trav[0]} → {trav[-1]}). "
                f"Recovery while away averaged {fmt(mean([c['recovery'] for c in tr_c]), 0, '%')} vs "
                f"{fmt(mean([c['recovery'] for c in home]), 0, '%')} at home (n={len(tr_c)} vs {len(home)}; "
                "small sample, many confounders).", ""]

    # ---------------- journal
    jcount = con.execute("SELECT COUNT(DISTINCT cycle_start_utc), MIN(day_id), MAX(day_id) FROM whoop_journal").fetchone()
    out += ["## 9. WHOOP Journal", "",
            f"{jcount[0]} days of journal answers ({jcount[1]} → {jcount[2]}). These are analysed for associations "
            "with next-morning recovery and sleep by the intelligence engine (`hs insights`).", ""]
    top = con.execute("SELECT question, SUM(answered_yes) y, COUNT(*) n FROM whoop_journal GROUP BY question "
                      "HAVING n>=60 ORDER BY 1.0*y/n DESC").fetchall()
    out += [md_table(["Behaviour (journal)", "Yes", "Answered", "% yes"],
                     [[r["question"], r["y"], r["n"], f"{r['y'] / r['n']:.0%}"] for r in top
                      if r["question"] not in PRIVATE_QUESTIONS]), ""]

    # ---------------- missing data
    out += ["## 10. Missing or unavailable data", "",
            "- No step count, body weight, nutrition or blood-pressure data exists in this export.",
            f"- Last scored sleep/recovery: {last_scored}. Last workout: {lastw['day_id'] if lastw else '—'}. "
            f"Last journal answer: {jcount[2]}.",
            f"- {unscored} cycles have strain but no recovery/sleep score (strap not worn overnight or sleep not detected).",
            f"- Sleep consistency is missing on {sum(1 for c in scored if c['consistency'] is None)} scored days "
            "(WHOOP needs several prior nights to compute it).", ""]
    return "\n".join(out), data


PRIVATE_QUESTIONS = {"Engaged in sexual activity?", "Masturbated?", "Took postnatal supplement(s)?"}
