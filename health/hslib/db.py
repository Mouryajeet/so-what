"""SQLite schema, connection and generic write helpers (with correction history)."""
from __future__ import annotations

import os
import shutil
import sqlite3
import datetime as dt
from pathlib import Path

from .util import DB_DEFAULT, DATA_DIR, utcnow_str, jdump

SCHEMA_VERSION = 1

SCHEMA = r"""
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- ------------------------------------------------------------ profile & goals
CREATE TABLE IF NOT EXISTS profile (
  key TEXT PRIMARY KEY, value TEXT NOT NULL, unit TEXT, category TEXT,
  source TEXT NOT NULL DEFAULT 'user', confidence TEXT DEFAULT 'confirmed',
  notes TEXT, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS profile_history (
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, old_value TEXT, new_value TEXT,
  reason TEXT, changed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS goals (
  id INTEGER PRIMARY KEY, goal_type TEXT NOT NULL, description TEXT NOT NULL,
  target_value REAL, target_unit TEXT, target_date TEXT, priority INTEGER DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, notes TEXT);
CREATE TABLE IF NOT EXISTS targets (
  id INTEGER PRIMARY KEY, metric TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL,
  effective_from TEXT NOT NULL, rationale TEXT, created_at TEXT NOT NULL);

-- ------------------------------------------------------------ waking days
CREATE TABLE IF NOT EXISTS active_days (
  day_id TEXT PRIMARY KEY,                 -- local date of wake-up, YYYY-MM-DD
  wake_ts_local TEXT NOT NULL, tz TEXT NOT NULL, wake_ts_utc TEXT NOT NULL,
  wake_source TEXT NOT NULL DEFAULT 'user', -- user | whoop | inferred
  status TEXT NOT NULL DEFAULT 'open',      -- open | closed
  closed_at TEXT, close_reason TEXT,        -- user_close | new_day
  bedtime_ts_local TEXT, report_stale INTEGER NOT NULL DEFAULT 0,
  reopened_count INTEGER NOT NULL DEFAULT 0, notes TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_days_wake ON active_days(wake_ts_utc);

-- ------------------------------------------------------------ intake
CREATE TABLE IF NOT EXISTS food_entries (
  id INTEGER PRIMARY KEY, day_id TEXT NOT NULL REFERENCES active_days(day_id),
  ts_local TEXT NOT NULL, tz TEXT NOT NULL, ts_utc TEXT NOT NULL, ts_confidence TEXT DEFAULT 'reported',
  meal_category TEXT NOT NULL, food_name TEXT NOT NULL, description TEXT, portion TEXT,
  quantity REAL, unit TEXT, prep_method TEXT, ingredients TEXT, tags TEXT,
  kcal REAL, kcal_low REAL, kcal_high REAL, protein_g REAL, carbs_g REAL, fat_g REAL,
  fibre_g REAL, sugar_g REAL, sodium_mg REAL, micronutrients_json TEXT,
  confidence TEXT NOT NULL DEFAULT 'medium',          -- high | medium | low
  verification TEXT NOT NULL DEFAULT 'estimated',     -- estimated | reference | label_verified
  source TEXT NOT NULL DEFAULT 'chat', product_id INTEGER REFERENCES products(id), reference_key TEXT,
  notes TEXT, deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_food_day ON food_entries(day_id);

CREATE TABLE IF NOT EXISTS beverage_entries (
  id INTEGER PRIMARY KEY, day_id TEXT NOT NULL REFERENCES active_days(day_id),
  ts_local TEXT NOT NULL, tz TEXT NOT NULL, ts_utc TEXT NOT NULL, ts_confidence TEXT DEFAULT 'reported',
  category TEXT NOT NULL,   -- water | soft_drink | diet_soft_drink | juice_packaged | juice_fresh | energy_drink
                            -- | coffee | tea | milk | buttermilk | electrolyte | protein_shake | alcohol | other
  name TEXT NOT NULL, brand TEXT, product_name TEXT, flavour TEXT, volume_ml REAL,
  kcal REAL, sugar_g REAL, caffeine_mg REAL, sodium_mg REAL, protein_g REAL, carbs_g REAL, fat_g REAL,
  fibre_g REAL, alcohol_g REAL,
  confidence TEXT NOT NULL DEFAULT 'medium', verification TEXT NOT NULL DEFAULT 'estimated',
  source TEXT NOT NULL DEFAULT 'chat', product_id INTEGER REFERENCES products(id), reference_key TEXT,
  notes TEXT, deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_bev_day ON beverage_entries(day_id);

CREATE TABLE IF NOT EXISTS meal_status (     -- distinguishes skipped meals from unlogged ones
  day_id TEXT NOT NULL, meal_category TEXT NOT NULL,
  status TEXT NOT NULL,   -- skipped | forgot | unknown | ignored | later
  note TEXT, recorded_at TEXT NOT NULL, PRIMARY KEY (day_id, meal_category));

CREATE TABLE IF NOT EXISTS supplement_entries (
  id INTEGER PRIMARY KEY, day_id TEXT NOT NULL, ts_local TEXT NOT NULL, tz TEXT NOT NULL, ts_utc TEXT NOT NULL,
  product_id INTEGER REFERENCES products(id), name TEXT NOT NULL, dose REAL, dose_unit TEXT,
  notes TEXT, deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

-- ------------------------------------------------------------ products / supplements / medication
CREATE TABLE IF NOT EXISTS products (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL,  -- food | beverage | supplement
  brand TEXT, name TEXT NOT NULL, variant TEXT, flavour TEXT,
  serving_size REAL, serving_unit TEXT, kcal REAL, protein_g REAL, carbs_g REAL, fat_g REAL,
  fibre_g REAL, sugar_g REAL, added_sugar_g REAL, sodium_mg REAL, caffeine_mg REAL,
  ingredients TEXT, allergens TEXT, nutrition_json TEXT, price_inr REAL, pack_size TEXT,
  source TEXT NOT NULL DEFAULT 'user', verified INTEGER NOT NULL DEFAULT 0, verified_at TEXT,
  label_photo TEXT, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(brand, name, variant));
CREATE TABLE IF NOT EXISTS supplement_inventory (
  id INTEGER PRIMARY KEY, product_id INTEGER REFERENCES products(id), name TEXT NOT NULL,
  dose REAL, dose_unit TEXT, frequency TEXT, purpose TEXT, started TEXT, stopped TEXT,
  status TEXT NOT NULL DEFAULT 'active', notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS medications (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, dose TEXT, frequency TEXT, reason TEXT,
  started TEXT, stopped TEXT, prescribed INTEGER, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

-- ------------------------------------------------------------ body
CREATE TABLE IF NOT EXISTS weight_entries (
  id INTEGER PRIMARY KEY, day_id TEXT, ts_local TEXT NOT NULL, tz TEXT NOT NULL, ts_utc TEXT NOT NULL,
  weight REAL NOT NULL, unit TEXT NOT NULL, weight_kg REAL NOT NULL,
  context TEXT NOT NULL DEFAULT 'morning',     -- morning | other
  pre_tea_cups REAL, pre_water_ml REAL, pre_food INTEGER, washroom TEXT,  -- yes | no | unknown
  clothing TEXT, source TEXT NOT NULL DEFAULT 'typed', photo_path TEXT, photo_sha256 TEXT UNIQUE,
  notes TEXT, deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS body_measurements (
  id INTEGER PRIMARY KEY, day_id TEXT, ts_local TEXT NOT NULL, tz TEXT NOT NULL, ts_utc TEXT NOT NULL,
  site TEXT NOT NULL, value REAL NOT NULL, unit TEXT NOT NULL, method TEXT, source TEXT DEFAULT 'user',
  notes TEXT, deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS progress_photos (
  id INTEGER PRIMARY KEY, day_id TEXT, ts_local TEXT NOT NULL, view TEXT NOT NULL, file_path TEXT NOT NULL,
  sha256 TEXT UNIQUE NOT NULL, conditions TEXT, notes TEXT, created_at TEXT NOT NULL);

-- ------------------------------------------------------------ training & observations
CREATE TABLE IF NOT EXISTS workout_entries (
  id INTEGER PRIMARY KEY, day_id TEXT NOT NULL, ts_local TEXT, tz TEXT, ts_utc TEXT,
  workout_type TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'completed', -- planned | completed | partial | skipped
  duration_min REAL, rpe REAL, intensity TEXT, location TEXT,
  skip_reason TEXT, skip_judgement TEXT,      -- justified | unknown | avoidable
  whoop_workout_key TEXT, notes TEXT, deleted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exercise_sets (
  id INTEGER PRIMARY KEY, workout_id INTEGER NOT NULL REFERENCES workout_entries(id),
  exercise TEXT NOT NULL, set_no INTEGER, reps REAL, weight_kg REAL, rpe REAL, rest_s REAL,
  duration_s REAL, distance_m REAL, notes TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS observations (
  id INTEGER PRIMARY KEY, day_id TEXT, ts_local TEXT NOT NULL, tz TEXT NOT NULL, ts_utc TEXT NOT NULL,
  category TEXT NOT NULL,  -- energy | mood | soreness | stress | hunger | fatigue | symptom | digestion
                           -- | sleep_quality | bedtime | wake | travel | note
  value_num REAL, value_text TEXT, notes TEXT, source TEXT DEFAULT 'chat',
  deleted INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

-- ------------------------------------------------------------ WHOOP (export data is never discarded)
CREATE TABLE IF NOT EXISTS whoop_imports (
  id INTEGER PRIMARY KEY, file_name TEXT NOT NULL, sha256 TEXT NOT NULL UNIQUE, stored_path TEXT NOT NULL,
  source_archive TEXT, rows INTEGER, inserted INTEGER, revised INTEGER, imported_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS whoop_cycles (
  cycle_start_utc TEXT PRIMARY KEY, cycle_start_local TEXT NOT NULL, cycle_end_local TEXT, tz TEXT NOT NULL,
  day_id TEXT, recovery REAL, rhr REAL, hrv REAL, skin_temp_c REAL, spo2 REAL, strain REAL,
  energy_kcal REAL, max_hr REAL, avg_hr REAL, sleep_onset_local TEXT, wake_onset_local TEXT,
  sleep_perf REAL, resp_rate REAL, asleep_min REAL, inbed_min REAL, light_min REAL, deep_min REAL,
  rem_min REAL, awake_min REAL, need_min REAL, debt_min REAL, efficiency REAL, consistency REAL,
  extra_json TEXT, raw_json TEXT NOT NULL, import_id INTEGER, first_seen TEXT NOT NULL, last_updated TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_cycles_day ON whoop_cycles(day_id);
CREATE TABLE IF NOT EXISTS whoop_sleeps (
  sleep_onset_utc TEXT PRIMARY KEY, cycle_start_utc TEXT, tz TEXT NOT NULL,
  sleep_onset_local TEXT NOT NULL, wake_onset_local TEXT, nap INTEGER NOT NULL DEFAULT 0,
  sleep_perf REAL, resp_rate REAL, asleep_min REAL, inbed_min REAL, light_min REAL, deep_min REAL,
  rem_min REAL, awake_min REAL, need_min REAL, debt_min REAL, efficiency REAL, consistency REAL,
  raw_json TEXT NOT NULL, import_id INTEGER, first_seen TEXT NOT NULL, last_updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS whoop_workouts (
  workout_key TEXT PRIMARY KEY,   -- start_utc|activity
  cycle_start_utc TEXT, tz TEXT NOT NULL, day_id TEXT, start_local TEXT NOT NULL, end_local TEXT,
  duration_min REAL, activity TEXT, strain REAL, energy_kcal REAL, max_hr REAL, avg_hr REAL,
  z1 REAL, z2 REAL, z3 REAL, z4 REAL, z5 REAL, gps INTEGER,
  raw_json TEXT NOT NULL, import_id INTEGER, first_seen TEXT NOT NULL, last_updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS whoop_journal (
  cycle_start_utc TEXT NOT NULL, question TEXT NOT NULL, answered_yes INTEGER, notes TEXT, day_id TEXT,
  raw_json TEXT NOT NULL, import_id INTEGER, first_seen TEXT NOT NULL, last_updated TEXT NOT NULL,
  PRIMARY KEY (cycle_start_utc, question));
CREATE TABLE IF NOT EXISTS whoop_revisions (        -- every change to an existing WHOOP row is kept
  id INTEGER PRIMARY KEY, table_name TEXT NOT NULL, row_key TEXT NOT NULL,
  old_json TEXT NOT NULL, new_json TEXT NOT NULL, import_id INTEGER, revised_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS whoop_screenshots (
  id INTEGER PRIMARY KEY, sha256 TEXT UNIQUE NOT NULL, file_path TEXT NOT NULL, screen_type TEXT,
  shown_date TEXT, day_id TEXT, values_json TEXT, notes TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS whoop_manual (           -- values read from screenshots / app when no export row exists
  day_id TEXT NOT NULL, metric TEXT NOT NULL, value REAL NOT NULL, unit TEXT,
  screenshot_id INTEGER REFERENCES whoop_screenshots(id), notes TEXT, recorded_at TEXT NOT NULL,
  PRIMARY KEY (day_id, metric));

-- ------------------------------------------------------------ outputs, coaching, intelligence
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT NOT NULL,
  version INTEGER NOT NULL DEFAULT 1, file_path TEXT, content_md TEXT NOT NULL, data_json TEXT,
  coach_notes TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_entries (
  day_id TEXT PRIMARY KEY, content_md TEXT NOT NULL, coach_notes TEXT, version INTEGER NOT NULL DEFAULT 1,
  generated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_versions (
  id INTEGER PRIMARY KEY, day_id TEXT NOT NULL, version INTEGER NOT NULL, content_md TEXT NOT NULL,
  coach_notes TEXT, generated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS coaching_recommendations (
  id INTEGER PRIMARY KEY, day_id TEXT, scope TEXT NOT NULL, category TEXT, text TEXT NOT NULL,
  rationale TEXT, status TEXT NOT NULL DEFAULT 'active', outcome TEXT, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS checkins (
  id INTEGER PRIMARY KEY, dedupe_key TEXT UNIQUE NOT NULL, day_id TEXT, rule TEXT NOT NULL,
  priority INTEGER NOT NULL DEFAULT 2, question TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',   -- open | answered | skipped | forgot | unknown | ignored | later
  answer TEXT, times_asked INTEGER NOT NULL DEFAULT 0, last_asked_at TEXT, snooze_until TEXT,
  created_at TEXT NOT NULL, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS insights (
  id INTEGER PRIMARY KEY, insight_key TEXT UNIQUE NOT NULL, domain TEXT NOT NULL, title TEXT NOT NULL,
  observation TEXT NOT NULL, n_total INTEGER, n_a INTEGER, n_b INTEGER, effect REAL, effect_unit TEXT,
  effect_size REAL, p_value REAL, confidence TEXT NOT NULL, alternatives TEXT, experiment TEXT,
  evidence_json TEXT, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, times_confirmed INTEGER DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'active');
CREATE TABLE IF NOT EXISTS insight_history (
  id INTEGER PRIMARY KEY, insight_key TEXT NOT NULL, run_at TEXT NOT NULL, n_total INTEGER,
  effect REAL, p_value REAL, confidence TEXT);
CREATE TABLE IF NOT EXISTS knowledge_base (
  id INTEGER PRIMARY KEY, category TEXT NOT NULL, -- preference | habit | trigger | intervention_worked
                                                  -- | intervention_failed | goal_change | coaching_observation
  statement TEXT NOT NULL, evidence TEXT, confidence TEXT DEFAULT 'medium', status TEXT DEFAULT 'active',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS research_refs (
  id INTEGER PRIMARY KEY, topic TEXT NOT NULL, title TEXT NOT NULL, authors TEXT, year INTEGER,
  publication TEXT, url TEXT, doi TEXT, evidence_type TEXT, summary TEXT, limitations TEXT,
  added_at TEXT NOT NULL, UNIQUE(url));
CREATE TABLE IF NOT EXISTS scheduled_tasks (
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, purpose TEXT, schedule_local TEXT, cron_expression TEXT,
  mechanism TEXT, external_id TEXT, status TEXT NOT NULL DEFAULT 'proposed', -- proposed | active | paused | removed
  verified_at TEXT, notes TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS corrections (
  id INTEGER PRIMARY KEY, table_name TEXT NOT NULL, row_id TEXT NOT NULL, field TEXT NOT NULL,
  old_value TEXT, new_value TEXT, reason TEXT, corrected_at TEXT NOT NULL);
"""

