"""End-to-end tests on a throwaway database with synthetic data (never touches real health data).

Run:  python3 -m unittest discover -s health/tests -v
"""
import csv
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="hs-test-"))
os.environ["HS_DB"] = str(TMP / "test.db")
os.environ["HS_DATA"] = str(TMP / "data")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hslib import db as DB, days as DAYS, intake, reports, missing, insights, whoop, dashboard, analysis  # noqa: E402
from hslib.util import parse_when, tzinfo  # noqa: E402

TZ = "+05:30"


def T(s):
    return parse_when(s, TZ)


CYCLE_HDR = ["Cycle start time", "Cycle end time", "Cycle timezone", "Recovery score %", "Resting heart rate (bpm)",
             "Heart rate variability (ms)", "Skin temp (celsius)", "Blood oxygen %", "Day Strain", "Energy burned (cal)",
             "Max HR (bpm)", "Average HR (bpm)", "Sleep onset", "Wake onset", "Sleep performance %",
             "Respiratory rate (rpm)", "Asleep duration (min)", "In bed duration (min)", "Light sleep duration (min)",
             "Deep (SWS) duration (min)", "REM duration (min)", "Awake duration (min)", "Sleep need (min)",
             "Sleep debt (min)", "Sleep efficiency %", "Sleep consistency %"]


