"""Dashboard: builds one JSON document from the database and renders it into the HTML template.

Two modes, same front-end:
* snapshot — `hs dashboard build` writes dashboard/out/dashboard.html with the data embedded (open it anywhere);
* live     — `hs dashboard serve` runs a localhost server; the page fetches /api/data, rebuilt from SQLite on
             every load, so new logs show up on refresh.
Every number shown comes from the database; nothing is hard-coded.
"""
from __future__ import annotations

import datetime as dt
import http.server
import json
import socketserver
from pathlib import Path

from .analysis import day_summary, daily_scores, findings, SCORE_METHOD
from .db import get_targets, get_profile, connect
from .missing import open_checkins
from .reports import weekly_scorecard, SCORECARD_METHOD
from .util import HEALTH_ROOT, utcnow_str

TEMPLATE = HEALTH_ROOT / "dashboard" / "template.html"
OUT = HEALTH_ROOT / "dashboard" / "out" / "dashboard.html"

WHOOP_FIELDS = ("recovery", "hrv", "rhr", "strain", "asleep_min", "need_min", "debt_min", "sleep_perf", "efficiency",
                "consistency", "resp_rate", "spo2", "skin_temp_c", "deep_min", "rem_min", "light_min", "awake_min",
                "energy_kcal", "sleep_onset_local", "wake_onset_local", "tz")


def _trim(rows, keep):
    return [{k: r.get(k) for k in keep} for r in rows]


