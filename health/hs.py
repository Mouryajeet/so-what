#!/usr/bin/env python3
"""hs — Personal Health System command line.

Run from anywhere:  python3 health/hs.py <command> ...   (see README.md for the full command list)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hslib import db as DB  # noqa: E402
from hslib import days as DAYS, intake, reports, missing, insights, whoop, whoop_report, dashboard  # noqa: E402
from hslib.util import parse_when, now_local, DATA_DIR, md_table, clock, utcnow_str, sha256_file  # noqa: E402


def J(args):
    if getattr(args, "json_file", None):
        return json.loads(Path(args.json_file).read_text())
    if getattr(args, "json", None):
        return json.loads(args.json)
    return {}


def out(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str) if not isinstance(obj, str) else obj)


def _ack(con, res, label):
    for n in res.get("notices", []):
        print("NOTE:", n)
    print(f"Logged #{res['id']} → day {res['day_id']}: {label}")
    if res.get("day_id"):
        print(intake.ack_line(con, res["day_id"]))


def main(argv=None):
    p = argparse.ArgumentParser(prog="hs", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def jsonargs(sp):
        sp.add_argument("--json")
        sp.add_argument("--json-file")
        sp.add_argument("--allow-duplicate", action="store_true")
        sp.add_argument("--force", action="store_true", help="accept an entry >22h after wake-up")

    sub.add_parser("init")
    sp = sub.add_parser("import-whoop"); sp.add_argument("path")
    sub.add_parser("whoop-report")
    sp = sub.add_parser("day"); sp.add_argument("action", choices=["open", "close", "reopen", "status", "list"])
    sp.add_argument("--wake"); sp.add_argument("--source", default="user"); sp.add_argument("--day")
    sp.add_argument("--bedtime"); sp.add_argument("--notes")
    sp = sub.add_parser("log"); sp.add_argument("kind", choices=["food", "drink", "water", "weight", "measure", "workout",
                                                                 "note", "supplement", "photo"])
    sp.add_argument("amount", nargs="?", help="ml for `log water`"); sp.add_argument("--time"); jsonargs(sp)
    sp = sub.add_parser("meal-status"); sp.add_argument("day"); sp.add_argument("meal"); sp.add_argument("status")
    sp.add_argument("--note")
    sp = sub.add_parser("whoop-manual", help="store values read from a WHOOP screenshot")
    sp.add_argument("--day", required=True); sp.add_argument("--screenshot"); sp.add_argument("--screen-type")
    sp.add_argument("--shown-date"); jsonargs(sp)
    sp = sub.add_parser("correct"); sp.add_argument("table"); sp.add_argument("id"); sp.add_argument("changes", nargs="+")
    sp.add_argument("--reason", required=True)
    sp = sub.add_parser("delete"); sp.add_argument("table"); sp.add_argument("id"); sp.add_argument("--reason", required=True)
    sp = sub.add_parser("product"); sp.add_argument("action", choices=["add", "list", "show"]); sp.add_argument("--id")
    sp.add_argument("--search"); jsonargs(sp)
    sp = sub.add_parser("supplement"); sp.add_argument("action", choices=["add", "list", "stop"]); sp.add_argument("--id"); jsonargs(sp)
    sp = sub.add_parser("medication"); sp.add_argument("action", choices=["add", "list"]); jsonargs(sp)
    sp = sub.add_parser("profile"); sp.add_argument("action", choices=["set", "show", "history"])
    sp.add_argument("key", nargs="?"); sp.add_argument("value", nargs="?"); sp.add_argument("--unit")
    sp.add_argument("--category"); sp.add_argument("--source", default="user"); sp.add_argument("--confidence", default="confirmed")
    sp.add_argument("--notes")
    sp = sub.add_parser("goal"); sp.add_argument("action", choices=["add", "list", "update"]); sp.add_argument("--id"); jsonargs(sp)
    sp = sub.add_parser("target"); sp.add_argument("action", choices=["set", "show"]); sp.add_argument("metric", nargs="?")
    sp.add_argument("value", nargs="?", type=float); sp.add_argument("unit", nargs="?"); sp.add_argument("--from", dest="eff")
    sp.add_argument("--rationale")
    sp = sub.add_parser("kb"); sp.add_argument("action", choices=["add", "list"]); sp.add_argument("category", nargs="?")
    sp.add_argument("statement", nargs="?"); sp.add_argument("--evidence"); sp.add_argument("--confidence", default="medium")
    sp = sub.add_parser("report"); sp.add_argument("kind", choices=["daily", "weekly", "monthly"]); sp.add_argument("period", nargs="?")
    sp.add_argument("--coach", help="JSON file with coaching notes"); sp.add_argument("--no-save", action="store_true")
    sp = sub.add_parser("journal"); sp.add_argument("day", nargs="?"); sp.add_argument("--reflection")
    sp = sub.add_parser("search"); sp.add_argument("term")
    sp = sub.add_parser("missing"); sp.add_argument("--day"); sp.add_argument("--no-record", action="store_true")
    sp = sub.add_parser("checkin"); sp.add_argument("action", choices=["answer", "list"]); sp.add_argument("id", nargs="?", type=int)
    sp.add_argument("status", nargs="?"); sp.add_argument("--text"); sp.add_argument("--hours", type=float, default=3)
    sp = sub.add_parser("insights"); sp.add_argument("--include-private", action="store_true"); sp.add_argument("--all", action="store_true")
    sp = sub.add_parser("scorecard"); sp.add_argument("end", nargs="?")
    sp = sub.add_parser("dashboard"); sp.add_argument("action", choices=["build", "serve"]); sp.add_argument("--port", type=int, default=8765)
    sub.add_parser("status")
    sub.add_parser("validate")
    sub.add_parser("backup")
    sub.add_parser("export")
    sp = sub.add_parser("task"); sp.add_argument("action", choices=["add", "list", "update"]); jsonargs(sp)
    sp = sub.add_parser("research"); sp.add_argument("action", choices=["add", "list"]); jsonargs(sp)
    sp = sub.add_parser("sql", help="read-only query"); sp.add_argument("query")

    a = p.parse_args(argv)
    con = DB.connect()
    tz = DB.user_tz(con)

    try:
        return dispatch(a, con, tz)
    except (DAYS.AmbiguousDay, intake.Duplicate) as e:
        print(f"NEEDS INPUT: {e}")
        return 2
    except ValueError as e:
        print(f"ERROR: {e}")
        return 1


def dispatch(a, con, tz):
    c = a.cmd
    if c == "init":
        print(f"Database ready at {DB.db_path()}")
    elif c == "import-whoop":
        out(whoop.import_export(con, a.path))
    elif c == "whoop-report":
        md, data = whoop_report.build(con)
        path = DATA_DIR / "reports" / "whoop" / "whoop_report_latest.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(md, encoding="utf-8")
        last = data.get("last_scored_day") or "-"
        DB.insert(con, "reports", {"kind": "whoop", "period_start": data.get("first_day", "-"), "period_end": last,
                                   "file_path": str(path), "content_md": md, "data_json": json.dumps(data, default=str)})
        con.commit()
        print(md)
        print(f"\nSaved: {path}")
    elif c == "day":
        if a.action == "open":
            r = DAYS.open_day(con, parse_when(a.wake, tz), a.source, a.notes)
            print("\n".join(r["messages"]))
            sug = None
        elif a.action == "close":
            d = DAYS.close_day(con, a.day, a.bedtime)
            print(f"Closed day {d}. Generate the report with: hs report daily {d}")
        elif a.action == "reopen":
            DAYS.reopen_day(con, a.day)
            print(f"Reopened {a.day}")
        elif a.action == "status":
            d = DAYS.get_day(con, a.day) if a.day else DAYS.current_day(con)
            if not d:
                print("No active day. Open one with: hs day open --wake HH:MM")
                sug = DAYS.whoop_wake_suggestion(con, now_local(tz))
                if sug:
                    print(f"WHOOP shows a wake-up at {sug['wake_onset_local']} (day {sug['day_id']}).")
            else:
                print(f"Day {d['day_id']} — {d['status']}; woke {d['wake_ts_local']} ({d['wake_source']})"
                      + (" — REPORT STALE" if d["report_stale"] else ""))
                print(intake.ack_line(con, d["day_id"]))
        else:
            rows = con.execute("SELECT day_id, wake_ts_local, status, close_reason, report_stale FROM active_days "
                               "ORDER BY day_id DESC LIMIT 30").fetchall()
            print(md_table(["Day", "Woke", "Status", "Closed by", "Report stale"], [list(r) for r in rows]))
    elif c == "log":
        data = J(a)
        if a.time:
            data["time"] = a.time
        k = a.kind
        if k == "food":
            r = intake.log_food(con, data, a.allow_duplicate, a.force)
            row = r["row"]
            _ack(con, r, f"{row['food_name']} ({row.get('portion') or ''}) ~{row.get('kcal') or '?'} kcal, "
                         f"{row.get('protein_g') or '?'} g protein [{row['confidence']}, {row['verification']}]")
        elif k in ("drink", "water"):
            if k == "water":
                data.setdefault("category", "water")
                if a.amount:
                    data["volume_ml"] = float(a.amount)
            r = intake.log_beverage(con, data, a.allow_duplicate, a.force)
            row = r["row"]
            extra = [f"{row.get('kcal'):.0f} kcal" if row.get("kcal") else None,
                     f"{row.get('sugar_g'):.0f} g sugar" if row.get("sugar_g") else None,
                     f"{row.get('caffeine_mg'):.0f} mg caffeine" if row.get("caffeine_mg") else None]
            _ack(con, r, f"{row['name']} {row.get('volume_ml') or '?'} ml" +
                 (" — " + ", ".join(x for x in extra if x) if any(extra) else ""))
        elif k == "weight":
            r = intake.log_weight(con, data, a.force)
            for n in r["notices"]:
                print("NOTE:", n)
            print(f"Logged weight #{r['id']}: {r['row']['weight']} {r['row']['unit']} at {r['row']['ts_local']} "
                  f"(day {r['day_id']}, {r['row']['context']}, washroom: {r['row']['washroom']})")
            print(weight_summary(con))
        elif k == "measure":
            r = intake.log_measurement(con, data, a.force)
            print(f"Logged measurement #{r['id']}")
        elif k == "workout":
            r = intake.log_workout(con, data, a.force)
            for n in r["notices"]:
                print("NOTE:", n)
            print(f"{'Updated planned' if r['updated_planned'] else 'Logged'} workout #{r['id']} → day {r['day_id']}")
        elif k == "note":
            r = intake.log_observation(con, data, a.force)
            print(f"Logged observation #{r['id']} → day {r['day_id']}")
        elif k == "supplement":
            r = intake.log_supplement(con, data, a.force)
            _ack(con, r, data["name"])
        elif k == "photo":
            r = intake.log_progress_photo(con, data)
            print(f"Stored progress photo #{r['id']} at {r['path']}")
    elif c == "meal-status":
        intake.set_meal_status(con, a.day, a.meal, a.status, a.note)
        print(f"{a.day}: {a.meal} marked {a.status}")
    elif c == "whoop-manual":
        data = J(a)
        sid = None
        if a.screenshot:
            sha = sha256_file(a.screenshot)
            ex = con.execute("SELECT id, day_id FROM whoop_screenshots WHERE sha256=?", (sha,)).fetchone()
            if ex:
                print(f"NEEDS INPUT: this screenshot was already processed (id {ex['id']}, day {ex['day_id']}).")
                return 2
            dest = DATA_DIR / "photos" / "whoop_screenshots" / f"{a.day}_{sha[:10]}{Path(a.screenshot).suffix.lower()}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(Path(a.screenshot).read_bytes())
            sid = DB.insert(con, "whoop_screenshots", {"sha256": sha, "file_path": str(dest), "screen_type": a.screen_type,
                                                       "shown_date": a.shown_date, "day_id": a.day,
                                                       "values_json": json.dumps(data)})
        export = whoop.day_cycle(con, a.day)
        for metric, value in data.items():
            if export is not None and metric in export.keys() and export[metric] is not None:
                same = abs(float(export[metric]) - float(value)) < 1e-6
                print(f"{metric}: export already has {export[metric]} ({'matches' if same else 'DIFFERS from screenshot ' + str(value)}); "
                      "export value kept.")
                continue
            con.execute("INSERT INTO whoop_manual(day_id,metric,value,screenshot_id,recorded_at) VALUES (?,?,?,?,?) "
                        "ON CONFLICT(day_id,metric) DO UPDATE SET value=excluded.value, screenshot_id=excluded.screenshot_id, "
                        "recorded_at=excluded.recorded_at", (a.day, metric, float(value), sid, utcnow_str()))
            print(f"{metric} = {value} saved for {a.day}")
        DB.mark_stale(con, a.day)
        con.commit()
    elif c == "correct":
        changes = {}
        for ch in a.changes:
            k, _, v = ch.partition("=")
            changes[k] = None if v.lower() == "null" else v
        applied = DB.correct(con, a.table, a.id, changes, a.reason)
        r = con.execute(f"SELECT day_id FROM {a.table} WHERE {DB.pk_col(con, a.table)}=?", (a.id,)).fetchone() \
            if "day_id" in [x[1] for x in con.execute(f"PRAGMA table_info({a.table})")] else None
        if r:
            DB.mark_stale(con, r["day_id"])
        con.commit()
        print("Corrected: " + "; ".join(f"{f}: {o} → {n}" for f, o, n in applied) if applied else "No change.")
    elif c == "delete":
        intake.soft_delete(con, a.table, a.id, a.reason)
        print(f"Deleted (soft) {a.table} #{a.id}; history kept.")
    elif c == "product":
        if a.action == "add":
            pid = intake.upsert_product(con, J(a))
            print(f"Product #{pid} saved")
        elif a.action == "show":
            out(dict(con.execute("SELECT * FROM products WHERE id=?", (a.id,)).fetchone()))
        else:
            q = "SELECT id, kind, brand, name, variant, serving_size, serving_unit, kcal, protein_g, sugar_g, caffeine_mg, verified FROM products"
            args = ()
            if a.search:
                q += " WHERE brand LIKE ? OR name LIKE ?"
                args = (f"%{a.search}%", f"%{a.search}%")
            rows = con.execute(q, args).fetchall()
            print(md_table([d[0] for d in con.execute(q, args).description], [list(r) for r in rows]))
    elif c == "supplement":
        if a.action == "add":
            sid = DB.insert(con, "supplement_inventory", J(a))
            con.commit()
            print(f"Supplement #{sid} added to inventory")
        elif a.action == "stop":
            DB.correct(con, "supplement_inventory", a.id, {"status": "stopped", "stopped": now_local(tz).date().isoformat()}, "stopped")
            con.commit()
        else:
            rows = con.execute("SELECT id, name, dose, dose_unit, frequency, purpose, status FROM supplement_inventory").fetchall()
            print(md_table(["id", "name", "dose", "unit", "frequency", "purpose", "status"], [list(r) for r in rows]))
    elif c == "medication":
        if a.action == "add":
            DB.insert(con, "medications", J(a))
            con.commit()
            print("Medication recorded")
        else:
            rows = con.execute("SELECT id, name, dose, frequency, reason, started, stopped FROM medications").fetchall()
            print(md_table(["id", "name", "dose", "frequency", "reason", "started", "stopped"], [list(r) for r in rows]))
    elif c == "profile":
        if a.action == "set":
            DB.set_profile(con, a.key, a.value, a.unit, a.category, a.source, a.confidence, a.notes)
            con.commit()
            print(f"profile.{a.key} = {a.value}")
        elif a.action == "history":
            rows = con.execute("SELECT key, old_value, new_value, changed_at FROM profile_history ORDER BY id").fetchall()
            print(md_table(["key", "old", "new", "changed"], [list(r) for r in rows]))
        else:
            rows = con.execute("SELECT category, key, value, unit, source, confidence, updated_at FROM profile ORDER BY category, key").fetchall()
            print(md_table(["category", "key", "value", "unit", "source", "confidence", "updated"], [list(r) for r in rows]))
    elif c == "goal":
        if a.action == "add":
            gid = DB.insert(con, "goals", J(a))
            con.commit()
            print(f"Goal #{gid} added")
        elif a.action == "update":
            DB.correct(con, "goals", a.id, J(a), "goal update")
            con.commit()
            print("Goal updated")
        else:
            rows = con.execute("SELECT id, goal_type, description, target_value, target_unit, target_date, status FROM goals").fetchall()
            print(md_table(["id", "type", "description", "target", "unit", "by", "status"], [list(r) for r in rows]))
    elif c == "target":
        if a.action == "set":
            eff = a.eff or now_local(tz).date().isoformat()
            DB.insert(con, "targets", {"metric": a.metric, "value": a.value, "unit": a.unit, "effective_from": eff,
                                       "rationale": a.rationale})
            con.commit()
            print(f"Target {a.metric} = {a.value} {a.unit} from {eff}")
        else:
            out(DB.get_targets(con))
    elif c == "kb":
        if a.action == "add":
            DB.insert(con, "knowledge_base", {"category": a.category, "statement": a.statement, "evidence": a.evidence,
                                              "confidence": a.confidence})
            con.commit()
            print("Knowledge saved")
        else:
            rows = con.execute("SELECT id, category, statement, confidence, updated_at FROM knowledge_base WHERE status='active'").fetchall()
            print(md_table(["id", "category", "statement", "confidence", "updated"], [list(r) for r in rows]))
    elif c == "report":
        coach = json.loads(Path(a.coach).read_text()) if a.coach else None
        if a.kind == "daily":
            d = a.period or DAYS.current_day(con)["day_id"]
            md, path = reports.daily_report(con, d, coach, save=not a.no_save)
        elif a.kind == "weekly":
            end = a.period or now_local(tz).date().isoformat()
            md, path = reports.weekly_report(con, end, coach, save=not a.no_save)
        else:
            month = a.period or now_local(tz).strftime("%Y-%m")
            md, path = reports.monthly_report(con, month, coach, save=not a.no_save)
        print(md)
        if path:
            print(f"\nSaved: {path}")
    elif c == "journal":
        d = a.day or DAYS.current_day(con)["day_id"]
        print(reports.build_journal(con, d, a.reflection))
    elif c == "search":
        search(con, a.term)
    elif c == "missing":
        items = missing.surface(con, day_id=a.day, record=not a.no_record)
        if not items:
            print("No gaps worth asking about right now.")
        for it in items:
            print(f"[#{it['id']} p{it['priority']}] {it['question']}")
    elif c == "checkin":
        if a.action == "answer":
            missing.answer(con, a.id, a.status, a.text, a.hours)
            print(f"Check-in #{a.id} → {a.status}")
        else:
            rows = missing.open_checkins(con)
            print(md_table(["id", "day", "rule", "status", "asked", "question"],
                           [[r["id"], r["day_id"], r["rule"], r["status"], r["times_asked"], r["question"]] for r in rows]))
    elif c == "insights":
        res = insights.run(con, a.include_private)
        md = insights.to_markdown(res)
        p = DATA_DIR / "reports" / "insights_latest.md"
        p.write_text(md, encoding="utf-8")
        print(md)
    elif c == "scorecard":
        end = a.end or now_local(tz).date().isoformat()
        sc = reports.weekly_scorecard(con, end)
        out({"days": sc["days"], "scores": sc["scores"], "detail": sc["detail"]})
    elif c == "dashboard":
        if a.action == "build":
            path = dashboard.build(con)
            print(f"Dashboard written: {path}")
        else:
            dashboard.serve(a.port)
    elif c == "status":
        d = DAYS.current_day(con)
        print(f"DB: {DB.db_path()}")
        for t in ("whoop_cycles", "active_days", "food_entries", "beverage_entries", "weight_entries", "workout_entries",
                  "products", "reports", "insights", "checkins"):
            print(f"  {t}: {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}")
        if d:
            print(f"Current day {d['day_id']} ({d['status']}), woke {d['wake_ts_local']}")
            print(intake.ack_line(con, d["day_id"]))
        prof = DB.get_profile(con)
        print(f"Profile fields: {len(prof)}; targets: {', '.join(DB.get_targets(con)) or 'none'}")
    elif c == "validate":
        problems = validate(con)
        print("\n".join(problems) if problems else "Validation passed: no problems found.")
    elif c == "backup":
        print(f"Backup written: {DB.backup(con)}")
    elif c == "export":
        print(f"CSV export written to {DB.export_csv(con)}")
    elif c == "task":
        data = J(a)
        if a.action == "add":
            DB.insert(con, "scheduled_tasks", data)
            con.commit()
            print("Task registered")
        elif a.action == "update":
            con.execute("UPDATE scheduled_tasks SET " + ", ".join(f"{k}=?" for k in data if k != "name") +
                        ", updated_at=? WHERE name=?", [v for k, v in data.items() if k != "name"] + [utcnow_str(), data["name"]])
            con.commit()
            print("Task updated")
        else:
            rows = con.execute("SELECT name, schedule_local, mechanism, external_id, status, verified_at FROM scheduled_tasks").fetchall()
            print(md_table(["name", "schedule", "mechanism", "id", "status", "verified"], [list(r) for r in rows]))
    elif c == "research":
        if a.action == "add":
            DB.insert(con, "research_refs", J(a))
            con.commit()
            print("Reference saved")
        else:
            rows = con.execute("SELECT id, topic, title, year, evidence_type, url FROM research_refs ORDER BY topic").fetchall()
            print(md_table(["id", "topic", "title", "year", "type", "url"], [list(r) for r in rows]))
    elif c == "sql":
        if not a.query.strip().lower().startswith(("select", "with", "pragma")):
            print("ERROR: read-only queries only")
            return 1
        cur = con.execute(a.query)
        rows = cur.fetchall()
        print(md_table([d[0] for d in cur.description], [list(r) for r in rows]))
    return 0


def weight_summary(con):
    from hslib.util import mean
    rows = con.execute("SELECT substr(ts_local,1,10) d, weight_kg FROM weight_entries WHERE deleted=0 AND context='morning' "
                       "ORDER BY ts_utc").fetchall()
    if not rows:
        return ""
    import datetime as dt
    last_d = dt.date.fromisoformat(rows[-1]["d"])
    w7 = [r["weight_kg"] for r in rows if (last_d - dt.date.fromisoformat(r["d"])).days < 7]
    w30 = [r["weight_kg"] for r in rows if (last_d - dt.date.fromisoformat(r["d"])).days < 30]
    prev = rows[-2]["weight_kg"] if len(rows) > 1 else None
    s = f"Weight: now {rows[-1]['weight_kg']:.1f} kg"
    if prev is not None:
        s += f" · previous {prev:.1f}"
    s += f" · 7-day avg {mean(w7):.1f} (n={len(w7)}) · 30-day avg {mean(w30):.1f} (n={len(w30)})"
    s += f" · since start {rows[-1]['weight_kg'] - rows[0]['weight_kg']:+.1f} kg"
    return s


def search(con, term):
    like = f"%{term}%"
    hits = []
    for r in con.execute("SELECT day_id, ts_local, food_name, meal_category FROM food_entries WHERE deleted=0 AND "
                         "(food_name LIKE ? OR description LIKE ? OR notes LIKE ? OR ingredients LIKE ?)", (like,) * 4):
        hits.append([r["day_id"], clock(r["ts_local"]), "food", f"{r['food_name']} ({r['meal_category']})"])
    for r in con.execute("SELECT day_id, ts_local, name, brand FROM beverage_entries WHERE deleted=0 AND "
                         "(name LIKE ? OR brand LIKE ? OR notes LIKE ?)", (like,) * 3):
        hits.append([r["day_id"], clock(r["ts_local"]), "drink", f"{r['name']} {r['brand'] or ''}"])
    for r in con.execute("SELECT day_id, workout_type, status FROM workout_entries WHERE deleted=0 AND "
                         "(workout_type LIKE ? OR notes LIKE ?)", (like,) * 2):
        hits.append([r["day_id"], "", "workout", f"{r['workout_type']} ({r['status']})"])
    for r in con.execute("SELECT day_id, ts_local, category, value_text, notes FROM observations WHERE deleted=0 AND "
                         "(value_text LIKE ? OR notes LIKE ? OR category LIKE ?)", (like,) * 3):
        hits.append([r["day_id"], clock(r["ts_local"]), r["category"], r["value_text"] or r["notes"]])
    for r in con.execute("SELECT day_id, name FROM supplement_entries WHERE deleted=0 AND name LIKE ?", (like,)):
        hits.append([r["day_id"], "", "supplement", r["name"]])
    for r in con.execute("SELECT id, brand, name FROM products WHERE brand LIKE ? OR name LIKE ? OR ingredients LIKE ?", (like,) * 3):
        hits.append(["—", "", "product", f"#{r['id']} {r['brand'] or ''} {r['name']}"])
    for r in con.execute("SELECT day_id FROM journal_entries WHERE content_md LIKE ? OR coach_notes LIKE ?", (like,) * 2):
        hits.append([r["day_id"], "", "journal", "mentioned in journal"])
    hits.sort(key=lambda x: x[0], reverse=True)
    print(md_table(["Day", "Time", "Type", "Match"], hits) if hits else f"No records mention '{term}'.")


def validate(con):
    """Integrity checks. Returns a list of human-readable problems (empty = OK)."""
    probs = []
    for t in ("food_entries", "beverage_entries", "supplement_entries", "observations"):
        for r in con.execute(f"SELECT id, day_id, ts_utc FROM {t} WHERE deleted=0"):
            d = con.execute("SELECT day_id FROM active_days WHERE wake_ts_utc <= ? ORDER BY wake_ts_utc DESC LIMIT 1",
                            (r["ts_utc"],)).fetchone()
            if d is None or d["day_id"] != r["day_id"]:
                probs.append(f"{t} #{r['id']}: assigned to {r['day_id']} but its timestamp falls in "
                             f"{d['day_id'] if d else 'no day'} (check wake times / explicit --day)")
    for r in con.execute("SELECT id, food_name, kcal, protein_g, carbs_g, fat_g FROM food_entries WHERE deleted=0 AND kcal>0 "
                         "AND protein_g IS NOT NULL AND carbs_g IS NOT NULL AND fat_g IS NOT NULL"):
        macro = 4 * r["protein_g"] + 4 * r["carbs_g"] + 9 * r["fat_g"]
        if abs(macro - r["kcal"]) / r["kcal"] > 0.25:
            probs.append(f"food #{r['id']} {r['food_name']}: kcal {r['kcal']:.0f} vs macros {macro:.0f} (>25% apart)")
    for t, cols in (("food_entries", ("kcal", "protein_g", "carbs_g", "fat_g", "fibre_g")),
                    ("beverage_entries", ("volume_ml", "kcal", "sugar_g", "caffeine_mg"))):
        for col in cols:
            n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE {col} < 0").fetchone()[0]
            if n:
                probs.append(f"{t}: {n} negative {col} values")
    ws = con.execute("SELECT id, ts_local, weight_kg FROM weight_entries WHERE deleted=0 AND context='morning' ORDER BY ts_utc").fetchall()
    for a, b in zip(ws, ws[1:]):
        if abs(b["weight_kg"] - a["weight_kg"]) / a["weight_kg"] > 0.03:
            probs.append(f"weight #{b['id']} {b['weight_kg']} kg on {b['ts_local'][:10]} differs >3% from previous "
                         f"({a['weight_kg']} kg) — confirm the reading")
    n = con.execute("SELECT COUNT(*) FROM (SELECT day_id FROM food_entries WHERE deleted=0 GROUP BY day_id, lower(food_name), "
                    "substr(ts_utc,1,16) HAVING COUNT(*)>1)").fetchone()[0]
    if n:
        probs.append(f"{n} possible duplicate food entries (same name, same minute)")
    for r in con.execute("SELECT day_id FROM active_days WHERE report_stale=1"):
        probs.append(f"day {r['day_id']}: edited after closing — regenerate its report")
    bad = con.execute("SELECT COUNT(*) FROM whoop_cycles WHERE recovery<0 OR recovery>100 OR hrv<=0 OR rhr<=20").fetchone()[0]
    if bad:
        probs.append(f"{bad} WHOOP cycles with out-of-range values")
    return probs


if __name__ == "__main__":
    sys.exit(main())