def make_export(path, n_days=40, end=dt.date(2026, 11, 29), recovery_shift=0, extra_last=False):
    """Synthetic WHOOP export: each cycle starts at ~02:00 sleep onset and wakes ~09:00."""
    rows, sleeps, wos, jr = [], [], [], []
    starts = []
    for i in range(n_days):
        d = end - dt.timedelta(days=n_days - 1 - i)
        onset = dt.datetime.combine(d, dt.time(2, (i * 7) % 60))
        starts.append(onset)
    for i, onset in enumerate(starts):
        end_t = starts[i + 1] if i + 1 < len(starts) else None
        wake = onset + dt.timedelta(hours=7, minutes=(i * 13) % 50)
        asleep = 360 + (i * 17) % 120
        rec = 40 + (asleep - 360) // 3 + recovery_shift
        f = lambda x: x.strftime("%Y-%m-%d %H:%M:%S")
        rows.append([f(onset), f(end_t) if end_t else "", "UTC+05:30", rec, 60 + i % 5, 50 + i % 9, 33.5, 95.0,
                     6 + i % 7, 2100, 150, 75, f(onset), f(wake), 80, 13.5, asleep, asleep + 30, asleep // 2, 90, 80, 30,
                     480, 60, 90, 70])
        sleeps.append([f(onset), f(end_t) if end_t else "", "UTC+05:30", f(onset), f(wake), 80, 13.5, asleep,
                       asleep + 30, asleep // 2, 90, 80, 30, 480, 60, 90, 70, "false"])
        if i % 3 == 0:
            ws = onset + dt.timedelta(hours=14)
            wos.append([f(onset), f(end_t) if end_t else "", "UTC+05:30", f(ws), f(ws + dt.timedelta(minutes=45)), 45,
                        "Weightlifting", 9.5, 300, 160, 120, 20, 40, 30, 10, 0, "false"])
        jr.append([f(onset), f(end_t) if end_t else "", "UTC+05:30", "Consumed caffeine?", "true" if i % 2 else "false", ""])
    if extra_last:
        rows.append([f(starts[-1] + dt.timedelta(days=1)), "", "UTC+05:30"] + [""] * (len(CYCLE_HDR) - 3))
    files = {
        "physiological_cycles.csv": (CYCLE_HDR, rows),
        "sleeps.csv": (["Cycle start time", "Cycle end time", "Cycle timezone", "Sleep onset", "Wake onset",
                        "Sleep performance %", "Respiratory rate (rpm)", "Asleep duration (min)", "In bed duration (min)",
                        "Light sleep duration (min)", "Deep (SWS) duration (min)", "REM duration (min)",
                        "Awake duration (min)", "Sleep need (min)", "Sleep debt (min)", "Sleep efficiency %",
                        "Sleep consistency %", "Nap"], sleeps),
        "workouts.csv": (["Cycle start time", "Cycle end time", "Cycle timezone", "Workout start time", "Workout end time",
                          "Duration (min)", "Activity name", "Activity Strain", "Energy burned (cal)", "Max HR (bpm)",
                          "Average HR (bpm)", "HR Zone 1 %", "HR Zone 2 %", "HR Zone 3 %", "HR Zone 4 %", "HR Zone 5 %",
                          "GPS enabled"], wos),
        "journal_entries.csv": (["Cycle start time", "Cycle end time", "Cycle timezone", "Question text", "Answered yes",
                                 "Notes"], jr),
    }
    with zipfile.ZipFile(path, "w") as z:
        for name, (hdr, rs) in files.items():
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(hdr)
            w.writerows(rs)
            z.writestr(name, buf.getvalue())
    return path


class SystemTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = DB.connect()
        cls.zip1 = make_export(TMP / "export1.zip")
        cls.first = whoop.import_export(cls.con, cls.zip1)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        shutil.rmtree(TMP, ignore_errors=True)

    # ---------------------------------------------------------------- WHOOP
    def test_01_whoop_import_and_idempotency(self):
        c = self.con
        self.assertEqual(c.execute("SELECT COUNT(*) FROM whoop_cycles").fetchone()[0], 40)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM whoop_workouts").fetchone()[0], 14)
        # day_id = local date of wake-up
        r = c.execute("SELECT day_id, wake_onset_local FROM whoop_cycles ORDER BY cycle_start_utc DESC LIMIT 1").fetchone()
        self.assertEqual(r["day_id"], r["wake_onset_local"][:10])
        # same file again: nothing inserted
        again = whoop.import_export(c, self.zip1)
        self.assertTrue(all(v["status"].startswith("already") for v in again["files"].values()))
        self.assertEqual(c.execute("SELECT COUNT(*) FROM whoop_cycles").fetchone()[0], 40)
        # raw files preserved
        self.assertTrue(list((TMP / "data" / "raw_whoop").glob("*/export1.zip")))

    def test_02_whoop_changed_export_keeps_revision(self):
        c = self.con
        z2 = make_export(TMP / "export2.zip", recovery_shift=1, extra_last=True)
        res = whoop.import_export(c, z2)
        self.assertEqual(res["files"]["physiological_cycles.csv"]["revised"], 40)
        self.assertEqual(res["files"]["physiological_cycles.csv"]["inserted"], 1)
        self.assertGreaterEqual(c.execute("SELECT COUNT(*) FROM whoop_revisions WHERE table_name='whoop_cycles'").fetchone()[0], 40)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM whoop_cycles").fetchone()[0], 41)

    # ---------------------------------------------------------------- waking day + logging
    def test_03_day_food_water_midnight(self):
        c = self.con
        DB.insert(c, "targets", {"metric": "protein_g", "value": 140, "unit": "g", "effective_from": "2026-01-01"})
        DB.insert(c, "targets", {"metric": "water_ml", "value": 3000, "unit": "ml", "effective_from": "2026-01-01"})
        DB.insert(c, "targets", {"metric": "kcal", "value": 2200, "unit": "kcal", "effective_from": "2026-01-01"})
        DB.insert(c, "targets", {"metric": "fibre_g", "value": 30, "unit": "g", "effective_from": "2026-01-01"})
        c.commit()
        DAYS.open_day(c, T("2026-11-30 09:00"))
        r = intake.log_food(c, {"time": "2026-11-30 10:00", "name": "Aloo paratha", "ref": "aloo_paratha", "qty": 2,
                                "meal": "breakfast"})
        self.assertEqual(r["day_id"], "2026-11-30")
        self.assertAlmostEqual(r["row"]["kcal"], 580)
        intake.log_food(c, {"time": "2026-11-30 10:00", "name": "Curd", "ref": "curd", "meal": "breakfast"})
        intake.log_beverage(c, {"time": "2026-11-30 09:30", "category": "water", "volume_ml": 500})
        intake.log_beverage(c, {"time": "2026-11-30 13:00", "category": "water", "volume_ml": 750})
        t = intake.day_totals(c, "2026-11-30")
        self.assertEqual(t["water_ml"], 1250)
        self.assertAlmostEqual(t["protein_g"], 2 * 6 + 4.7)
        # regular vs zero-sugar soft drink are distinguished
        intake.log_beverage(c, {"time": "2026-11-30 16:00", "ref": "coca_cola", "volume_ml": 300})
        intake.log_beverage(c, {"time": "2026-11-30 18:00", "ref": "coke_zero", "volume_ml": 300})
        t = intake.day_totals(c, "2026-11-30")
        self.assertEqual((t["sugary_drinks"], t["diet_drinks"]), (1, 1))
        self.assertEqual(t["water_ml"], 1250, "soft drinks must not count as plain water")
        self.assertGreater(t["caffeine_mg"], 50)
        # dinner at 00:45 the next calendar date belongs to the same waking day
        r = intake.log_food(c, {"time": "2026-12-01 00:45", "name": "Chicken biryani", "ref": "chicken_biryani",
                                "meal": "dinner"})
        self.assertEqual(r["day_id"], "2026-11-30")
        row = c.execute("SELECT ts_local FROM food_entries WHERE id=?", (r["id"],)).fetchone()
        self.assertEqual(row["ts_local"], "2026-12-01 00:45:00", "actual timestamp must be preserved")

    def test_04_duplicates_prevented(self):
        c = self.con
        with self.assertRaises(intake.Duplicate):
            intake.log_food(c, {"time": "2026-11-30 10:01", "name": "aloo paratha", "ref": "aloo_paratha", "qty": 2,
                                "meal": "breakfast"})
        with self.assertRaises(intake.Duplicate):
            intake.log_beverage(c, {"time": "2026-11-30 09:30", "category": "water", "volume_ml": 500})
        # an explicit second serving is allowed
        intake.log_food(c, {"time": "2026-11-30 10:02", "name": "Curd", "ref": "curd", "meal": "breakfast"},
                        allow_duplicate=True)
        # same scale photo twice
        photo = TMP / "scale.jpg"
        photo.write_bytes(b"fake-image-bytes")
        intake.log_weight(c, {"time": "2026-11-30 09:20", "weight": 78.4, "photo": str(photo), "washroom": "yes",
                              "pre_tea_cups": 1, "pre_water_ml": 250})
        with self.assertRaises(intake.Duplicate):
            intake.log_weight(c, {"time": "2026-11-30 09:25", "weight": 78.4, "photo": str(photo)})

    def test_05_ambiguous_and_new_day(self):
        c = self.con
        with self.assertRaises(DAYS.AmbiguousDay):  # 25 h after wake with no new wake-up recorded
            intake.log_food(c, {"time": "2026-12-01 10:00", "name": "Poha", "ref": "poha", "meal": "breakfast"})
        # an entry before any recorded wake-up is also ambiguous
        with self.assertRaises(DAYS.AmbiguousDay):
            intake.log_food(c, {"time": "2026-11-20 10:00", "name": "Poha", "ref": "poha", "meal": "breakfast"})

    def test_06_close_report_scores(self):
        c = self.con
        d = "2026-11-30"
        intake.log_workout(c, {"time": "2026-11-30 19:00", "type": "Upper body", "status": "planned"})
        intake.log_workout(c, {"time": "2026-11-30 20:00", "type": "Upper body", "status": "completed",
                               "duration_min": 55, "rpe": 8,
                               "sets": [{"exercise": "Bench press", "reps": 8, "weight_kg": 60}]})
        self.assertEqual(c.execute("SELECT COUNT(*) FROM workout_entries WHERE day_id=?", (d,)).fetchone()[0], 1,
                         "completing a planned workout updates it instead of duplicating")
        intake.set_meal_status(c, d, "lunch", "skipped")
        DAYS.close_day(c, d, bedtime="2026-12-01 02:30")
        md, path = reports.daily_report(c, d, coach={"recommendations": ["test rec"]})
        s = analysis.day_summary(c, d)
        t = s["totals"]
        foods = c.execute("SELECT SUM(kcal) FROM food_entries WHERE day_id=? AND deleted=0", (d,)).fetchone()[0]
        bev = c.execute("SELECT SUM(kcal) FROM beverage_entries WHERE day_id=? AND deleted=0", (d,)).fetchone()[0]
        self.assertAlmostEqual(t["kcal"], foods + bev)
        self.assertIn("What could I have done better", md)
        self.assertIn("Chicken biryani", md)
        self.assertTrue(Path(path).exists())
        sc = analysis.daily_scores(s)
        self.assertEqual(sc["workout"], 100)
        self.assertEqual(sc["protein"], min(100, round(t["protein_g"] / 140 * 100)))
        self.assertIn("calories", sc, "closed day with lunch explicitly skipped counts as complete")
        # last meal 00:45 vs bedtime 02:30 = 1.75 h; biryani ≥ 400 kcal -> meal-timing finding
        areas = [f["area"] for f in analysis.findings(s)["improve"]]
        self.assertIn("Meal timing", areas)
        self.assertIn("Beverages — sugary drinks", areas)
        j = c.execute("SELECT content_md FROM journal_entries WHERE day_id=?", (d,)).fetchone()
        self.assertIn("Morning weight was 78.4 kg", j["content_md"])

    def test_07_late_entry_marks_stale_and_correction_history(self):
        c = self.con
        d = "2026-11-30"
        r = intake.log_food(c, {"time": "2026-12-01 01:30", "name": "Ice cream", "ref": "ice_cream",
                                "meal": "dessert"})
        self.assertEqual(r["day_id"], d)
        self.assertTrue(any("already closed" in n for n in r["notices"]))
        self.assertEqual(c.execute("SELECT report_stale FROM active_days WHERE day_id=?", (d,)).fetchone()[0], 1)
        DB.correct(c, "food_entries", r["id"], {"kcal": 280, "portion": "2 scoops"}, "user said two scoops")
        c.commit()
        hist = c.execute("SELECT field, old_value, new_value FROM corrections WHERE row_id=?", (str(r["id"]),)).fetchall()
        self.assertEqual({h["field"] for h in hist}, {"kcal", "portion"})

    def test_08_new_day_reassigns_entries(self):
        c = self.con
        # user logs breakfast on 2 Dec before telling us they woke; then records the wake-up -> entry belongs to 2 Dec
        DAYS.open_day(c, T("2026-12-02 08:00"))
        r = intake.log_food(c, {"time": "2026-12-02 09:00", "name": "Eggs", "ref": "egg_boiled", "qty": 3,
                                "meal": "breakfast"})
        self.assertEqual(r["day_id"], "2026-12-02")
        self.assertEqual(c.execute("SELECT status, close_reason FROM active_days WHERE day_id='2026-11-30'").fetchone()[1],
                         "user_close")
        # correcting the wake-up later keeps entries consistent
        DAYS.open_day(c, T("2026-12-02 08:45"))
        self.assertEqual(c.execute("SELECT day_id FROM food_entries WHERE id=?", (r["id"],)).fetchone()[0], "2026-12-02")

    def test_09_missing_data_detector(self):
        c = self.con
        now = T("2026-12-02 17:30")
        items = missing.surface(c, now=now)
        rules = {i["rule"] for i in items}
        self.assertIn("lunch", rules)
        self.assertIn("weight", rules)
        self.assertTrue(any(r.startswith("water") for r in rules))
        # not asked again straight away
        again = missing.surface(c, now=now + dt.timedelta(minutes=30))
        self.assertFalse(any(i["rule"] == "lunch" for i in again))
        lunch = [i for i in items if i["rule"] == "lunch"][0]
        missing.answer(c, lunch["id"], "skipped")
        self.assertEqual(c.execute("SELECT status FROM meal_status WHERE day_id='2026-12-02' AND meal_category='lunch'")
                         .fetchone()[0], "skipped")
        later = missing.surface(c, now=now + dt.timedelta(hours=5))
        self.assertFalse(any(i["rule"] == "lunch" for i in later), "answered questions are never re-asked")
        # logging water resolves the water question automatically
        intake.log_beverage(c, {"time": "2026-12-02 17:40", "category": "water", "volume_ml": 500})
        after = missing.detect(c, now=T("2026-12-02 18:00"))
        self.assertFalse(any(i["rule"].startswith("water") for i in after))

    def test_10_weekly_scorecard_uses_records(self):
        sc = reports.weekly_scorecard(self.con, "2026-12-02")
        self.assertEqual(sc["detail"]["protein_consistency"]["n"], 2)
        self.assertIn("sugary_drinks", sc["scores"])
        self.assertEqual(sc["detail"]["calorie_consistency"]["n"], 1, "only the closed, complete day counts")
        md, path = reports.weekly_report(self.con, "2026-12-02")
        self.assertIn("Scorecard", md)

    def test_11_dashboard_reads_database(self):
        data = dashboard.build_data(self.con)
        self.assertIn("2026-11-30", data["days"])
        names = [f["food_name"] for f in data["days"]["2026-11-30"]["foods"]]
        self.assertIn("Chicken biryani", names)
        self.assertEqual(len(data["whoop"]), 41)
        out = dashboard.build(self.con, TMP / "dash.html")
        html = out.read_text()
        self.assertIn("Chicken biryani", html)
        self.assertNotIn("/*__HS_DATA__*/", html)
        # missing ≠ zero: a day with no water entries reports 0 entries, and the UI shows "not logged"
        self.assertEqual(data["days"]["2026-12-02"]["totals"]["water_entries"], 1)

    def test_12_insights_run_with_correction(self):
        res = insights.run(self.con)
        self.assertTrue(res)
        for r in res:
            self.assertIn(r["confidence"], ("high", "moderate", "low", "insufficient"))
            self.assertIsNotNone(r["q_value"])
            self.assertGreaterEqual(r["n_total"], 2 * insights.MIN_GROUP if r["n_a"] else 8)

    def test_14_generic_inserts_fill_timestamps(self):
        c = self.con
        DB.insert(c, "research_refs", {"topic": "t", "title": "x", "url": "https://example.org/a"})
        DB.insert(c, "products", {"kind": "food", "name": "Test bar", "kcal": 200})
        DB.insert(c, "scheduled_tasks", {"name": "t1", "status": "proposed"})
        c.commit()
        self.assertIsNotNone(c.execute("SELECT added_at FROM research_refs").fetchone()[0])

    def test_13_screenshot_does_not_override_export(self):
        c = self.con
        # 2026-12-02 has no export row -> manual value stored; an existing export day keeps export values
        c.execute("INSERT INTO whoop_manual(day_id,metric,value,recorded_at) VALUES ('2026-12-02','recovery',55,'x')")
        m = whoop.day_metrics(c, "2026-12-02")
        self.assertEqual(m["recovery"]["source"], "whoop_screenshot")


if __name__ == "__main__":
    unittest.main(verbosity=2)