# Tables a user/assistant may correct through the generic `correct` command.
CORRECTABLE = {
    "food_entries", "beverage_entries", "supplement_entries", "weight_entries", "body_measurements",
    "workout_entries", "exercise_sets", "observations", "products", "supplement_inventory", "medications",
    "active_days", "goals", "knowledge_base", "coaching_recommendations",
}


def db_path() -> Path:
    return Path(os.environ.get("HS_DB", DB_DEFAULT))


def connect(path: Path | str | None = None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA journal_mode = WAL")
    con.executescript(SCHEMA)
    cur = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if cur is None:
        con.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
        con.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('created_at',?)", (utcnow_str(),))
        con.commit()
    return con


def insert(con, table: str, row: dict) -> int:
    row = {k: v for k, v in row.items() if v is not None}
    now = utcnow_str()
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    if "created_at" in cols:
        row.setdefault("created_at", now)
    if "updated_at" in cols:
        row.setdefault("updated_at", now)
    for stamp_col in ("added_at", "recorded_at"):
        if stamp_col in cols:
            row.setdefault(stamp_col, now)
    unknown = set(row) - cols
    if unknown:
        raise ValueError(f"Unknown column(s) for {table}: {sorted(unknown)}")
    keys = list(row)
    cur = con.execute(f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                      [row[k] for k in keys])
    return cur.lastrowid


def pk_col(con, table) -> str:
    for r in con.execute(f"PRAGMA table_info({table})"):
        if r[5] == 1:
            return r[1]
    return "rowid"


def correct(con, table: str, row_id, changes: dict, reason: str | None = None) -> list[tuple]:
    """Update fields on a row, recording old/new values in `corrections`."""
    if table not in CORRECTABLE:
        raise ValueError(f"{table} is not correctable via this command")
    pk = pk_col(con, table)
    old = con.execute(f"SELECT * FROM {table} WHERE {pk}=?", (row_id,)).fetchone()
    if old is None:
        raise ValueError(f"No row {row_id} in {table}")
    cols = set(old.keys())
    applied = []
    now = utcnow_str()
    for field, new in changes.items():
        if field not in cols or field in (pk, "created_at"):
            raise ValueError(f"Cannot correct field {field!r} on {table}")
        if str(old[field]) == str(new):
            continue
        con.execute(f"UPDATE {table} SET {field}=? WHERE {pk}=?", (new, row_id))
        con.execute("INSERT INTO corrections(table_name,row_id,field,old_value,new_value,reason,corrected_at)"
                    " VALUES (?,?,?,?,?,?,?)", (table, str(row_id), field, None if old[field] is None else str(old[field]),
                                                None if new is None else str(new), reason, now))
        applied.append((field, old[field], new))
    if applied and "updated_at" in cols:
        con.execute(f"UPDATE {table} SET updated_at=? WHERE {pk}=?", (now, row_id))
    return applied


def mark_stale(con, day_id: str | None):
    """A closed day's report/journal must be regenerated after a late edit."""
    if day_id:
        con.execute("UPDATE active_days SET report_stale=1, updated_at=? WHERE day_id=? AND status='closed'",
                    (utcnow_str(), day_id))


def backup(con, keep: int = 30) -> Path:
    dest_dir = DATA_DIR / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"health-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}.db"
    bk = sqlite3.connect(dest)
    con.backup(bk)
    bk.close()
    olds = sorted(dest_dir.glob("health-*.db"))
    for p in olds[:-keep]:
        p.unlink()
    return dest


def export_csv(con, out_dir: Path | None = None) -> Path:
    import csv
    out_dir = out_dir or (DATA_DIR / "exports")
    out_dir.mkdir(parents=True, exist_ok=True)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for t in tables:
        rows = con.execute(f"SELECT * FROM {t}").fetchall()
        cols = [d[1] for d in con.execute(f"PRAGMA table_info({t})")]
        with open(out_dir / f"{t}.csv", "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for r in rows:
                w.writerow(list(r))
    return out_dir


def get_profile(con) -> dict:
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM profile")}


def set_profile(con, key, value, unit=None, category=None, source="user", confidence="confirmed",
                notes=None, reason=None):
    old = con.execute("SELECT value FROM profile WHERE key=?", (key,)).fetchone()
    now = utcnow_str()
    con.execute("INSERT INTO profile(key,value,unit,category,source,confidence,notes,updated_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, unit=COALESCE(excluded.unit, unit), "
                "category=COALESCE(excluded.category, category), source=excluded.source, "
                "confidence=excluded.confidence, notes=COALESCE(excluded.notes, notes), updated_at=excluded.updated_at",
                (key, str(value), unit, category, source, confidence, notes, now))
    if old is None or old["value"] != str(value):
        con.execute("INSERT INTO profile_history(key,old_value,new_value,reason,changed_at) VALUES (?,?,?,?,?)",
                    (key, None if old is None else old["value"], str(value), reason, now))


def get_targets(con, on_day: str | None = None) -> dict:
    """Latest target per metric effective on/before `on_day` (default: latest)."""
    q = "SELECT metric, value, unit, rationale, effective_from FROM targets"
    args = ()
    if on_day:
        q += " WHERE effective_from <= ?"
        args = (on_day,)
    q += " ORDER BY effective_from, id"
    out = {}
    for r in con.execute(q, args):
        out[r["metric"]] = {"value": r["value"], "unit": r["unit"], "rationale": r["rationale"],
                            "effective_from": r["effective_from"]}
    return out


def user_tz(con) -> str:
    r = con.execute("SELECT value FROM profile WHERE key='timezone'").fetchone()
    from .util import DEFAULT_TZ
    return r["value"] if r else DEFAULT_TZ


def copy_into(src: Path, dest_dir: Path, name: str | None = None) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / (name or src.name)
    if not dest.exists():
        shutil.copy2(src, dest)
    return dest


__all__ = ["connect", "insert", "correct", "mark_stale", "backup", "export_csv", "get_profile", "set_profile",
           "get_targets", "user_tz", "jdump", "copy_into", "db_path"]
