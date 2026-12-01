#!/usr/bin/env python3
"""Saved configs + add-ons and recipes — one-tap re-logging.

A config is a named, saved version of a food (base food + size +
add-ons) with the total nutrition already worked out and verified.
A recipe is home-cooked food with estimated macros and ingredient
lines as the working-out. Logging from either creates a calorie
entry carrying the snapshot numbers — history never moves when the
library is corrected later.

Rules applied here (never in the UI):
- Money stays separate (decision 7): re-logging never creates a
  transaction; price_listed is informational only, pre-filled but
  editable at log time (audit B24).
- Duplicate-logging guard (audit B11): logging a config/recipe
  already logged today returns a confirmation flag ("Already logged
  today at 19:30 — log again?") without blocking — the caller
  confirms, then the entry is created.
- Config recipe-change flag (audit B6 / decision A3): a new verified
  total disagreeing with the config by more than 10% is flagged
  ("This drink now shows X kcal, your saved config says Y — update
  it?"); old entries keep their snapshots.
- B21 floor: the API validates on write and warns when kcal differs
  from linked per-serving x qty by more than rounding (the O3
  per-unit restructure is still deferred — this validation is the
  floor, and the form recomputes totals when qty changes).
- Second-log prompt (audit B3): after the second log of the same
  dish name with no recipe, the response prompts "save as recipe?".
- Suggest-don't-apply (audit B5/B27): logging a meal from a recipe
  returns a deduction suggestion (ingredients + FIFO batch
  pre-selected) — the API NEVER applies it; the UI/FRIDAY confirms
  with the user first. Stock only moves when he says so.
"""
from datetime import date as _date

from .. import copy
from ..copy import SALT_FROM_SODIUM
from ..util import as_int, num
from .calories import salt_from_sodium
from .groceries import batch_stock

CONFIG_CHANGE_THRESHOLD = 0.10  # 10% (decision A3)


def config_dict(db, row):
    """A config row with its add-ons, salt, usage counts and verified
    date attached. times_used / last_used are COUNT/MAX over
    calorie_entries (audit R9) — never stored."""
    d = dict(row)
    d["salt_g"] = salt_from_sodium(d.get("sodium_mg"))
    d["addons"] = [r["addon_name"] for r in db.execute(
        "SELECT addon_name FROM config_addons WHERE config_id = ? "
        "ORDER BY id", (d["id"],)).fetchall()]
    d["times_used"] = db.execute(
        "SELECT COUNT(*) c FROM calorie_entries WHERE config_id = ?",
        (d["id"],)).fetchone()["c"]
    last = db.execute(
        "SELECT MAX(entry_date) m FROM calorie_entries "
        "WHERE config_id = ?", (d["id"],)).fetchone()["m"]
    d["last_used"] = last
    d["verified"] = (d.get("created_at") or "")[:10] or None
    return d


def recipe_dict(db, row):
    """A recipe row with its ingredient lines (product names +
    nutrition resolved through products.food_id, audit R10) and
    the working-out total attached."""
    d = dict(row)
    lines = []
    total = 0.0
    for r in db.execute(
            "SELECT ri.*, p.name AS product_name, p.food_id "
            "FROM recipe_ingredients ri LEFT JOIN products p "
            "ON p.id = ri.product_id WHERE ri.recipe_id = ? "
            "ORDER BY ri.id", (d["id"],)).fetchall():
        line = dict(r)
        if line.get("kcal") is not None:
            total += line["kcal"]
        lines.append(line)
    d["ingredients"] = lines
    d["ingredients_kcal_total"] = round(total, 1)
    d["salt_per_serving"] = None  # recipes store no sodium (yet)
    return d


