"""Repeatable, duplicate-safe import of a WHOOP data export (zip or folder of CSVs).

* Original files are copied byte-for-byte into data/raw_whoop/<stamp>_<sha8>/ and never modified.
* Each CSV is fingerprinted (sha256); re-importing the same file is a no-op.
* Rows are keyed by UTC start time. If a later export changes a row (e.g. an
  in-progress cycle that has since completed), the previous version is kept in
  `whoop_revisions` before the row is updated.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import json
import zipfile
from pathlib import Path

from .db import insert
from .util import DATA_DIR, normalize_offset, parse_local, fmt_utc, num, utcnow_str, jdump, sha256_file

CYCLE_COLS = {
    "Recovery score %": "recovery", "Resting heart rate (bpm)": "rhr", "Heart rate variability (ms)": "hrv",
    "Skin temp (celsius)": "skin_temp_c", "Blood oxygen %": "spo2", "Day Strain": "strain",
    "Energy burned (cal)": "energy_kcal", "Max HR (bpm)": "max_hr", "Average HR (bpm)": "avg_hr",
}
SLEEP_COLS = {
    "Sleep performance %": "sleep_perf", "Respiratory rate (rpm)": "resp_rate", "Asleep duration (min)": "asleep_min",
    "In bed duration (min)": "inbed_min", "Light sleep duration (min)": "light_min",
    "Deep (SWS) duration (min)": "deep_min", "REM duration (min)": "rem_min", "Awake duration (min)": "awake_min",
    "Sleep need (min)": "need_min", "Sleep debt (min)": "debt_min", "Sleep efficiency %": "efficiency",
    "Sleep consistency %": "consistency",
}
WORKOUT_COLS = {
    "Duration (min)": "duration_min", "Activity Strain": "strain", "Energy burned (cal)": "energy_kcal",
    "Max HR (bpm)": "max_hr", "Average HR (bpm)": "avg_hr", "HR Zone 1 %": "z1", "HR Zone 2 %": "z2",
    "HR Zone 3 %": "z3", "HR Zone 4 %": "z4", "HR Zone 5 %": "z5",
}
KNOWN_FILES = {"physiological_cycles.csv", "sleeps.csv", "workouts.csv", "journal_entries.csv"}


def _utc(local: str, tz: str) -> str:
    return fmt_utc(parse_local(local, tz))


def _day_from(wake_local: str | None, start_local: str) -> str:
    return (wake_local or start_local)[:10]


def _read_sources(path: Path):
    """Yield (file_name, bytes) for every CSV in a zip or directory."""
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                name = Path(info.filename).name  # never trust archive paths
                if info.is_dir() or not name.lower().endswith(".csv"):
                    continue
                if info.file_size > 200 * 1024 * 1024:
                    raise ValueError(f"{name} is unexpectedly large; refusing")
                yield name, z.read(info)
    elif path.is_dir():
        for p in sorted(path.glob("*.csv")):
            yield p.name, p.read_bytes()
    elif path.suffix.lower() == ".csv":
        yield path.name, path.read_bytes()
    else:
        raise ValueError(f"{path} is not a WHOOP zip, folder or CSV")


def _upsert(con, table, key_col, key, row, import_id, stats):
    now = utcnow_str()
    old = con.execute(f"SELECT * FROM {table} WHERE {key_col}=?", (key,)).fetchone()
    if old is None:
        insert(con, table, {**row, key_col: key, "import_id": import_id, "first_seen": now, "last_updated": now})
        stats["inserted"] += 1
        return
    compare = {k: v for k, v in row.items()}
    oldd = {k: old[k] for k in compare}
    if all(_same(oldd[k], compare[k]) for k in compare):
        stats["unchanged"] += 1
        return
    con.execute("INSERT INTO whoop_revisions(table_name,row_key,old_json,new_json,import_id,revised_at) "
                "VALUES (?,?,?,?,?,?)", (table, key, jdump(dict(old)), jdump(row), import_id, now))
    sets = ", ".join(f"{k}=?" for k in compare)
    con.execute(f"UPDATE {table} SET {sets}, import_id=?, last_updated=? WHERE {key_col}=?",
                [*compare.values(), import_id, now, key])
    stats["revised"] += 1


def _same(a, b):
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) < 1e-9
    except (TypeError, ValueError):
        return str(a) == str(b)


def _cycles(con, rows, import_id, stats):
    for r in rows:
        tz = normalize_offset(r.get("Cycle timezone"))
        start = r["Cycle start time"].strip()
        sleep_on = (r.get("Sleep onset") or "").strip() or None
        wake_on = (r.get("Wake onset") or "").strip() or None
        row = {"cycle_start_local": start, "cycle_end_local": (r.get("Cycle end time") or "").strip() or None,
               "tz": tz, "day_id": _day_from(wake_on, start), "sleep_onset_local": sleep_on,
               "wake_onset_local": wake_on}
        for src, dst in {**CYCLE_COLS, **SLEEP_COLS}.items():
            row[dst] = num(r.get(src))
        known = {"Cycle start time", "Cycle end time", "Cycle timezone", "Sleep onset", "Wake onset",
                 *CYCLE_COLS, *SLEEP_COLS}
        extra = {k: v for k, v in r.items() if k not in known and v not in (None, "")}
        row["extra_json"] = jdump(extra) if extra else None
        row["raw_json"] = jdump(r)
        _upsert(con, "whoop_cycles", "cycle_start_utc", _utc(start, tz), row, import_id, stats)


def _sleeps(con, rows, import_id, stats):
    for r in rows:
        tz = normalize_offset(r.get("Cycle timezone"))
        onset = (r.get("Sleep onset") or "").strip()
        if not onset:
            continue
        row = {"cycle_start_utc": _utc(r["Cycle start time"], tz), "tz": tz, "sleep_onset_local": onset,
               "wake_onset_local": (r.get("Wake onset") or "").strip() or None,
               "nap": 1 if str(r.get("Nap", "")).strip().lower() == "true" else 0}
        for src, dst in SLEEP_COLS.items():
            row[dst] = num(r.get(src))
        row["raw_json"] = jdump(r)
        _upsert(con, "whoop_sleeps", "sleep_onset_utc", _utc(onset, tz), row, import_id, stats)


def _workouts(con, rows, import_id, stats):
    for r in rows:
        tz = normalize_offset(r.get("Cycle timezone"))
        start = r["Workout start time"].strip()
        cyc_utc = _utc(r["Cycle start time"], tz)
        cyc = con.execute("SELECT day_id FROM whoop_cycles WHERE cycle_start_utc=?", (cyc_utc,)).fetchone()
        row = {"cycle_start_utc": cyc_utc, "tz": tz, "start_local": start,
               "end_local": (r.get("Workout end time") or "").strip() or None,
               "activity": (r.get("Activity name") or "").strip() or None,
               "day_id": cyc["day_id"] if cyc else start[:10],
               "gps": 1 if str(r.get("GPS enabled", "")).strip().lower() == "true" else 0}
        for src, dst in WORKOUT_COLS.items():
            row[dst] = num(r.get(src))
        row["raw_json"] = jdump(r)
        _upsert(con, "whoop_workouts", "workout_key", f"{_utc(start, tz)}|{row['activity']}", row, import_id, stats)


def _journal(con, rows, import_id, stats):
    now = utcnow_str()
    for r in rows:
        tz = normalize_offset(r.get("Cycle timezone"))
        cyc_utc = _utc(r["Cycle start time"], tz)
        q = (r.get("Question text") or "").strip()
        ans = str(r.get("Answered yes", "")).strip().lower()
        yes = 1 if ans == "true" else 0 if ans == "false" else None
        cyc = con.execute("SELECT day_id FROM whoop_cycles WHERE cycle_start_utc=?", (cyc_utc,)).fetchone()
        new = {"answered_yes": yes, "notes": (r.get("Notes") or "").strip() or None,
               "day_id": cyc["day_id"] if cyc else r["Cycle start time"][:10], "raw_json": jdump(r)}
        old = con.execute("SELECT * FROM whoop_journal WHERE cycle_start_utc=? AND question=?", (cyc_utc, q)).fetchone()
        if old is None:
            con.execute("INSERT INTO whoop_journal(cycle_start_utc,question,answered_yes,notes,day_id,raw_json,import_id,"
                        "first_seen,last_updated) VALUES (?,?,?,?,?,?,?,?,?)",
                        (cyc_utc, q, new["answered_yes"], new["notes"], new["day_id"], new["raw_json"], import_id, now, now))
            stats["inserted"] += 1
        elif all(_same(old[k], new[k]) for k in ("answered_yes", "notes")):
            stats["unchanged"] += 1
        else:
            con.execute("INSERT INTO whoop_revisions(table_name,row_key,old_json,new_json,import_id,revised_at) "
                        "VALUES ('whoop_journal',?,?,?,?,?)", (f"{cyc_utc}|{q}", jdump(dict(old)), jdump(new), import_id, now))
            con.execute("UPDATE whoop_journal SET answered_yes=?, notes=?, day_id=?, raw_json=?, import_id=?, last_updated=? "
                        "WHERE cycle_start_utc=? AND question=?",
                        (new["answered_yes"], new["notes"], new["day_id"], new["raw_json"], import_id, now, cyc_utc, q))
            stats["revised"] += 1


HANDLERS = {"physiological_cycles.csv": _cycles, "sleeps.csv": _sleeps, "workouts.csv": _workouts,
            "journal_entries.csv": _journal}
ORDER = ["physiological_cycles.csv", "sleeps.csv", "workouts.csv", "journal_entries.csv"]


def import_export(con, path: str | Path, raw_root: Path | None = None) -> dict:
    path = Path(path)
    raw_root = raw_root or (DATA_DIR / "raw_whoop")
    archive_sha = sha256_file(path) if path.is_file() else None
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    dest = raw_root / f"{stamp}_{(archive_sha or 'dir')[:8]}"
    files = dict(_read_sources(path))
    summary = {"source": str(path), "files": {}, "unknown_files": sorted(set(files) - KNOWN_FILES)}
    # preserve the original archive itself
    if path.is_file():
        existing = list(raw_root.glob(f"*_{archive_sha[:8]}/{path.name}")) if raw_root.exists() else []
        if not existing:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / path.name).write_bytes(path.read_bytes())
    for name in ORDER + summary["unknown_files"]:
        if name not in files:
            continue
        data = files[name]
        import hashlib
        sha = hashlib.sha256(data).hexdigest()
        prev = con.execute("SELECT id, stored_path FROM whoop_imports WHERE sha256=?", (sha,)).fetchone()
        stats = {"inserted": 0, "revised": 0, "unchanged": 0}
        if prev:
            summary["files"][name] = {"status": "already imported (identical file)", **stats}
            continue
        dest.mkdir(parents=True, exist_ok=True)
        stored = dest / name
        if not stored.exists():
            stored.write_bytes(data)
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        cur = con.execute("INSERT INTO whoop_imports(file_name,sha256,stored_path,source_archive,rows,imported_at) "
                          "VALUES (?,?,?,?,?,?)", (name, sha, str(stored), path.name, len(rows), utcnow_str()))
        import_id = cur.lastrowid
        handler = HANDLERS.get(name)
        if handler:
            handler(con, rows, import_id, stats)
            status = "imported"
        else:
            status = "stored only (unrecognised file; preserved for future parsers)"
        con.execute("UPDATE whoop_imports SET inserted=?, revised=? WHERE id=?",
                    (stats["inserted"], stats["revised"], import_id))
        summary["files"][name] = {"status": status, "rows": len(rows), **stats}
    con.commit()
    summary["raw_copy"] = str(dest) if dest.exists() else "(already preserved earlier)"
    return summary


# ---------------------------------------------------------------- read helpers used everywhere
def day_cycle(con, day_id: str):
    """Main WHOOP cycle for an active day (longest sleep if several share a wake date)."""
    return con.execute("SELECT * FROM whoop_cycles WHERE day_id=? ORDER BY COALESCE(asleep_min,0) DESC LIMIT 1",
                       (day_id,)).fetchone()


def day_metrics(con, day_id: str) -> dict:
    """Export values with screenshot/manual values filling gaps. Each value tagged with its source."""
    c = day_cycle(con, day_id)
    out = {}
    if c:
        for k in ("recovery", "rhr", "hrv", "skin_temp_c", "spo2", "strain", "energy_kcal", "sleep_perf", "resp_rate",
                  "asleep_min", "inbed_min", "light_min", "deep_min", "rem_min", "awake_min", "need_min", "debt_min",
                  "efficiency", "consistency", "max_hr", "avg_hr"):
            if c[k] is not None:
                out[k] = {"value": c[k], "source": "whoop_export"}
        for k in ("sleep_onset_local", "wake_onset_local", "cycle_start_local", "cycle_end_local", "tz"):
            if c[k] is not None:
                out[k] = {"value": c[k], "source": "whoop_export"}
    for r in con.execute("SELECT metric, value FROM whoop_manual WHERE day_id=?", (day_id,)):
        out.setdefault(r["metric"], {"value": r["value"], "source": "whoop_screenshot"})
    return out


def baseline(con, metric: str, before_day: str, days: int = 30):
    """Personal baseline from the `days` calendar days before `before_day` (export data)."""
    start = (dt.date.fromisoformat(before_day) - dt.timedelta(days=days)).isoformat()
    vals = [r[0] for r in con.execute(
        f"SELECT {metric} FROM whoop_cycles WHERE day_id>=? AND day_id<? AND {metric} IS NOT NULL", (start, before_day))]
    if len(vals) < 5:
        return None
    vals.sort()
    from .util import median, mean, pct
    return {"n": len(vals), "median": median(vals), "mean": mean(vals), "p25": pct(vals, .25), "p75": pct(vals, .75)}
