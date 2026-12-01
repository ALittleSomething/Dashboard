#!/usr/bin/env python3
"""Foods library + barcode lookup + CoFID search.

Local-first lookup order (audit D7, design §9):
- barcode: own products.barcode / product_barcodes, then own
  foods.barcode, then Open Food Facts;
- generic name: own foods, then CoFID (local import), then Open
  Food Facts search.

Open Food Facts needs no key and no account, but a custom
User-Agent header is mandatory, and reads are rate-limited
(~15 product reads/min, ~10 searches/min) — the calls below are
throttled in-process and every result is cached in foods, so a
second scan never asks again. Unknown barcode -> a food with NULL
macros and confidence 'unknown', flagged needs_review — NEVER 0
for unknown (audit B2/B12): NULL means "unknown", 0 means "zero".

CoFID is a local table (scripts/import_cofid.py) — lookups work
offline once imported. Salt is never stored: sodium x 0.0025 on
display (audit R3); a source that publishes salt only is converted
at write time (sodium = salt x 400).
"""
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from .. import copy
from ..copy import SALT_FROM_SODIUM
from ..util import as_int, num
from .calories import salt_from_sodium
from .groceries import find_product_by_barcode

OFF_BASE = "https://world.openfoodfacts.org"
# Open Food Facts requires a descriptive User-Agent; without one
# the request is rejected. Keep it honest: what this is, and that
# it is a personal, non-commercial dashboard.
OFF_USER_AGENT = "Dashboard/1.0 (personal food dashboard; +https://github.com/ALittleSomething/Dashboard)"
# Stay under the published limits (15 product reads/min, 10
# searches/min) with headroom: 12 reads and 8 searches per minute.
_OFF_READS = []
_OFF_SEARCHES = []
_OFF_READ_LIMIT = 12
_OFF_SEARCH_LIMIT = 8


def _throttle(calls, limit):
    """In-process rate limit: True when a call may proceed now."""
    now = time.monotonic()
    while calls and calls[0] < now - 60:
        calls.pop(0)
    if len(calls) >= limit:
        return False
    calls.append(now)
    return True


def _off_get(path, params=None):
    """One GET to Open Food Facts with the mandatory User-Agent.
    Returns the parsed JSON dict, or None on any failure (network,
    timeout, bad JSON, rate limit) — a lookup miss is never an
    exception for the caller."""
    is_search = "search" in path
    if not _throttle(_OFF_SEARCHES if is_search else _OFF_READS,
                     _OFF_SEARCH_LIMIT if is_search else _OFF_READ_LIMIT):
        return None
    url = OFF_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "User-Agent": OFF_USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None


def _off_nutriments_to_food(nutriments):
    """OFF nutriments (per 100g, sodium in GRAMS) -> foods columns
    (per 100g, sodium in MG). A missing key stays None — never 0."""
    if not nutriments:
        return {}
    def _g(key):
        v = num(nutriments.get(key))
        return v
    sodium_g = _g("sodium_100g")
    sodium_mg = None
    if sodium_g is not None:
        sodium_mg = sodium_g * 1000
    elif _g("salt_100g") is not None:
        # Salt only: sodium = salt x 400 (audit R3 rule).
        sodium_mg = _g("salt_100g") * 400
    return {
        "kcal_per_100g": _g("energy-kcal_100g"),
        "protein_per_100g": _g("proteins_100g"),
        "carbs_per_100g": _g("carbohydrates_100g"),
        "sugars_per_100g": _g("sugars_100g"),
        "fat_per_100g": _g("fat_100g"),
        "saturated_fat_per_100g": _g("saturated-fat_100g"),
        "fibre_per_100g": _g("fiber_100g"),
        "sodium_per_100g": sodium_mg,
    }


def _off_product_to_food(product, barcode):
    """An OFF product dict -> a foods row dict (per-100g basis)."""
    nutriments = product.get("nutriments") or {}
    food = {
        "name": (product.get("product_name") or "").strip() or None,
        "brand": (product.get("brands") or "").split(",")[0].strip()
        if product.get("brands") else None,
        "barcode": barcode,
        "serving_qty": None,
        "serving_unit": None,
        "allergens": (product.get("allergens") or "").strip() or None,
        "confidence": "published",
        "nutrition_source": "Open Food Facts",
    }
    food.update(_off_nutriments_to_food(nutriments))
    return food