def create_config(db, data):
    """Create a saved config with its add-ons (names only — audit
    R8, no per-add-on numerics). Raises ValueError on bad input."""
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError(copy.ERR_NAME_REQUIRED)
    food_id = as_int(data.get("food_id"))
    if food_id is None or db.execute(
            "SELECT 1 FROM foods WHERE id = ?", (food_id,)).fetchone() \
            is None:
        raise ValueError(copy.ERR_FOOD_NOT_FOUND)
    kcal = num(data.get("kcal"))
    if kcal is None:
        raise ValueError(copy.ERR_MISSING_FIELDS_API.format(fields="kcal"))
    sodium = num(data.get("sodium_mg"))
    if sodium is None and num(data.get("salt_g")) is not None:
        sodium = num(data.get("salt_g")) * 400
    cur = db.execute(
        "INSERT INTO saved_configs (name, food_id, brand, outlet, "
        "size_portion, kcal, protein_g, carbs_g, sugars_g, fat_g, "
        "saturated_fat_g, fibre_g, sodium_mg, allergens, price_listed, "
        "confidence, nutrition_source) VALUES (?,?,?,?,?,?,?,?,?,"
        "?,?,?,?,?,?,?,?)",
        (name, food_id, (data.get("brand") or "").strip() or None,
         (data.get("outlet") or "").strip() or None,
         (data.get("size_portion") or "").strip() or None, kcal,
         num(data.get("protein_g")), num(data.get("carbs_g")),
         num(data.get("sugars_g")), num(data.get("fat_g")),
         num(data.get("saturated_fat_g")), num(data.get("fibre_g")),
         sodium, (data.get("allergens") or "").strip() or None,
         num(data.get("price_listed")),
         (data.get("confidence") or "").strip() or None,
         (data.get("nutrition_source") or "").strip() or None))
    config_id = cur.lastrowid
    for addon in data.get("addons") or []:
        addon = str(addon or "").strip()
        if addon:
            db.execute(
                "INSERT INTO config_addons (config_id, addon_name) "
                "VALUES (?, ?)", (config_id, addon))
    db.commit()
    row = db.execute("SELECT * FROM saved_configs WHERE id = ?",
                     (config_id,)).fetchone()
    return config_dict(db, row)


def check_config_change(config, new_kcal):
    """Audit B6: a new verified total disagreeing with the config by
    more than 10% is flagged. Returns the flag text, or None when
    the totals agree (or the new total is missing)."""
    if new_kcal is None or config.get("kcal") is None:
        return None
    old = float(config["kcal"])
    new = float(new_kcal)
    if old <= 0:
        return None
    if abs(new - old) / old > CONFIG_CHANGE_THRESHOLD:
        return copy.FLAG_CONFIG_CHANGED.format(
            new_kcal=int(new) if float(new).is_integer() else new,
            old_kcal=int(old) if float(old).is_integer() else old)
    return None


