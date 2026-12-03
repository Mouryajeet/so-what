"""Logging: food, beverages, water, supplements, weight, measurements, workouts, observations, products."""
from __future__ import annotations

import csv
import datetime as dt
from pathlib import Path

from .db import insert, user_tz, mark_stale
from .days import resolve_day, get_day
from .util import HEALTH_ROOT, DATA_DIR, parse_when, stamp, sha256_file, utcnow_str, jdump

MEAL_CATEGORIES = ["breakfast", "morning_snack", "lunch", "afternoon_snack", "evening_snack", "dinner",
                   "late_night", "dessert", "unplanned_snack", "pre_workout", "post_workout", "other"]
BEV_CATEGORIES = ["water", "soft_drink", "diet_soft_drink", "juice_packaged", "juice_fresh", "energy_drink", "coffee",
                  "tea", "milk", "buttermilk", "electrolyte", "protein_shake", "alcohol", "other"]
SUGARY = {"soft_drink", "energy_drink", "juice_packaged"}
NUTRIENTS = ["kcal", "kcal_low", "kcal_high", "protein_g", "carbs_g", "fat_g", "fibre_g", "sugar_g", "sodium_mg"]


def _ref(file):
    with open(HEALTH_ROOT / "reference" / file, encoding="utf-8") as f:
        return {r["key"]: r for r in csv.DictReader(f)}


def food_ref():
    return _ref("foods.csv")


def bev_ref():
    return _ref("beverages.csv")


def _f(v):
    try:
        return None if v in (None, "") else float(v)
    except ValueError:
        return None


def _when(con, data):
    tz = data.get("tz") or user_tz(con)
    return parse_when(data.get("time"), tz)