# ------------------------------------------------------------------ foods

FOOD_MACRO_100G = ("kcal_per_100g", "protein_per_100g",
                   "carbs_per_100g", "fat_per_100g")
FOOD_MACRO_SERVING = ("kcal_per_serving", "protein_per_serving",
                      "carbs_per_serving", "fat_per_serving")


def food_completeness(food):
    """Completeness check (audit B12): kcal, protein, carbs and fat
    all present on at least one basis (per 100g or per serving), or
    the row is flagged incomplete with the missing fields listed.
    Returns {"complete": bool, "missing": [...]}."""
    missing = []
    for label, cols in (("kcal", ("kcal_per_100g", "kcal_per_serving")),
                        ("protein", ("protein_per_100g",
                                    "protein_per_serving")),
                        ("carbs", ("carbs_per_100g",
                                  "carbs_per_serving")),
                        ("fat", ("fat_per_100g", "fat_per_serving"))):
        if all(food.get(c) is None for c in cols):
            missing.append(label)
    return {"complete": not missing, "missing": missing}


def food_dict(db, row):
    """A food row with salt (computed from sodium), completeness and
    usage counts attached. times_used / last_used are COUNT/MAX over
    calorie_entries (audit R9) — never stored."""
    d = dict(row)
    d["salt_per_100g"] = salt_from_sodium(d.get("sodium_per_100g"))
    d["salt_per_serving"] = salt_from_sodium(d.get("sodium_per_serving"))
    comp = food_completeness(d)
    d["complete"] = comp["complete"]
    d["missing_macros"] = comp["missing"]
    d["times_used"] = db.execute(
        "SELECT COUNT(*) c FROM calorie_entries WHERE food_id = ?",
        (d["id"],)).fetchone()["c"]
    last = db.execute(
        "SELECT MAX(entry_date) m FROM calorie_entries WHERE food_id = ?",
        (d["id"],)).fetchone()["m"]
    d["last_used"] = last
    return d


def search_foods(db, query, limit=20):
    """Search the local library by name or brand."""
    query = (query or "").strip()
    if not query:
        return []
    rows = db.execute(
        "SELECT * FROM foods WHERE (name LIKE ? OR brand LIKE ?) "
        "AND is_active = 1 ORDER BY name LIMIT ?",
        (f"%{query}%", f"%{query}%", limit)).fetchall()
    return [food_dict(db, r) for r in rows]


def create_food(db, data):
    """Create a food. Salt without sodium is converted at write time
    (sodium = salt x 400, audit R3); a barcode that already exists
    returns the existing row. Raises ValueError on bad input."""
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError(copy.ERR_NAME_REQUIRED)
    barcode = (data.get("barcode") or "").strip() or None
    if barcode:
        existing = db.execute("SELECT * FROM foods WHERE barcode = ?",
                              (barcode,)).fetchone()
        if existing:
            return food_dict(db, existing), False
    category_id = data.get("category_id")
    if category_id is not None:
        cat = db.execute(
            "SELECT kind FROM categories WHERE id = ?",
            (category_id,)).fetchone()
        if cat is None:
            raise ValueError(copy.ERR_CATEGORY_NOT_FOUND)
        if cat["kind"] != "food":
            raise ValueError(copy.ERR_CATEGORY_WRONG_KIND.format(
                kind="food"))
    sodium_100g = num(data.get("sodium_per_100g"))
    sodium_serving = num(data.get("sodium_per_serving"))
    if sodium_100g is None and num(data.get("salt_per_100g")) is not None:
        sodium_100g = num(data.get("salt_per_100g")) * 400
    if sodium_serving is None \
            and num(data.get("salt_per_serving")) is not None:
        sodium_serving = num(data.get("salt_per_serving")) * 400
    cols = ["name", "brand", "category_id", "barcode", "serving_qty",
            "serving_unit", "kcal_per_100g", "protein_per_100g",
            "carbs_per_100g", "sugars_per_100g", "fat_per_100g",
            "saturated_fat_per_100g", "fibre_per_100g",
            "sodium_per_100g", "kcal_per_serving", "protein_per_serving",
            "carbs_per_serving", "sugars_per_serving", "fat_per_serving",
            "saturated_fat_per_serving", "fibre_per_serving",
            "sodium_per_serving", "allergens", "confidence",
            "nutrition_source", "notes"]
    vals = [name, (data.get("brand") or "").strip() or None, category_id,
            barcode, num(data.get("serving_qty")),
            (data.get("serving_unit") or "").strip() or None,
            num(data.get("kcal_per_100g")),
            num(data.get("protein_per_100g")),
            num(data.get("carbs_per_100g")),
            num(data.get("sugars_per_100g")), num(data.get("fat_per_100g")),
            num(data.get("saturated_fat_per_100g")),
            num(data.get("fibre_per_100g")), sodium_100g,
            num(data.get("kcal_per_serving")),
            num(data.get("protein_per_serving")),
            num(data.get("carbs_per_serving")),
            num(data.get("sugars_per_serving")),
            num(data.get("fat_per_serving")),
            num(data.get("saturated_fat_per_serving")),
            num(data.get("fibre_per_serving")), sodium_serving,
            (data.get("allergens") or "").strip() or None,
            (data.get("confidence") or "").strip() or None,
            (data.get("nutrition_source") or "").strip() or None,
            (data.get("notes") or "").strip() or None]
    cur = db.execute(
        f"INSERT INTO foods ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)})", vals)
    db.commit()
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    return food_dict(db, row), True