def update_config(db, config_id, fields):
    """Edit a config. A new kcal that disagrees by >10% is flagged
    in the returned dict (flag key) — the edit still applies; the
    flag is the question, not a block. Old entries keep their
    snapshots."""
    row = db.execute("SELECT * FROM saved_configs WHERE id = ?",
                     (config_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_CONFIG_NOT_FOUND)
    old = dict(row)
    new = dict(old)
    for key in ("name", "food_id", "brand", "outlet", "size_portion",
                "kcal", "protein_g", "carbs_g", "sugars_g", "fat_g",
                "saturated_fat_g", "fibre_g", "sodium_mg", "allergens",
                "price_listed", "confidence", "nutrition_source",
                "is_active"):
        if key in fields:
            new[key] = fields[key]
    if new.get("kcal") is None:
        raise ValueError(copy.ERR_MISSING_FIELDS_API.format(fields="kcal"))
    flag = check_config_change(old, new.get("kcal"))
    cols = ["name", "food_id", "brand", "outlet", "size_portion",
            "kcal", "protein_g", "carbs_g", "sugars_g", "fat_g",
            "saturated_fat_g", "fibre_g", "sodium_mg", "allergens",
            "price_listed", "confidence", "nutrition_source",
            "is_active"]
    db.execute(
        f"UPDATE saved_configs SET {', '.join(c + ' = ?' for c in cols)} "
        f"WHERE id = ?", [new[c] for c in cols] + [config_id])
    if "addons" in fields:
        db.execute("DELETE FROM config_addons WHERE config_id = ?",
                   (config_id,))
        for addon in fields["addons"] or []:
            addon = str(addon or "").strip()
            if addon:
                db.execute(
                    "INSERT INTO config_addons (config_id, addon_name) "
                    "VALUES (?, ?)", (config_id, addon))
    db.commit()
    out = config_dict(db, db.execute(
        "SELECT * FROM saved_configs WHERE id = ?",
        (config_id,)).fetchone())
    if flag:
        out["flag"] = flag
    return out


def create_recipe(db, data):
    """Create a recipe with ingredient lines. The per-serving total
    defaults to the ingredient lines' sum / servings when not given
    (the lines are the working-out; the per-serving number counts).
    Nutrition resolves through products.food_id (audit R10)."""
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError(copy.ERR_NAME_REQUIRED)
    servings = num(data.get("servings")) or 1
    if servings <= 0:
        raise ValueError("servings must be greater than zero")
    lines = data.get("ingredients") or []
    line_total = 0.0
    for line in lines:
        if line.get("kcal") is not None:
            line_total += float(line["kcal"])
        if line.get("product_id") is not None and db.execute(
                "SELECT 1 FROM products WHERE id = ?",
                (line["product_id"],)).fetchone() is None:
            raise ValueError(copy.ERR_PRODUCT_NOT_FOUND)
    kcal_per_serving = num(data.get("kcal_per_serving"))
    if kcal_per_serving is None and line_total:
        kcal_per_serving = round(line_total / servings, 1)
    cur = db.execute(
        "INSERT INTO recipes (name, servings, kcal_per_serving, "
        "protein_per_serving, carbs_per_serving, fat_per_serving, "
        "confidence, estimation_note, notes) VALUES (?,?,?,?,?,?,?,?,?)",
        (name, servings, kcal_per_serving,
         num(data.get("protein_per_serving")),
         num(data.get("carbs_per_serving")),
         num(data.get("fat_per_serving")),
         (data.get("confidence") or "estimated").strip(),
         (data.get("estimation_note") or "").strip() or None,
         (data.get("notes") or "").strip() or None))
    recipe_id = cur.lastrowid
    for line in lines:
        db.execute(
            "INSERT INTO recipe_ingredients (recipe_id, product_id, "
            "qty, unit, kcal) VALUES (?,?,?,?,?)",
            (recipe_id, as_int(line.get("product_id")),
             num(line.get("qty")), str(line.get("unit") or "").strip(),
             num(line.get("kcal"))))
    db.commit()
    row = db.execute("SELECT * FROM recipes WHERE id = ?",
                     (recipe_id,)).fetchone()
    return recipe_dict(db, row)


def update_recipe(db, recipe_id, fields):
    """Edit a recipe (and its ingredient lines when given)."""
    row = db.execute("SELECT * FROM recipes WHERE id = ?",
                     (recipe_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_RECIPE_NOT_FOUND)
    new = dict(row)
    for key in ("name", "servings", "kcal_per_serving",
                "protein_per_serving", "carbs_per_serving",
                "fat_per_serving", "confidence", "estimation_note",
                "notes"):
        if key in fields:
            new[key] = fields[key]
    if not (new.get("name") or "").strip():
        raise ValueError(copy.ERR_NAME_REQUIRED)
    cols = ["name", "servings", "kcal_per_serving",
            "protein_per_serving", "carbs_per_serving",
            "fat_per_serving", "confidence", "estimation_note", "notes"]
    db.execute(
        f"UPDATE recipes SET {', '.join(c + ' = ?' for c in cols)} "
        f"WHERE id = ?", [new[c] for c in cols] + [recipe_id])
    if "ingredients" in fields:
        db.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?",
                   (recipe_id,))
        for line in fields["ingredients"] or []:
            db.execute(
                "INSERT INTO recipe_ingredients (recipe_id, product_id, "
                "qty, unit, kcal) VALUES (?,?,?,?,?)",
                (recipe_id, as_int(line.get("product_id")),
                 num(line.get("qty")), str(line.get("unit") or "").strip(),
                 num(line.get("kcal"))))
    db.commit()
    return recipe_dict(db, db.execute(
        "SELECT * FROM recipes WHERE id = ?", (recipe_id,)).fetchone())


# ------------------------------------------------------------------ logging

def already_logged_today(db, entry_date, config_id=None, recipe_id=None):
    """The B11 guard: the entry already logged today from this config
    or recipe, or None. (A plain food log is not guarded — only the
    one-tap sources, where a double-tap is the failure.)"""
    if config_id is not None:
        row = db.execute(
            "SELECT * FROM calorie_entries WHERE entry_date = ? "
            "AND config_id = ? ORDER BY time_eaten DESC, id DESC LIMIT 1",
            (entry_date, config_id)).fetchone()
    elif recipe_id is not None:
        row = db.execute(
            "SELECT * FROM calorie_entries WHERE entry_date = ? "
            "AND recipe_id = ? ORDER BY time_eaten DESC, id DESC LIMIT 1",
            (entry_date, recipe_id)).fetchone()
    else:
        return None
    return dict(row) if row else None


def validate_entry_kcal(kcal, per_serving, qty=1):
    """B21 floor: warn when kcal differs from linked per-serving x
    qty by more than rounding (1 kcal or 1% of the expected total,
    whichever is larger). Returns the warning text, or None. The O3
    per-unit restructure is still deferred — this is the floor."""
    if kcal is None or per_serving is None:
        return None
    qty = qty or 1
    expected = float(per_serving) * float(qty)
    tolerance = max(1.0, 0.01 * expected)
    if abs(float(kcal) - expected) > tolerance:
        return copy.ERR_KCAL_MISMATCH
    return None


def save_recipe_prompt(db, item_name, recipe_id=None):
    """Audit B3: after the SECOND log of the same dish name with no
    recipe, prompt "save as recipe?". Returns the flag text, or None.
    """
    if recipe_id is not None or not item_name:
        return None
    count = db.execute(
        "SELECT COUNT(*) c FROM calorie_entries WHERE item = ? "
        "COLLATE NOCASE AND recipe_id IS NULL",
        (item_name,)).fetchone()["c"]
    if count == 2:
        return copy.FLAG_SAVE_RECIPE.format(name=item_name)
    return None


def _insert_entry(db, entry):
    # kcal is NOT NULL in the schema: an unknown total is stored as
    # 0 and flagged as missing by day_summaries (audit B12 — the
    # flag, not the 0, is what the totals show).
    if entry.get("kcal") is None:
        entry["kcal"] = 0
    cols = ["entry_date", "time_eaten", "item", "qty", "kcal",
            "protein_g", "carbs_g", "sugars_g", "fat_g",
            "saturated_fat_g", "fibre_g", "sodium_mg", "allergens",
            "data_confidence", "nutrition_source", "price_listed",
            "food_id", "config_id", "recipe_id", "entry_source"]
    cur = db.execute(
        f"INSERT INTO calorie_entries ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})",
        [entry.get(c) for c in cols])
    db.commit()
    row = db.execute("SELECT * FROM calorie_entries WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return dict(row)


def log_from_config(db, config_id, entry_date, time_eaten=None,
                    price_listed=None, qty=1, confirm_duplicate=False):
    """One-tap re-log from a saved config. Numbers are snapshotted
    from the config; price_listed is pre-filled but editable at log
    time (audit B24); money stays separate — no transaction is
    created. Returns {"created": bool, "entry": ..., "already_logged":
    ...} — when the config was already logged today and the caller
    has not confirmed, nothing is created and the flag is returned
    instead (audit B11, confirm-don't-block)."""
    row = db.execute("SELECT * FROM saved_configs WHERE id = ?",
                     (config_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_CONFIG_NOT_FOUND)
    config = dict(row)
    if not config.get("is_active"):
        raise ValueError("this saved config is retired")
    entry_date = entry_date or datetime_now_date()
    dup = already_logged_today(db, entry_date, config_id=config_id)
    if dup and not confirm_duplicate:
        return {"created": False, "entry": None,
                "already_logged": {
                    "time": dup.get("time_eaten"),
                    "entry_id": dup["id"],
                    "flag": copy.FLAG_ALREADY_LOGGED.format(
                        time=dup.get("time_eaten") or "?")}}
    qty = qty or 1
    entry = {
        "entry_date": entry_date, "time_eaten": time_eaten,
        "item": config["name"], "qty": qty,
        "kcal": config["kcal"] * qty if config.get("kcal") is not None
        else None,
        "protein_g": config["protein_g"] * qty
        if config.get("protein_g") is not None else None,
        "carbs_g": config["carbs_g"] * qty
        if config.get("carbs_g") is not None else None,
        "sugars_g": config["sugars_g"] * qty
        if config.get("sugars_g") is not None else None,
        "fat_g": config["fat_g"] * qty
        if config.get("fat_g") is not None else None,
        "saturated_fat_g": config["saturated_fat_g"] * qty
        if config.get("saturated_fat_g") is not None else None,
        "fibre_g": config["fibre_g"] * qty
        if config.get("fibre_g") is not None else None,
        "sodium_mg": config["sodium_mg"] * qty
        if config.get("sodium_mg") is not None else None,
        "allergens": config.get("allergens"),
        "data_confidence": config.get("confidence"),
        "nutrition_source": config.get("nutrition_source"),
        "price_listed": price_listed if price_listed is not None
        else config.get("price_listed"),
        "food_id": config.get("food_id"), "config_id": config_id,
        "recipe_id": None, "entry_source": "config",
    }
    created = _insert_entry(db, entry)
    out = {"created": True, "entry": created,
           "already_logged": None}
    if dup:
        out["already_logged"] = {
            "time": dup.get("time_eaten"), "entry_id": dup["id"],
            "flag": copy.FLAG_ALREADY_LOGGED.format(
                time=dup.get("time_eaten") or "?")}
    return out


def log_from_recipe(db, recipe_id, entry_date, time_eaten=None,
                    qty=1, confirm_duplicate=False):
    """One-tap log from a recipe: qty x per-serving (audit B25).
    Returns the same shape as log_from_config, plus a deduction
    suggestion (suggest-don't-apply, audit B5) — never applied."""
    row = db.execute("SELECT * FROM recipes WHERE id = ?",
                     (recipe_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_RECIPE_NOT_FOUND)
    recipe = dict(row)
    entry_date = entry_date or datetime_now_date()
    dup = already_logged_today(db, entry_date, recipe_id=recipe_id)
    if dup and not confirm_duplicate:
        return {"created": False, "entry": None,
                "already_logged": {
                    "time": dup.get("time_eaten"),
                    "entry_id": dup["id"],
                    "flag": copy.FLAG_ALREADY_LOGGED.format(
                        time=dup.get("time_eaten") or "?")},
                "deduction_suggestion": None}
    qty = qty or 1
    per = recipe.get("kcal_per_serving")
    entry = {
        "entry_date": entry_date, "time_eaten": time_eaten,
        "item": recipe["name"], "qty": qty,
        "kcal": per * qty if per is not None else None,
        "protein_g": recipe["protein_per_serving"] * qty
        if recipe.get("protein_per_serving") is not None else None,
        "carbs_g": recipe["carbs_per_serving"] * qty
        if recipe.get("carbs_per_serving") is not None else None,
        "sugars_g": None,
        "fat_g": recipe["fat_per_serving"] * qty
        if recipe.get("fat_per_serving") is not None else None,
        "saturated_fat_g": None, "fibre_g": None, "sodium_mg": None,
        "allergens": None,
        "data_confidence": recipe.get("confidence") or "estimated",
        "nutrition_source": recipe.get("estimation_note"),
        "price_listed": None,
        "food_id": None, "config_id": None, "recipe_id": recipe_id,
        "entry_source": "recipe",
    }
    created = _insert_entry(db, entry)
    out = {"created": True, "entry": created,
           "already_logged": None,
           "deduction_suggestion": suggest_deduction(db, recipe_id, qty)}
    if dup:
        out["already_logged"] = {
            "time": dup.get("time_eaten"), "entry_id": dup["id"],
            "flag": copy.FLAG_ALREADY_LOGGED.format(
                time=dup.get("time_eaten") or "?")}
    return out


def datetime_now_date():
    """Today (UTC date — entry dates are dates, not instants; the
    London-date rule applies to expiry, not to when a meal was eaten)."""
    return _date.today().strftime("%Y-%m-%d")


def suggest_deduction(db, recipe_id, servings_eaten=1):
    """Suggest-don't-apply (audit B5/B27): for each ingredient line,
    the earliest-expiring batch with stock (FIFO) and the amount the
    recipe uses, scaled by servings eaten. Returns a list of
    suggestions — the API NEVER applies them; the UI/FRIDAY confirms
    with the user first. Lines with no batch in stock are returned
    with batch_id None so the gap is visible, not hidden."""
    recipe = db.execute("SELECT * FROM recipes WHERE id = ?",
                        (recipe_id,)).fetchone()
    if recipe is None:
        return []
    servings = recipe["servings"] or 1
    scale = (servings_eaten or 1) / servings
    suggestions = []
    for line in db.execute(
            "SELECT ri.*, p.name AS product_name "
            "FROM recipe_ingredients ri LEFT JOIN products p "
            "ON p.id = ri.product_id WHERE ri.recipe_id = ? "
            "ORDER BY ri.id", (recipe_id,)).fetchall():
        line = dict(line)
        qty = (line["qty"] or 0) * scale
        batch = None
        if line.get("product_id"):
            for b in db.execute(
                    "SELECT b.id FROM grocery_batches b "
                    "JOIN grocery_batch_stock s ON s.batch_id = b.id "
                    "WHERE b.product_id = ? AND s.qty_remaining > 0 "
                    "ORDER BY b.expiry_date IS NULL, b.expiry_date, b.id",
                    (line["product_id"],)).fetchall():
                stock = batch_stock(db, b["id"])
                if stock and stock["qty_remaining"] > 0:
                    batch = stock
                    break
        suggestions.append({
            "product_id": line.get("product_id"),
            "product_name": line.get("product_name"),
            "qty": round(qty, 2), "unit": line.get("unit"),
            "batch_id": batch["id"] if batch else None,
            "batch_remaining": batch["qty_remaining"] if batch else None,
            "batch_unit": batch["unit"] if batch else None,
            "batch_expiry": batch.get("expiry_date") if batch else None,
            "flag": copy.FLAG_USE_SUGGESTION.format(
                qty=round(qty, 2), unit=line.get("unit"),
                batch=(batch.get("product_name") or "")
                + (f" (batch {batch['id']})" if batch else ""))
            if batch else None,
        })
    return suggestions