def _dup_check(con, table, name_col, name, ts_utc, day_id, window_min=3):
    lo = (dt.datetime.strptime(ts_utc, "%Y-%m-%dT%H:%M:%SZ") - dt.timedelta(minutes=window_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hi = (dt.datetime.strptime(ts_utc, "%Y-%m-%dT%H:%M:%SZ") + dt.timedelta(minutes=window_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return con.execute(f"SELECT id FROM {table} WHERE deleted=0 AND day_id=? AND lower({name_col})=lower(?) "
                       f"AND ts_utc BETWEEN ? AND ?", (day_id, name, lo, hi)).fetchone()


class Duplicate(Exception):
    pass


def log_food(con, data: dict, allow_duplicate=False, force=False) -> dict:
    """data keys: name, time, meal, qty, portion, prep, ingredients, ref, kcal/kcal_low/kcal_high, protein_g, ...,
    confidence, verification, product_id, notes, day, tags."""
    when = _when(con, data)
    day_id, notices = resolve_day(con, when, data.get("day"), force)
    meal = (data.get("meal") or "other").lower().replace(" ", "_").replace("-", "_")
    if meal not in MEAL_CATEGORIES:
        raise ValueError(f"meal must be one of {MEAL_CATEGORIES}")
    row = {"day_id": day_id, **stamp(when), "meal_category": meal, "food_name": data["name"],
           "description": data.get("description"), "portion": data.get("portion"), "quantity": _f(data.get("qty")),
           "unit": data.get("unit"), "prep_method": data.get("prep"), "ingredients": data.get("ingredients"),
           "tags": data.get("tags"), "confidence": data.get("confidence", "medium"),
           "verification": data.get("verification", "estimated"), "source": data.get("source", "chat"),
           "product_id": data.get("product_id"), "notes": data.get("notes"),
           "ts_confidence": data.get("ts_confidence", "reported")}
    if data.get("ref"):
        ref = food_ref().get(data["ref"])
        if not ref:
            raise ValueError(f"Unknown reference food {data['ref']!r}")
        q = _f(data.get("qty")) or 1.0
        for k in NUTRIENTS:
            row[k] = _f(ref.get(k)) * q if _f(ref.get(k)) is not None else None
        row["reference_key"] = data["ref"]
        row["portion"] = row["portion"] or f"{q:g} × {ref['portion']}"
        row["tags"] = row["tags"] or ref.get("tags") or None
        if "confidence" not in data:
            row["confidence"] = ref["confidence"]
        if "verification" not in data:
            row["verification"] = "reference"
    if data.get("product_id"):
        p = con.execute("SELECT * FROM products WHERE id=?", (data["product_id"],)).fetchone()
        if p is None:
            raise ValueError("Unknown product_id")
        servings = _f(data.get("servings")) or 1.0
        for k in ("kcal", "protein_g", "carbs_g", "fat_g", "fibre_g", "sugar_g", "sodium_mg"):
            if p[k] is not None:
                row[k] = p[k] * servings
        if p["verified"]:
            row["verification"] = "label_verified"
            row["confidence"] = data.get("confidence", "high")
    for k in NUTRIENTS:  # explicit values override reference/product values
        if data.get(k) is not None:
            row[k] = _f(data[k])
    if data.get("micronutrients"):
        row["micronutrients_json"] = jdump(data["micronutrients"])
    if row.get("kcal") is not None:
        row.setdefault("kcal_low", None)
        if row.get("kcal_low") is None:
            spread = {"high": .1, "medium": .2, "low": .3}.get(row["confidence"], .2)
            row["kcal_low"], row["kcal_high"] = round(row["kcal"] * (1 - spread)), round(row["kcal"] * (1 + spread))
    if not allow_duplicate and _dup_check(con, "food_entries", "food_name", row["food_name"], row["ts_utc"], day_id):
        raise Duplicate(f"'{row['food_name']}' is already logged within 3 minutes of {row['ts_local']} on {day_id}. "
                        "Use --allow-duplicate if this really is a second serving.")
    fid = insert(con, "food_entries", row)
    con.commit()
    return {"id": fid, "day_id": day_id, "notices": notices, "row": row}


def log_beverage(con, data: dict, allow_duplicate=False, force=False) -> dict:
    """data keys: name, category, volume_ml, time, brand, product_name, flavour, ref, kcal, sugar_g, caffeine_mg, ..."""
    when = _when(con, data)
    day_id, notices = resolve_day(con, when, data.get("day"), force)
    row = {"day_id": day_id, **stamp(when), "name": data.get("name"), "category": data.get("category"),
           "brand": data.get("brand"), "product_name": data.get("product_name"), "flavour": data.get("flavour"),
           "volume_ml": _f(data.get("volume_ml")), "confidence": data.get("confidence", "medium"),
           "verification": data.get("verification", "estimated"), "source": data.get("source", "chat"),
           "product_id": data.get("product_id"), "notes": data.get("notes"),
           "ts_confidence": data.get("ts_confidence", "reported")}
    keys = ("kcal", "sugar_g", "caffeine_mg", "sodium_mg", "protein_g", "carbs_g", "fat_g", "fibre_g", "alcohol_g")
    if data.get("ref"):
        ref = bev_ref().get(data["ref"])
        if not ref:
            raise ValueError(f"Unknown reference beverage {data['ref']!r}")
        vol = row["volume_ml"] or _f(ref["serving_ml"])
        row["volume_ml"] = vol
        factor = vol / _f(ref["serving_ml"])
        for k in keys:
            if _f(ref.get(k)) is not None:
                row[k] = round(_f(ref[k]) * factor, 1)
        row["name"] = row["name"] or ref["name"]
        row["category"] = row["category"] or ref["category"]
        row["reference_key"] = data["ref"]
        if "confidence" not in data:
            row["confidence"] = ref["confidence"]
        if "verification" not in data:
            row["verification"] = "reference"
    if data.get("product_id"):
        p = con.execute("SELECT * FROM products WHERE id=?", (data["product_id"],)).fetchone()
        if p is None:
            raise ValueError("Unknown product_id")
        if p["serving_size"] and p["serving_unit"] in ("ml", "mL") and row["volume_ml"]:
            factor = row["volume_ml"] / p["serving_size"]
        else:
            factor = _f(data.get("servings")) or 1.0
            if p["serving_unit"] in ("ml", "mL") and not row["volume_ml"]:
                row["volume_ml"] = p["serving_size"] * factor
        for k in ("kcal", "sugar_g", "caffeine_mg", "sodium_mg", "protein_g", "carbs_g", "fat_g", "fibre_g"):
            if p[k] is not None:
                row[k] = round(p[k] * factor, 1)
        row["brand"] = row["brand"] or p["brand"]
        row["product_name"] = row["product_name"] or p["name"]
        row["name"] = row["name"] or " ".join(x for x in (p["brand"], p["name"], p["variant"]) if x)
        if p["verified"]:
            row["verification"] = "label_verified"
            row["confidence"] = data.get("confidence", "high")
    for k in keys:
        if data.get(k) is not None:
            row[k] = _f(data[k])
    if row["category"] == "water":
        row["name"] = row["name"] or "Water"
        for k in ("kcal", "sugar_g", "caffeine_mg"):
            row.setdefault(k, 0)
            if row[k] is None:
                row[k] = 0
        row["confidence"] = data.get("confidence", "high")
    if row["category"] not in BEV_CATEGORIES:
        raise ValueError(f"category must be one of {BEV_CATEGORIES}")
    if not row["name"]:
        raise ValueError("beverage needs a name")
    if not allow_duplicate and row["category"] != "water" and _dup_check(
            con, "beverage_entries", "name", row["name"], row["ts_utc"], day_id):
        raise Duplicate(f"'{row['name']}' already logged within 3 minutes of {row['ts_local']}. Use --allow-duplicate.")
    if not allow_duplicate and row["category"] == "water":
        same = con.execute("SELECT id FROM beverage_entries WHERE deleted=0 AND category='water' AND ts_utc=? AND "
                           "volume_ml=?", (row["ts_utc"], row["volume_ml"])).fetchone()
        if same:
            raise Duplicate("Identical water entry (same time and volume) already exists. Use --allow-duplicate.")
    bid = insert(con, "beverage_entries", row)
    con.commit()
    return {"id": bid, "day_id": day_id, "notices": notices, "row": row}


def log_supplement(con, data, force=False):
    when = _when(con, data)
    day_id, notices = resolve_day(con, when, data.get("day"), force)
    sid = insert(con, "supplement_entries", {"day_id": day_id, **stamp(when), "name": data["name"],
                                             "product_id": data.get("product_id"), "dose": _f(data.get("dose")),
                                             "dose_unit": data.get("unit"), "notes": data.get("notes")})
    con.commit()
    return {"id": sid, "day_id": day_id, "notices": notices}


def log_weight(con, data, force=False):
    """data: weight, unit (kg|lb), time, context, pre_tea_cups, pre_water_ml, pre_food, washroom, photo, notes."""
    when = _when(con, data)
    try:
        day_id, notices = resolve_day(con, when, data.get("day"), force)
    except Exception:
        if data.get("allow_no_day"):
            day_id, notices = None, ["No active day for this time; stored without a day."]
        else:
            raise
    w = float(data["weight"])
    unit = (data.get("unit") or "kg").lower()
    kg = w if unit == "kg" else w * 0.45359237 if unit in ("lb", "lbs") else None
    if kg is None:
        raise ValueError("unit must be kg or lb")
    if not 25 <= kg <= 350:
        raise ValueError(f"{w} {unit} looks implausible; please re-check the reading")
    row = {"day_id": day_id, **stamp(when), "weight": w, "unit": unit, "weight_kg": round(kg, 2),
           "context": data.get("context", "morning"), "pre_tea_cups": _f(data.get("pre_tea_cups")),
           "pre_water_ml": _f(data.get("pre_water_ml")), "pre_food": data.get("pre_food"),
           "washroom": data.get("washroom", "unknown"), "clothing": data.get("clothing"),
           "source": "photo" if data.get("photo") else "typed", "notes": data.get("notes")}
    if data.get("photo"):
        src = Path(data["photo"])
        sha = sha256_file(src)
        dup = con.execute("SELECT id, ts_local, weight, unit FROM weight_entries WHERE photo_sha256=?", (sha,)).fetchone()
        if dup:
            raise Duplicate(f"This scale photo was already logged (entry {dup['id']}: {dup['weight']} {dup['unit']} "
                            f"at {dup['ts_local']}).")
        dest = DATA_DIR / "photos" / "scale" / f"{row['ts_local'][:10]}_{sha[:10]}{src.suffix.lower()}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(src.read_bytes())
        row["photo_path"], row["photo_sha256"] = str(dest), sha
    same = con.execute("SELECT id FROM weight_entries WHERE deleted=0 AND ts_utc=? AND weight_kg=?",
                       (row["ts_utc"], row["weight_kg"])).fetchone()
    if same:
        raise Duplicate(f"Identical weight entry already exists (id {same['id']}).")
    wid = insert(con, "weight_entries", row)
    con.commit()
    return {"id": wid, "day_id": day_id, "notices": notices, "row": row}


def log_measurement(con, data, force=False):
    when = _when(con, data)
    try:
        day_id, notices = resolve_day(con, when, data.get("day"), force)
    except Exception:
        day_id, notices = None, []
    mid = insert(con, "body_measurements", {"day_id": day_id, **stamp(when), "site": data["site"],
                                            "value": float(data["value"]), "unit": data.get("unit", "cm"),
                                            "method": data.get("method"), "notes": data.get("notes")})
    con.commit()
    return {"id": mid, "day_id": day_id, "notices": notices}


def log_progress_photo(con, data):
    src = Path(data["photo"])
    sha = sha256_file(src)
    if con.execute("SELECT 1 FROM progress_photos WHERE sha256=?", (sha,)).fetchone():
        raise Duplicate("This progress photo is already stored.")
    when = _when(con, data)
    dest = DATA_DIR / "photos" / "progress" / f"{stamp(when)['ts_local'][:10]}_{data.get('view','front')}_{sha[:8]}{src.suffix.lower()}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(src.read_bytes())
    pid = insert(con, "progress_photos", {"day_id": data.get("day"), "ts_local": stamp(when)["ts_local"],
                                          "view": data.get("view", "front"), "file_path": str(dest), "sha256": sha,
                                          "conditions": data.get("conditions"), "notes": data.get("notes")})
    con.commit()
    return {"id": pid, "path": str(dest)}


def log_workout(con, data, force=False):
    """data: type, status (planned|completed|partial|skipped), time, duration_min, rpe, intensity, location,
    skip_reason, skip_judgement, notes, sets: [{exercise, set_no, reps, weight_kg, rpe, rest_s}]."""
    when = _when(con, data)
    day_id, notices = resolve_day(con, when, data.get("day"), force)
    status = data.get("status", "completed")
    if status not in ("planned", "completed", "partial", "skipped"):
        raise ValueError("status must be planned|completed|partial|skipped")
    s = stamp(when)
    existing = None
    if data.get("id"):
        existing = data["id"]
    elif status in ("completed", "partial", "skipped"):
        planned = con.execute("SELECT id FROM workout_entries WHERE day_id=? AND status='planned' AND deleted=0 "
                              "AND lower(workout_type)=lower(?) ORDER BY id LIMIT 1", (day_id, data["type"])).fetchone()
        existing = planned["id"] if planned else None
    fields = {"workout_type": data["type"], "status": status, "duration_min": _f(data.get("duration_min")),
              "rpe": _f(data.get("rpe")), "intensity": data.get("intensity"), "location": data.get("location"),
              "skip_reason": data.get("skip_reason"), "skip_judgement": data.get("skip_judgement"),
              "notes": data.get("notes"), **s}
    if existing:
        from .db import correct
        correct(con, "workout_entries", existing, {k: v for k, v in fields.items() if v is not None},
                reason=f"workout status update -> {status}")
        wid = existing
    else:
        wid = insert(con, "workout_entries", {"day_id": day_id, **fields})
    for i, st in enumerate(data.get("sets") or [], 1):
        insert(con, "exercise_sets", {"workout_id": wid, "exercise": st["exercise"], "set_no": st.get("set_no", i),
                                      "reps": _f(st.get("reps")), "weight_kg": _f(st.get("weight_kg")),
                                      "rpe": _f(st.get("rpe")), "rest_s": _f(st.get("rest_s")),
                                      "duration_s": _f(st.get("duration_s")), "distance_m": _f(st.get("distance_m")),
                                      "notes": st.get("notes")})
    mark_stale(con, day_id)
    con.commit()
    return {"id": wid, "day_id": day_id, "notices": notices, "updated_planned": bool(existing)}


def log_observation(con, data, force=False):
    when = _when(con, data)
    day_id, notices = resolve_day(con, when, data.get("day"), force)
    oid = insert(con, "observations", {"day_id": day_id, **stamp(when), "category": data.get("category", "note"),
                                       "value_num": _f(data.get("value")), "value_text": data.get("text"),
                                       "notes": data.get("notes")})
    con.commit()
    return {"id": oid, "day_id": day_id, "notices": notices}


def set_meal_status(con, day_id, meal, status, note=None):
    if status not in ("skipped", "forgot", "unknown", "ignored", "later"):
        raise ValueError("status must be skipped|forgot|unknown|ignored|later")
    if get_day(con, day_id) is None:
        raise ValueError(f"No day {day_id}")
    con.execute("INSERT INTO meal_status(day_id,meal_category,status,note,recorded_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(day_id,meal_category) DO UPDATE SET status=excluded.status, note=excluded.note, "
                "recorded_at=excluded.recorded_at", (day_id, meal, status, note, utcnow_str()))
    con.commit()


def upsert_product(con, data):
    keys = ["kind", "brand", "name", "variant", "flavour", "serving_size", "serving_unit", "kcal", "protein_g",
            "carbs_g", "fat_g", "fibre_g", "sugar_g", "added_sugar_g", "sodium_mg", "caffeine_mg", "ingredients",
            "allergens", "price_inr", "pack_size", "source", "verified", "label_photo", "notes"]
    row = {k: data.get(k) for k in keys if data.get(k) is not None}
    if data.get("nutrition"):
        row["nutrition_json"] = jdump(data["nutrition"])
    if row.get("verified"):
        row["verified"] = 1
        row["verified_at"] = utcnow_str()
    ex = con.execute("SELECT id FROM products WHERE brand IS ? AND name=? AND variant IS ?",
                     (row.get("brand"), row["name"], row.get("variant"))).fetchone()
    if ex:
        from .db import correct
        correct(con, "products", ex["id"], {k: v for k, v in row.items() if k not in ("kind",)},
                reason=data.get("reason", "product information update"))
        pid = ex["id"]
    else:
        pid = insert(con, "products", row)
    con.commit()
    return pid


def soft_delete(con, table, row_id, reason):
    from .db import correct
    r = con.execute(f"SELECT day_id FROM {table} WHERE id=?", (row_id,)).fetchone()
    correct(con, table, row_id, {"deleted": 1}, reason=reason or "deleted")
    if r:
        mark_stale(con, r["day_id"])
    con.commit()


def day_totals(con, day_id) -> dict:
    """Running totals for an active day (food + beverages). Water kept separate."""
    f = con.execute("SELECT COUNT(*) n, SUM(kcal) kcal, SUM(kcal_low) lo, SUM(kcal_high) hi, SUM(protein_g) p, "
                    "SUM(carbs_g) c, SUM(fat_g) fa, SUM(fibre_g) fi, SUM(sugar_g) s, SUM(sodium_mg) na, "
                    "SUM(kcal IS NULL) missing_kcal FROM food_entries WHERE day_id=? AND deleted=0", (day_id,)).fetchone()
    b = con.execute("SELECT SUM(CASE WHEN category='water' THEN volume_ml END) water, "
                    "SUM(CASE WHEN category!='water' THEN volume_ml END) other_ml, "
                    "SUM(CASE WHEN category!='water' THEN 1 ELSE 0 END) n_other, "
                    "SUM(CASE WHEN category='water' THEN 1 ELSE 0 END) n_water, "
                    "SUM(kcal) kcal, SUM(protein_g) p, SUM(carbs_g) c, SUM(fat_g) fa, SUM(fibre_g) fi, "
                    "SUM(sugar_g) s, SUM(sodium_mg) na, SUM(caffeine_mg) caf, "
                    f"SUM(CASE WHEN category IN ({','.join(repr(x) for x in SUGARY)}) THEN 1 ELSE 0 END) sugary, "
                    "SUM(CASE WHEN category='diet_soft_drink' THEN 1 ELSE 0 END) diet, "
                    "SUM(CASE WHEN category='alcohol' THEN 1 ELSE 0 END) alcohol "
                    "FROM beverage_entries WHERE day_id=? AND deleted=0", (day_id,)).fetchone()
    bev_kcal = b["kcal"] or 0

    def add(a, c):
        return None if a is None and c is None else (a or 0) + (c or 0)
    est = con.execute("SELECT SUM(verification='estimated') e, SUM(verification='reference') r, "
                      "SUM(verification='label_verified') v FROM (SELECT verification FROM food_entries WHERE day_id=? "
                      "AND deleted=0 UNION ALL SELECT verification FROM beverage_entries WHERE day_id=? AND deleted=0 "
                      "AND category!='water')", (day_id, day_id)).fetchone()
    return {
        "food_entries": f["n"], "kcal": add(f["kcal"], b["kcal"]),
        "kcal_low": add(f["lo"], bev_kcal) if f["lo"] is not None else (bev_kcal or None),
        "kcal_high": add(f["hi"], bev_kcal) if f["hi"] is not None else (bev_kcal or None),
        "protein_g": add(f["p"], b["p"]), "carbs_g": add(f["c"], b["c"]), "fat_g": add(f["fa"], b["fa"]),
        "fibre_g": add(f["fi"], b["fi"]), "sugar_g": add(f["s"], b["s"]), "sodium_mg": add(f["na"], b["na"]),
        "water_ml": b["water"] or 0, "water_entries": b["n_water"] or 0, "other_bev_ml": b["other_ml"] or 0,
        "other_bev_count": b["n_other"] or 0, "bev_kcal": bev_kcal, "caffeine_mg": b["caf"] or 0,
        "sugary_drinks": b["sugary"] or 0, "diet_drinks": b["diet"] or 0, "alcohol_drinks": b["alcohol"] or 0,
        "food_missing_kcal": f["missing_kcal"] or 0,
        "items_estimated": est["e"] or 0, "items_reference": est["r"] or 0, "items_verified": est["v"] or 0,
    }


def ack_line(con, day_id) -> str:
    t = day_totals(con, day_id)
    from .db import get_targets
    tg = get_targets(con, day_id)

    def vs(key, val, unit, n=0):
        tv = tg.get(key, {}).get("value")
        if tv and key == "water_ml":
            tv = tv / 1000
        s = f"{val:,.{n}f}{unit}" if val is not None else "—"
        return f"{s} / {tv:,.{n}f}{unit}" if tv else s
    parts = [f"Water {vs('water_ml', t['water_ml'] / 1000, ' L', 2) if t['water_ml'] else 'none logged'}",
             f"Protein ~{vs('protein_g', t['protein_g'], ' g')}",
             f"Calories ~{vs('kcal', t['kcal'], ' kcal')}"]
    if t["caffeine_mg"]:
        parts.append(f"Caffeine ~{t['caffeine_mg']:.0f} mg")
    if t["sugary_drinks"]:
        parts.append(f"Sugary drinks {t['sugary_drinks']}")
    return f"[{day_id}] " + " · ".join(parts)