def create_unknown_food(db, barcode, name=None):
    """Unknown barcode (audit B2): save the barcode locally with NULL
    macros and confidence 'unknown', flagged needs_review — the next
    scan finds it locally without asking OFF, and a human fills the
    numbers. NEVER store 0 for unknown."""
    barcode = (barcode or "").strip()
    if not barcode:
        raise ValueError(copy.ERR_BARCODE_REQUIRED)
    existing = db.execute("SELECT * FROM foods WHERE barcode = ?",
                          (barcode,)).fetchone()
    if existing:
        d = food_dict(db, existing)
        d["needs_review"] = True
        return d, False
    food, _created = create_food(db, {
        "name": name or f"Unknown product ({barcode})",
        "barcode": barcode, "confidence": "unknown",
        "nutrition_source": "barcode scan — not found in Open Food Facts",
        "notes": "Barcode unknown to Open Food Facts; fill in by hand."})
    food["needs_review"] = True
    return food, True


def delete_food(db, food_id):
    """Foods are retired, not deleted, while configs or entries
    reference them (audit B15 — a config keeps working off its own
    totals either way, but the library must not be broken from
    underneath it)."""
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (food_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_FOOD_NOT_FOUND)
    refs = db.execute(
        "SELECT COUNT(*) c FROM saved_configs WHERE food_id = ?",
        (food_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM calorie_entries WHERE food_id = ?",
        (food_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM products WHERE food_id = ?",
        (food_id,)).fetchone()["c"]
    if refs:
        raise ValueError(copy.ERR_FOOD_REFERENCED)
    db.execute("DELETE FROM foods WHERE id = ?", (food_id,))
    db.commit()


def retire_food(db, food_id):
    """Retire a food (is_active=0) — the safe delete."""
    row = db.execute("SELECT * FROM foods WHERE id = ?",
                     (food_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_FOOD_NOT_FOUND)
    db.execute("UPDATE foods SET is_active = 0 WHERE id = ?",
               (food_id,))
    db.commit()
    return food_dict(db, db.execute(
        "SELECT * FROM foods WHERE id = ?", (food_id,)).fetchone())


# ------------------------------------------------------------------ barcode

def lookup_barcode(db, barcode, cache=True):
    """Barcode lookup, local-first (audit D7: products first, then
    foods, then Open Food Facts). Returns {"source": ..., "food":
    ...} where source is 'product', 'food', 'open_food_facts',
    'unknown' or 'unavailable' (OFF unreachable / rate-limited).
    With cache=True an OFF hit is saved into foods (confidence
    'published', source 'Open Food Facts') so the next scan is local.
    """
    barcode = (barcode or "").strip()
    if not barcode:
        raise ValueError(copy.ERR_BARCODE_REQUIRED)
    product = find_product_by_barcode(db, barcode)
    if product:
        return {"source": "product", "product": product,
                "food": None}
    row = db.execute("SELECT * FROM foods WHERE barcode = ?",
                     (barcode,)).fetchone()
    if row:
        return {"source": "food", "food": food_dict(db, row)}
    data = _off_get(f"/api/v2/product/{barcode}.json")
    if data is None:
        return {"source": "unavailable", "food": None}
    if data.get("status") != 1 or not data.get("product"):
        return {"source": "unknown", "food": None}
    food_data = _off_product_to_food(data["product"], barcode)
    if not food_data.get("name"):
        return {"source": "unknown", "food": None}
    if cache:
        food, _created = create_food(db, food_data)
        return {"source": "open_food_facts", "food": food}
    food_data["salt_per_100g"] = salt_from_sodium(
        food_data.get("sodium_per_100g"))
    return {"source": "open_food_facts", "food": food_data}


def search_off(query, limit=10):
    """Open Food Facts text search (generic names, after local foods
    and CoFID have missed). Returns food-like dicts, per-100g basis,
    never stored — the caller saves the one the user picks."""
    query = (query or "").strip()
    if not query:
        return []
    data = _off_get("/cgi/search.pl", {
        "search_terms": query, "search_simple": 1,
        "action": "process", "json": 1, "page_size": limit})
    if not data:
        return []
    out = []
    for product in data.get("products") or []:
        food = _off_product_to_food(
            product, (product.get("code") or "").strip() or None)
        if food.get("name"):
            food["salt_per_100g"] = salt_from_sodium(
                food.get("sodium_per_100g"))
            out.append(food)
    return out


# ------------------------------------------------------------------ CoFID

def cofid_table_exists(db):
    """True once scripts/import_cofid.py has run against this DB."""
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='cofid_foods'").fetchone() is not None


def cofid_search(db, query, limit=20):
    """Search the local CoFID import by food name (generic
    ingredients — the backup after own foods, before OFF search).
    Salt is computed from sodium; values are per 100g. [] when the
    import has not run yet."""
    query = (query or "").strip()
    if not query or not cofid_table_exists(db):
        return []
    rows = db.execute(
        "SELECT * FROM cofid_foods WHERE name LIKE ? "
        "ORDER BY name LIMIT ?", (f"%{query}%", limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["salt_per_100g"] = salt_from_sodium(d.get("sodium_mg"))
        out.append(d)
    return out


def cofid_by_code(db, code):
    """One CoFID row by its food code (e.g. '13-145')."""
    if not code or not cofid_table_exists(db):
        return None
    row = db.execute("SELECT * FROM cofid_foods WHERE code = ?",
                     (str(code).strip(),)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["salt_per_100g"] = salt_from_sodium(d.get("sodium_mg"))
    return d


def food_from_cofid(db, code):
    """Import one CoFID row into the foods library (confidence
    'published', source 'CoFID', per-100g basis). Idempotent: a food
    with the same name and source 'CoFID' is reused, never duplicated.
    Returns (food_dict, created)."""
    row = cofid_by_code(db, code)
    if row is None:
        raise LookupError("CoFID food not found")
    existing = db.execute(
        "SELECT * FROM foods WHERE name = ? "
        "AND nutrition_source = 'CoFID'",
        (row["name"],)).fetchone()
    if existing:
        return food_dict(db, existing), False
    food, created = create_food(db, {
        "name": row["name"],
        "kcal_per_100g": row.get("energy_kcal"),
        "protein_per_100g": row.get("protein_g"),
        "carbs_per_100g": row.get("carbs_g"),
        "sugars_per_100g": row.get("sugars_g"),
        "fat_per_100g": row.get("fat_g"),
        "saturated_fat_per_100g": row.get("saturated_fat_g"),
        "fibre_per_100g": row.get("fibre_g"),
        "sodium_per_100g": row.get("sodium_mg"),
        "confidence": "published",
        "nutrition_source": "CoFID",
        "notes": f"CoFID food code {row['code']}"
        + (f" ({row['group']})" if row.get("group") else ""),
    })
    return food, created


def lookup_food_name(db, query, limit=10):
    """Generic ingredient lookup, in order: own foods, then CoFID,
    then Open Food Facts search. Returns {"source": ..., "results":
    [...]} with source 'foods', 'cofid' or 'open_food_facts'."""
    local = search_foods(db, query, limit=limit)
    if local:
        return {"source": "foods", "results": local}
    cofid = cofid_search(db, query, limit=limit)
    if cofid:
        return {"source": "cofid", "results": cofid}
    return {"source": "open_food_facts",
            "results": search_off(query, limit=limit)}