def build_data(con) -> dict:
    # WHOOP: one main cycle per day (longest sleep), screenshot values fill gaps
    whoop = {}
    for r in con.execute("SELECT * FROM whoop_cycles ORDER BY day_id, COALESCE(asleep_min,0)"):
        whoop[r["day_id"]] = {k: r[k] for k in WHOOP_FIELDS} | {"source": "export"}
    for r in con.execute("SELECT day_id, metric, value FROM whoop_manual"):
        rec = whoop.setdefault(r["day_id"], {"source": "screenshot"})
        if rec.get(r["metric"]) is None:
            rec[r["metric"]] = r["value"]
            rec.setdefault("manual", []).append(r["metric"])
    whoop_workouts = [dict(r) for r in con.execute(
        "SELECT day_id, start_local, activity, duration_min, strain, energy_kcal, avg_hr, max_hr FROM whoop_workouts "
        "ORDER BY start_local")]
    # Logged (active) days in full detail
    days = {}
    active_ids = [r[0] for r in con.execute("SELECT day_id FROM active_days ORDER BY day_id")]
    for d in active_ids:
        s = day_summary(con, d)
        rep = con.execute("SELECT data_json, coach_notes, created_at FROM reports WHERE kind='daily' AND period_start=? "
                          "ORDER BY version DESC LIMIT 1", (d,)).fetchone()
        coach = json.loads(rep["coach_notes"]) if rep and rep["coach_notes"] else {}
        j = con.execute("SELECT content_md, version FROM journal_entries WHERE day_id=?", (d,)).fetchone()
        days[d] = {
            "day": s["day"], "totals": s["totals"], "timing": s["timing"], "targets": s["targets"],
            "foods": _trim(s["foods"], ["id", "ts_local", "meal_category", "food_name", "portion", "quantity", "unit",
                                        "kcal", "kcal_low", "kcal_high", "protein_g", "carbs_g", "fat_g", "fibre_g",
                                        "sugar_g", "confidence", "verification", "notes", "tags"]),
            "beverages": _trim(s["beverages"], ["id", "ts_local", "category", "name", "brand", "volume_ml", "kcal",
                                                "sugar_g", "caffeine_mg", "protein_g", "confidence", "verification"]),
            "supplements": _trim(s["supplements"], ["ts_local", "name", "dose", "dose_unit"]),
            "weights": _trim(s["weights"], ["ts_local", "weight", "unit", "weight_kg", "context", "pre_tea_cups",
                                            "pre_water_ml", "washroom", "source", "notes"]),
            "observations": _trim(s["observations"], ["ts_local", "category", "value_num", "value_text", "notes"]),
            "workouts": [{k: w.get(k) for k in ("workout_type", "status", "duration_min", "rpe", "intensity",
                                                "skip_reason", "skip_judgement", "notes", "ts_local")} |
                         {"sets": _trim(w["sets"], ["exercise", "set_no", "reps", "weight_kg", "rpe"])}
                         for w in s["workouts"]],
            "meal_status": {k: v["status"] for k, v in s["meal_status"].items()},
            "per_meal": s["per_meal"], "scores": daily_scores(s), "findings": findings(s),
            "after_midnight": len(s["after_midnight_foods"]), "coach": coach,
            "report_at": rep["created_at"] if rep else None, "journal": j["content_md"] if j else None,
        }
    # weekly scorecards: ending on each logged day, plus the last 8 Sundays of WHOOP data
    ends = set(active_ids)
    all_days = sorted(set(whoop) | set(active_ids))
    if all_days:
        last = dt.date.fromisoformat(all_days[-1])
        sunday = last - dt.timedelta(days=(last.weekday() + 1) % 7)
        ends |= {(sunday - dt.timedelta(weeks=i)).isoformat() for i in range(8)}
        ends.add(all_days[-1])
    weekly = {}
    for e in sorted(ends):
        sc = weekly_scorecard(con, e)
        weekly[e] = {"scores": sc["scores"], "detail": sc["detail"], "logged_days": sc["logged_days"],
                     "recovery_mean": sc["recovery_mean"], "recovery_n": sc["recovery_n"]}
    weights = [dict(r) for r in con.execute(
        "SELECT day_id, ts_local, weight_kg, context, washroom, pre_tea_cups, pre_water_ml, source FROM weight_entries "
        "WHERE deleted=0 ORDER BY ts_utc")]
    measurements = [dict(r) for r in con.execute(
        "SELECT ts_local, site, value, unit FROM body_measurements WHERE deleted=0 ORDER BY ts_utc")]
    logged_workouts = [dict(r) for r in con.execute(
        "SELECT day_id, workout_type, status, duration_min, rpe, skip_judgement FROM workout_entries WHERE deleted=0 "
        "ORDER BY day_id")]
    ins = [dict(r) for r in con.execute(
        "SELECT title, observation, confidence, n_total, effect_size, p_value, alternatives, experiment, last_seen, "
        "times_confirmed FROM insights WHERE confidence IN ('high','moderate','low') AND status='active' "
        "ORDER BY CASE confidence WHEN 'high' THEN 0 WHEN 'moderate' THEN 1 ELSE 2 END, ABS(effect_size) DESC LIMIT 12")]
    goals = [dict(r) for r in con.execute("SELECT goal_type, description, target_value, target_unit, target_date, "
                                          "status FROM goals WHERE status='active' ORDER BY priority")]
    kb = [dict(r) for r in con.execute("SELECT category, statement, confidence FROM knowledge_base WHERE status='active' "
                                       "ORDER BY updated_at DESC LIMIT 20")]
    tasks = [dict(r) for r in con.execute("SELECT name, schedule_local, mechanism, status, verified_at FROM scheduled_tasks "
                                          "ORDER BY id")]
    return {
        "meta": {"generated_at": utcnow_str(), "first_day": all_days[0] if all_days else None,
                 "last_day": all_days[-1] if all_days else None,
                 "last_logged_day": active_ids[-1] if active_ids else None,
                 "last_scored_day": max((d for d, w in whoop.items() if w.get("recovery") is not None), default=None),
                 "whoop_days": len(whoop), "logged_days": len(active_ids)},
        "profile": {k: v for k, v in get_profile(con).items()}, "targets": get_targets(con), "goals": goals,
        "whoop": whoop, "whoop_workouts": whoop_workouts, "days": days, "weekly": weekly, "weights": weights,
        "measurements": measurements, "logged_workouts": logged_workouts, "insights": ins,
        "checkins": [{k: c[k] for k in ("id", "day_id", "rule", "priority", "question", "status", "times_asked")}
                     for c in open_checkins(con)],
        "knowledge": kb, "scheduled_tasks": tasks,
        "methods": {"daily": SCORE_METHOD, "weekly": SCORECARD_METHOD},
    }


def _embed(data: dict) -> str:
    raw = json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))
    return raw.replace("</", "<\\/").replace("<!--", "<\\!--")


def render(data: dict | None, live=False) -> str:
    html = TEMPLATE.read_text(encoding="utf-8")
    payload = "null" if live else _embed(data)
    return html.replace("/*__HS_DATA__*/null", payload)


def build(con, out: Path | None = None) -> Path:
    out = out or OUT
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(build_data(con)), encoding="utf-8")
    return out


def serve(port=8765, host="127.0.0.1"):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/api/data"):
                con = connect()
                body = json.dumps(build_data(con), default=str).encode()
                con.close()
                ctype = "application/json"
            elif self.path in ("/", "/index.html"):
                body = render(None, live=True).encode()
                ctype = "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    with socketserver.TCPServer((host, port), H) as httpd:
        print(f"Live dashboard on http://{host}:{port}/  (Ctrl+C to stop; data re-read from SQLite on every load)")
        httpd.serve_forever()
