#!/usr/bin/env python3
"""Groceries: products, batches, stock events, shops, categories.

Stock is COMPUTED, never stored (audit O1): a batch's remaining
amount and status come from its events via the grocery_batch_stock
view, plus a London-date expiry check in Python (the view uses UTC
date('now') — user-facing "expired today" decisions must use
Europe/London, see london_today()). A batch's remaining packs and
remaining contents are both shown ("1 carton — 13 of 15 eggs left",
audit B5/A4), so partial use is visible instead of hidden in the
events.

Events are accepted only in the batch unit or the contents unit
(audit B5/B16); anything else is rejected at write time. "Use some"
defaults to the contents unit when the product has pack contents.
Nothing here ever applies a stock deduction on its own: the
suggest-don't-apply offer lives in services/configs.py, and stock
only moves when a use is confirmed (decision 2, manual-only stock).
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from .. import config, copy
from ..util import as_int, num, valid_date

LONDON = ZoneInfo("Europe/London")
EVENT_TYPES = ("used", "expired", "wasted", "returned", "adjusted")
CATEGORY_KINDS = ("grocery", "transaction", "food")
SHOP_KINDS = ("supermarket", "corner shop", "market", "online",
              "takeaway", "restaurant", "other")


def london_today():
    """Today's date in Europe/London — the date expiry decisions use.
    The grocery_batch_stock view uses UTC date('now'); the service
    layer never relies on the view's date for user-facing expiry."""
    return datetime.now(LONDON).date()


def _london_date(value):
    if isinstance(value, datetime):
        return value.date()
    return value


# ------------------------------------------------------------------ stock

def batch_stock(db, batch_id, today=None):
    """One batch's computed stock: packs remaining (from the view),
    contents remaining (packs x pack contents, minus contents used —
    the view already converts contents-unit events into pack
    fractions, so contents remaining is packs remaining x pack
    contents), and status with the London date.

    Status (London, audit O1/B9 — deliberately more honest than the
    view's date branch: a batch fully used before its date passed
    shows 'used', not 'expired'):
    - expired: expiry_date is past (London) and something remains, or
      nothing remains and an expired/wasted event exists;
    - returned: nothing remains and the reducing events were all
      returns (audit B10 — a returned pack leaves stock);
    - used: nothing remains, all reducing events were 'used';
    - partially_used: something remains, less than bought;
    - fresh: nothing used and the date has not passed.
    A batch with no expiry date can never be 'expired' by date (B4).
    Returns None when the batch does not exist.
    """
    today = _london_date(today) or london_today()
    row = db.execute(
        "SELECT b.*, s.qty_remaining AS view_remaining, "
        "p.pack_contents_qty, p.pack_contents_unit, p.name AS product_name, "
        "p.brand AS product_brand, p.food_id AS product_food_id, "
        "p.category_id AS product_category_id "
        "FROM grocery_batches b "
        "LEFT JOIN grocery_batch_stock s ON s.batch_id = b.id "
        "LEFT JOIN products p ON p.id = b.product_id "
        "WHERE b.id = ?", (batch_id,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    # The batch's display name is its product's name (a batch has no
    # name of its own — the old item name was the product).
    d["name"] = d.get("product_name")
    remaining = d.get("view_remaining")
    if remaining is None:
        remaining = d["qty_bought"]
    # Contents remaining is computed from the UNROUNDED pack figure:
    # rounding the packs to 4 decimals first and then multiplying
    # back out invents eggs (1 - 2/15 packs x 15 = 13.0005, not 13).
    raw_remaining = float(remaining)
    remaining = round(raw_remaining, 4)
    d["qty_remaining"] = remaining
    pack_qty = d.get("pack_contents_qty")
    pack_unit = d.get("pack_contents_unit")
    if pack_qty:
        d["contents_remaining"] = round(raw_remaining * float(pack_qty), 4)
        d["contents_total"] = round(
            float(d["qty_bought"]) * float(pack_qty), 4)
        d["contents_unit"] = pack_unit
    else:
        d["contents_remaining"] = None
        d["contents_total"] = None
        d["contents_unit"] = None
    expiry = d.get("expiry_date")
    exp_date = None
    if expiry:
        try:
            exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
        except ValueError:
            exp_date = None
    has_waste = db.execute(
        "SELECT 1 FROM grocery_events WHERE batch_id = ? "
        "AND event_type IN ('expired', 'wasted') LIMIT 1",
        (batch_id,)).fetchone() is not None
    has_use = db.execute(
        "SELECT 1 FROM grocery_events WHERE batch_id = ? "
        "AND event_type IN ('used', 'expired', 'wasted') LIMIT 1",
        (batch_id,)).fetchone() is not None
    has_returned = db.execute(
        "SELECT 1 FROM grocery_events WHERE batch_id = ? "
        "AND event_type = 'returned' LIMIT 1",
        (batch_id,)).fetchone() is not None
    if remaining <= 0:
        status = ("expired" if has_waste else
                  "returned" if has_returned and not has_use else "used")
    elif exp_date is not None and exp_date < today:
        status = "expired"
    elif has_use or has_returned:
        status = "partially_used"
    else:
        status = "fresh"
    d["status"] = status
    d["days_left"] = (exp_date - today).days if exp_date else None
    shop = None
    if d.get("shop_id"):
        shop = db.execute("SELECT name FROM shops WHERE id = ?",
                          (d["shop_id"],)).fetchone()
    d["shop_name"] = shop["name"] if shop else None
    return d


def batch_dict(db, row, today=None):
    """A batch row (or id) as a dict with computed stock attached."""
    if isinstance(row, int):
        return batch_stock(db, row, today=today)
    return batch_stock(db, row["id"], today=today)


def batch_events(db, batch_id):
    """A batch's event history, newest first, with reason labels."""
    rows = db.execute(
        "SELECT e.*, w.label AS reason_label FROM grocery_events e "
        "LEFT JOIN waste_reasons w ON w.id = e.reason_id "
        "WHERE e.batch_id = ? ORDER BY e.event_date DESC, e.id DESC",
        (batch_id,)).fetchall()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ expiry

def expiring_groups(db, today=None):
    """Batches with stock left, grouped by expiry urgency (London
    dates). Returns {"expired", "today", "tomorrow", "this_week",
    "no_expiry"} where each batch dict carries days_left (negative =
    already expired). this_week = expiring in 2-7 days. Batches with
    nothing left are excluded (used up is not expiring); batches
    with no expiry date are never urgent — they get their own
    "No expiry" group and never sort as most urgent (audit B4:
    ORDER BY expiry_date IS NULL, expiry_date).
    """
    today = _london_date(today) or london_today()
    rows = db.execute(
        "SELECT b.* FROM grocery_batches b "
        "JOIN grocery_batch_stock s ON s.batch_id = b.id "
        "WHERE s.qty_remaining > 0 "
        "ORDER BY b.expiry_date IS NULL, b.expiry_date, b.id").fetchall()
    groups = {"expired": [], "today": [], "tomorrow": [],
              "this_week": [], "no_expiry": []}
    for r in rows:
        d = batch_stock(db, r["id"], today=today)
        if d is None:
            continue
        days_left = d["days_left"]
        if days_left is None:
            groups["no_expiry"].append(d)
        elif days_left < 0:
            groups["expired"].append(d)
        elif days_left == 0:
            groups["today"].append(d)
        elif days_left == 1:
            groups["tomorrow"].append(d)
        elif days_left <= 7:
            groups["this_week"].append(d)
    return groups


def grocery_with_days(row, today=None):
    """Attach days_left to a grocery row dict (None when no expiry date)."""
    d = dict(row)
    today = _london_date(today) or london_today()
    exp = d.get("expiry_date")
    if exp:
        try:
            d["days_left"] = (
                datetime.strptime(exp, "%Y-%m-%d").date() - today).days
        except ValueError:
            d["days_left"] = None
    else:
        d["days_left"] = None
    return d


# ------------------------------------------------------------------ input

def grocery_from_input(data, get):
    """Build a batch dict from form data or a JSON dict.

    Accepts the new shape (product_id / product_name, shop_id / shop,
    qty_bought, price_per_unit) and the legacy shape FRIDAY still
    posts (name, quantity, store, price) — both resolve to the same
    batch. status is never an input: it is computed from the events.
    """
    storage = str(get(data, "storage") or "").strip().lower() or None
    if storage and storage not in config.GROCERY_STORAGE:
        storage = "other"
    unit = str(get(data, "unit") or "").strip() or None
    if unit and unit not in config.UNITS:
        unit = "other"
    expiry = valid_date(get(data, "expiry_date"))
    return {
        "product_id": as_int(get(data, "product_id")),
        "product_name": str(get(data, "product_name")
                            or get(data, "name") or "").strip() or None,
        "brand": str(get(data, "brand") or "").strip() or None,
        "category_id": as_int(get(data, "category_id")),
        "shop_id": as_int(get(data, "shop_id")),
        "shop_name": str(get(data, "shop_name")
                         or get(data, "store") or "").strip() or None,
        "qty_bought": num(get(data, "qty_bought")
                          if get(data, "qty_bought") is not None
                          else get(data, "quantity")),
        "unit": unit,
        "price_per_unit": num(get(data, "price_per_unit")
                              if get(data, "price_per_unit") is not None
                              else get(data, "price")),
        "pack_date": valid_date(get(data, "pack_date")),
        "expiry_date": expiry,
        "storage": storage,
        "purchase_id": as_int(get(data, "purchase_id")),
        "notes": str(get(data, "notes") or "").strip() or None,
    }


def product_from_input(data, get):
    """Build a product dict from form data or a JSON dict."""
    return {
        "name": str(get(data, "name") or "").strip() or None,
        "brand": str(get(data, "brand") or "").strip() or None,
        "category_id": as_int(get(data, "category_id")),
        "food_id": as_int(get(data, "food_id")),
        "barcode": str(get(data, "barcode") or "").strip() or None,
        "default_unit": str(get(data, "default_unit") or "").strip()
        or None,
        "pack_contents_qty": num(get(data, "pack_contents_qty")),
        "pack_contents_unit": str(get(data, "pack_contents_unit")
                                  or "").strip() or None,
        "notes": str(get(data, "notes") or "").strip() or None,
    }


# ------------------------------------------------------------------ shops

def resolve_shop(db, text):
    """Resolve free text (a merchant, a receipt spelling, a shop name)
    to a shop, through shop_aliases then shop names (audit C2/B18):
    exact alias (case-insensitive), then case-insensitive contains
    on aliases, then exact shop name, then contains on shop names.
    Returns (shop_id, match, suggestion): match is 'alias_exact',
    'alias_contains', 'name_exact', 'name_contains', or None when
    nothing matched — suggestion is the nearest shop name offered
    for needs_review, or None. Never creates a shop."""
    if not text:
        return None, None, None
    text = str(text).strip()
    row = db.execute(
        "SELECT shop_id FROM shop_aliases WHERE alias = ? COLLATE NOCASE",
        (text,)).fetchone()
    if row:
        return row["shop_id"], "alias_exact", None
    row = db.execute(
        "SELECT shop_id, alias FROM shop_aliases WHERE alias LIKE ? "
        "ESCAPE '\\' OR ? LIKE '%' || alias || '%' "
        "ORDER BY length(alias) DESC LIMIT 1",
        (f"%{text}%", text)).fetchone()
    if row:
        return row["shop_id"], "alias_contains", None
    row = db.execute(
        "SELECT id FROM shops WHERE name = ? COLLATE NOCASE",
        (text,)).fetchone()
    if row:
        return row["id"], "name_exact", None
    row = db.execute(
        "SELECT id, name FROM shops WHERE name LIKE ? "
        "ORDER BY length(name) LIMIT 1", (f"%{text}%",)).fetchone()
    if row:
        return row["id"], "name_contains", None
    # Nearest shop offered for needs_review (B18).
    near = db.execute(
        "SELECT name FROM shops WHERE name LIKE ? ORDER BY name LIMIT 1",
        (f"%{text[:4]}%",)).fetchone()
    return None, None, near["name"] if near else None


def get_or_create_shop(db, name, kind=None):
    """Create-via-match for shops (audit B18): an exact
    (case-insensitive) name match reuses the shop; anything else
    creates it — but only when the caller asked for creation (the
    API route decides; this helper always creates on no exact
    match). Returns (shop_id, created, suggestion)."""
    if not name:
        return None, False, None
    shop_id, match, suggestion = resolve_shop(db, name)
    if match in ("alias_exact", "name_exact"):
        return shop_id, False, None
    if match in ("alias_contains", "name_contains"):
        return shop_id, False, suggestion
    cur = db.execute(
        "INSERT INTO shops (name, kind) VALUES (?, ?)",
        (name.strip(), kind))
    return cur.lastrowid, True, None


def add_shop_alias(db, shop_id, alias):
    """Record a receipt spelling for a shop (audit C2)."""
    alias = (alias or "").strip()
    if not alias:
        raise ValueError(copy.ERR_NAME_REQUIRED)
    shop = db.execute("SELECT 1 FROM shops WHERE id = ?",
                      (shop_id,)).fetchone()
    if shop is None:
        raise ValueError(copy.ERR_SHOP_NOT_FOUND)
    cur = db.execute(
        "INSERT OR IGNORE INTO shop_aliases (shop_id, alias) "
        "VALUES (?, ?)", (shop_id, alias))
    db.commit()
    row = db.execute("SELECT * FROM shop_aliases WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    if row is None:
        row = db.execute(
            "SELECT * FROM shop_aliases WHERE shop_id = ? AND alias = ?",
            (shop_id, alias)).fetchone()
    return dict(row)


def shop_dict(db, row):
    """A shop row with its aliases and usage counts attached."""
    d = dict(row)
    d["aliases"] = [r["alias"] for r in db.execute(
        "SELECT alias FROM shop_aliases WHERE shop_id = ? ORDER BY alias",
        (d["id"],)).fetchall()]
    d["transactions"] = db.execute(
        "SELECT COUNT(*) c FROM transactions WHERE shop_id = ?",
        (d["id"],)).fetchone()["c"]
    d["batches"] = db.execute(
        "SELECT COUNT(*) c FROM grocery_batches WHERE shop_id = ?",
        (d["id"],)).fetchone()["c"]
    return d


def delete_shop(db, shop_id):
    """Delete a shop only when nothing references it (audit B14 for
    shops); otherwise raise. Retire (is_active=0) is the way to stop
    using one — the row stays so history keeps working."""
    row = db.execute("SELECT * FROM shops WHERE id = ?", (shop_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_SHOP_NOT_FOUND)
    refs = db.execute(
        "SELECT COUNT(*) c FROM transactions WHERE shop_id = ?",
        (shop_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM grocery_batches WHERE shop_id = ?",
        (shop_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM products WHERE id IN "
        "(SELECT product_id FROM product_barcodes WHERE shop_id = ?)",
        (shop_id,)).fetchone()["c"]
    if refs:
        raise ValueError(copy.ERR_SHOP_REFERENCED)
    db.execute("DELETE FROM shop_aliases WHERE shop_id = ?", (shop_id,))
    db.execute("DELETE FROM shops WHERE id = ?", (shop_id,))
    db.commit()


# ------------------------------------------------------------------ categories

def category_dict(db, row):
    """A category row with its usage counts attached."""
    d = dict(row)
    kind = d["kind"]
    if kind == "transaction":
        d["used_by"] = db.execute(
            "SELECT COUNT(*) c FROM transactions WHERE category_id = ?",
            (d["id"],)).fetchone()["c"]
    elif kind == "grocery":
        d["used_by"] = db.execute(
            "SELECT COUNT(*) c FROM products WHERE category_id = ?",
            (d["id"],)).fetchone()["c"]
    else:
        d["used_by"] = db.execute(
            "SELECT COUNT(*) c FROM foods WHERE category_id = ?",
            (d["id"],)).fetchone()["c"]
    d["used_by"] += db.execute(
        "SELECT COUNT(*) c FROM budget_categories WHERE category_id = ?",
        (d["id"],)).fetchone()["c"]
    return d


def delete_category(db, category_id):
    """No hard delete while anything references the row (audit B14):
    retire via is_active=0 instead — pickers hide retired rows, but
    history keeps working because the links stay."""
    row = db.execute("SELECT * FROM categories WHERE id = ?",
                     (category_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_CATEGORY_NOT_FOUND)
    refs = db.execute(
        "SELECT COUNT(*) c FROM transactions WHERE category_id = ?",
        (category_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM products WHERE category_id = ?",
        (category_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM foods WHERE category_id = ?",
        (category_id,)).fetchone()["c"]
    refs += db.execute(
        "SELECT COUNT(*) c FROM budget_categories WHERE category_id = ?",
        (category_id,)).fetchone()["c"]
    if refs:
        raise ValueError(copy.ERR_CATEGORY_REFERENCED)
    db.execute("DELETE FROM categories WHERE id = ?", (category_id,))
    db.commit()


def retire_category(db, category_id):
    """Retire a category (is_active=0) — the safe delete."""
    row = db.execute("SELECT * FROM categories WHERE id = ?",
                     (category_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_CATEGORY_NOT_FOUND)
    db.execute("UPDATE categories SET is_active = 0 WHERE id = ?",
               (category_id,))
    db.commit()
    return dict(db.execute("SELECT * FROM categories WHERE id = ?",
                           (category_id,)).fetchone())


# ------------------------------------------------------------------ products

def find_products(db, query, limit=10):
    """Search products by name: exact (case-insensitive) first, then
    contains. Returns a list of product dicts, exact matches first."""
    query = (query or "").strip()
    if not query:
        return []
    exact = db.execute(
        "SELECT * FROM products WHERE name = ? COLLATE NOCASE",
        (query,)).fetchall()
    rest = db.execute(
        "SELECT * FROM products WHERE name LIKE ? "
        "AND name != ? COLLATE NOCASE ORDER BY name LIMIT ?",
        (f"%{query}%", query, limit)).fetchall()
    return [dict(r) for r in exact] + [dict(r) for r in rest]


def find_product_by_barcode(db, barcode):
    """A barcode -> product: the product's own barcode first, then
    product_barcodes (audit D7: products before foods)."""
    barcode = (barcode or "").strip()
    if not barcode:
        return None
    row = db.execute("SELECT * FROM products WHERE barcode = ?",
                     (barcode,)).fetchone()
    if row:
        return dict(row)
    row = db.execute(
        "SELECT p.* FROM product_barcodes pb "
        "JOIN products p ON p.id = pb.product_id "
        "WHERE pb.barcode = ? LIMIT 1", (barcode,)).fetchone()
    return dict(row) if row else None


def create_product(db, data):
    """Search-then-create (audit B7/B23): an exact name match reuses
    the product (no duplicate); otherwise a new product row is
    created. Returns (product_dict, created, candidates) where
    candidates are the contains-matches offered so the caller can
    merge if it was a near-duplicate. Raises ValueError on bad input.
    """
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError(copy.ERR_NAME_REQUIRED)
    exact = db.execute(
        "SELECT * FROM products WHERE name = ? COLLATE NOCASE",
        (name,)).fetchone()
    if exact:
        return dict(exact), False, []
    category_id = data.get("category_id")
    if category_id is not None:
        cat = db.execute(
            "SELECT kind FROM categories WHERE id = ?",
            (category_id,)).fetchone()
        if cat is None:
            raise ValueError(copy.ERR_CATEGORY_NOT_FOUND)
        if cat["kind"] != "grocery":
            raise ValueError(copy.ERR_CATEGORY_WRONG_KIND.format(
                kind="grocery"))
    food_id = data.get("food_id")
    if food_id is not None and db.execute(
            "SELECT 1 FROM foods WHERE id = ?", (food_id,)).fetchone() \
            is None:
        raise ValueError(copy.ERR_FOOD_NOT_FOUND)
    barcode = (data.get("barcode") or "").strip() or None
    cur = db.execute(
        "INSERT INTO products (name, brand, category_id, food_id, "
        "barcode, default_unit, pack_contents_qty, pack_contents_unit, "
        "notes) VALUES (?,?,?,?,?,?,?,?,?)",
        (name, (data.get("brand") or "").strip() or None, category_id,
         food_id, barcode,
         (data.get("default_unit") or "").strip() or None,
         num(data.get("pack_contents_qty")),
         (data.get("pack_contents_unit") or "").strip() or None,
         (data.get("notes") or "").strip() or None))
    db.commit()
    row = db.execute("SELECT * FROM products WHERE id = ?",
                     (cur.lastrowid,)).fetchone()
    candidates = [dict(r) for r in db.execute(
        "SELECT * FROM products WHERE name LIKE ? AND id != ? "
        "ORDER BY name LIMIT 5", (f"%{name}%", cur.lastrowid)).fetchall()]
    return dict(row), True, candidates


def product_dict(db, row):
    """A product row with its batches' stock, price history and usual
    shop attached (usual shop = most frequent shop among its
    batches, computed — audit O9, no stored default)."""
    d = dict(row)
    batches = [batch_stock(db, b["id"]) for b in db.execute(
        "SELECT id FROM grocery_batches WHERE product_id = ? "
        "ORDER BY expiry_date IS NULL, expiry_date, id",
        (d["id"],)).fetchall()]
    d["batches"] = [b for b in batches if b]
    d["in_stock_packs"] = round(
        sum(b["qty_remaining"] for b in d["batches"]), 4)
    if d.get("pack_contents_qty"):
        d["in_stock_contents"] = round(
            sum(b["contents_remaining"] or 0 for b in d["batches"]), 4)
    else:
        d["in_stock_contents"] = None
    d["nearest_expiry"] = next(
        (b["expiry_date"] for b in d["batches"]
         if b["expiry_date"] and b["qty_remaining"] > 0), None)
    prices = [b for b in d["batches"] if b.get("price_per_unit") is not None]
    d["price_history"] = [{
        "batch_id": b["id"], "price_per_unit": b["price_per_unit"],
        "shop": b["shop_name"], "date": b["created_at"][:10]
        if b.get("created_at") else None,
    } for b in prices]
    shop = db.execute(
        "SELECT s.name, COUNT(*) c FROM grocery_batches b "
        "JOIN shops s ON s.id = b.shop_id WHERE b.product_id = ? "
        "GROUP BY b.shop_id ORDER BY c DESC LIMIT 1",
        (d["id"],)).fetchone()
    d["usual_shop"] = shop["name"] if shop else None
    d["barcodes"] = [r["barcode"] for r in db.execute(
        "SELECT barcode FROM product_barcodes WHERE product_id = ?",
        (d["id"],)).fetchall()]
    return d


def merge_products(db, keep_id, drop_id):
    """Merge two products (audit B7/B23): re-point the dropped
    product's batches, barcodes and recipe ingredients at the
    surviving product, copy its food link when the survivor has
    none, then delete the duplicate. Returns the survivor dict."""
    keep = db.execute("SELECT * FROM products WHERE id = ?",
                      (keep_id,)).fetchone()
    drop = db.execute("SELECT * FROM products WHERE id = ?",
                      (drop_id,)).fetchone()
    if keep is None or drop is None:
        raise LookupError(copy.ERR_PRODUCT_NOT_FOUND)
    if keep_id == drop_id:
        raise ValueError("cannot merge a product into itself")
    db.execute("UPDATE grocery_batches SET product_id = ? "
               "WHERE product_id = ?", (keep_id, drop_id))
    db.execute("UPDATE recipe_ingredients SET product_id = ? "
               "WHERE product_id = ?", (keep_id, drop_id))
    for r in db.execute(
            "SELECT barcode, shop_id FROM product_barcodes "
            "WHERE product_id = ?", (drop_id,)).fetchall():
        db.execute(
            "INSERT OR IGNORE INTO product_barcodes "
            "(product_id, barcode, shop_id) VALUES (?,?,?)",
            (keep_id, r["barcode"], r["shop_id"]))
    if drop["barcode"] and not keep["barcode"]:
        db.execute("UPDATE products SET barcode = ? WHERE id = ?",
                   (drop["barcode"], keep_id))
    if drop["food_id"] and not keep["food_id"]:
        db.execute("UPDATE products SET food_id = ? WHERE id = ?",
                   (drop["food_id"], keep_id))
    db.execute("DELETE FROM product_barcodes WHERE product_id = ?",
               (drop_id,))
    db.execute("DELETE FROM products WHERE id = ?", (drop_id,))
    db.commit()
    row = db.execute("SELECT * FROM products WHERE id = ?",
                     (keep_id,)).fetchone()
    return product_dict(db, row)


# ------------------------------------------------------------------ batches

def create_batch(db, data, today=None):
    """Create a batch for a product (resolving the product by id, or
    by name via search-then-create). Warns — does not block — when
    the expiry date is in the past (audit B22: short-dated bargains
    are real). Returns (batch_dict, warning_or_None, product_info).
    """
    today = _london_date(today) or london_today()
    product_id = data.get("product_id")
    product = None
    created_product = False
    if product_id is not None:
        row = db.execute("SELECT * FROM products WHERE id = ?",
                         (product_id,)).fetchone()
        if row is None:
            raise LookupError(copy.ERR_PRODUCT_NOT_FOUND)
        product = dict(row)
    else:
        name = data.get("product_name")
        if not name:
            raise ValueError(copy.ERR_NAME_REQUIRED)
        product, created_product, _cands = create_product(db, {
            "name": name, "brand": data.get("brand"),
            "category_id": data.get("category_id")})
    shop_id = data.get("shop_id")
    if shop_id is None and data.get("shop_name"):
        shop_id, _m, _s = resolve_shop(db, data["shop_name"])
        if shop_id is None:
            shop_id, _created, _s = get_or_create_shop(
                db, data["shop_name"])
    if shop_id is not None and db.execute(
            "SELECT 1 FROM shops WHERE id = ?", (shop_id,)).fetchone() \
            is None:
        raise ValueError(copy.ERR_SHOP_NOT_FOUND)
    qty = data.get("qty_bought")
    if qty is None or float(qty) <= 0:
        raise ValueError(copy.ERR_BATCH_QTY)
    unit = data.get("unit") or product.get("default_unit") or "pack"
    if unit not in config.UNITS:
        unit = "other"
    purchase_id = data.get("purchase_id")
    if purchase_id is not None and db.execute(
            "SELECT 1 FROM transactions WHERE id = ?",
            (purchase_id,)).fetchone() is None:
        raise ValueError(copy.ERR_LINKED_PURCHASE_NOT_FOUND_API)
    warning = None
    expiry = data.get("expiry_date")
    if expiry:
        try:
            exp_date = datetime.strptime(expiry, "%Y-%m-%d").date()
            if exp_date < today:
                warning = ("This expiry date is in the past — is that "
                           "right? Short-dated bargains are real, so "
                           "this is a warning, not a block.")
        except ValueError:
            pass
    cur = db.execute(
        "INSERT INTO grocery_batches (product_id, shop_id, purchase_id, "
        "qty_bought, unit, price_per_unit, pack_date, expiry_date, "
        "storage, notes) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (product["id"], shop_id, purchase_id, float(qty), unit,
         num(data.get("price_per_unit")), data.get("pack_date"), expiry,
         data.get("storage"), data.get("notes")))
    db.commit()
    batch = batch_stock(db, cur.lastrowid, today=today)
    return batch, warning, {"product": product,
                            "created_product": created_product}


def add_event(db, batch_id, event_type, qty, unit, reason_id=None,
              reason_note=None, calorie_entry_id=None, event_date=None,
              created_by="Wenura", confirm_expired=False, today=None):
    """Write one stock event. Validates: the unit must be the batch
    unit or the contents unit (audit B5/B16); qty must be positive
    and no more than what is left (a plain error, not a silent
    clamp); an expired/wasted event needs a reason (expired defaults
    to "Past expiry date"); using a batch that already expired needs
    an explicit confirm (audit B9). Returns (event_dict, batch_dict)
    — the batch dict carries the resulting remaining, so the caller
    can show it ("13 eggs left"). 'adjusted' events are log-only:
    they do not move the computed remaining (the view excludes them).
    """
    today = _london_date(today) or london_today()
    if event_type not in EVENT_TYPES:
        raise ValueError(copy.ERR_EVENT_TYPE)
    stock = batch_stock(db, batch_id, today=today)
    if stock is None:
        raise LookupError(copy.ERR_BATCH_NOT_FOUND)
    qty = num(qty)
    if qty is None or qty <= 0:
        raise ValueError(copy.ERR_BATCH_QTY)
    if event_type in ("expired", "wasted") and reason_id is None:
        row = db.execute(
            "SELECT id FROM waste_reasons WHERE label = ? "
            "AND is_active = 1", ("Past expiry date",)).fetchone()
        reason_id = row["id"] if row else None
    if reason_id is not None and db.execute(
            "SELECT 1 FROM waste_reasons WHERE id = ?",
            (reason_id,)).fetchone() is None:
        raise ValueError(copy.ERR_WASTE_REASON_NOT_FOUND)
    if calorie_entry_id is not None and db.execute(
            "SELECT 1 FROM calorie_entries WHERE id = ?",
            (calorie_entry_id,)).fetchone() is None:
        raise ValueError(copy.ERR_ENTRY_NOT_FOUND_API)
    batch_unit = stock["unit"]
    contents_unit = stock.get("contents_unit")
    if event_type != "adjusted":
        if unit == batch_unit:
            remaining_in_unit = stock["qty_remaining"]
        elif contents_unit and unit == contents_unit:
            remaining_in_unit = stock["contents_remaining"]
        else:
            raise ValueError(copy.ERR_BATCH_UNIT)
        if qty > remaining_in_unit + 1e-9:
            raise ValueError(copy.ERR_BATCH_USE_TOO_MUCH)
    if event_type == "used" and stock["status"] == "expired" \
            and not confirm_expired:
        exp = stock.get("expiry_date") or "?"
        raise ValueError(copy.ERR_BATCH_EXPIRED_USE.format(date=exp))
    event_date = event_date or today.strftime("%Y-%m-%d")
    cur = db.execute(
        "INSERT INTO grocery_events (batch_id, event_type, qty, unit, "
        "reason_id, reason_note, calorie_entry_id, event_date, "
        "created_by) VALUES (?,?,?,?,?,?,?,?,?)",
        (batch_id, event_type, qty, unit, reason_id,
         (reason_note or "").strip() or None, calorie_entry_id,
         event_date, created_by))
    db.commit()
    event = dict(db.execute(
        "SELECT * FROM grocery_events WHERE id = ?",
        (cur.lastrowid,)).fetchone())
    return event, batch_stock(db, batch_id, today=today)


def use_some(db, batch_id, qty, unit=None, **kwargs):
    """"Use some": defaults to the contents unit when the product has
    pack contents (eggs -> eggs, rice -> g — audit B5/B16)."""
    stock = batch_stock(db, batch_id)
    if stock is None:
        raise LookupError(copy.ERR_BATCH_NOT_FOUND)
    if unit is None:
        unit = stock.get("contents_unit") or stock["unit"]
    return add_event(db, batch_id, "used", qty, unit, **kwargs)


def mark_all_used(db, batch_id, **kwargs):
    """"Mark all used": one event for everything left, in the batch
    unit."""
    stock = batch_stock(db, batch_id)
    if stock is None:
        raise LookupError(copy.ERR_BATCH_NOT_FOUND)
    remaining = stock["qty_remaining"]
    if remaining <= 0:
        return None, stock
    return add_event(db, batch_id, "used", remaining, stock["unit"],
                     **kwargs)


def throw_away(db, batch_id, reason_id=None, reason_note=None, **kwargs):
    """Expired / throw away: one event for everything left, with a
    waste reason (audit §7)."""
    stock = batch_stock(db, batch_id)
    if stock is None:
        raise LookupError(copy.ERR_BATCH_NOT_FOUND)
    remaining = stock["qty_remaining"]
    if remaining <= 0:
        return None, stock
    return add_event(db, batch_id, "wasted", remaining, stock["unit"],
                     reason_id=reason_id, reason_note=reason_note,
                     **kwargs)


# ------------------------------------------------------------------ waste

def waste_summary(db, year_month=None):
    """Waste for one calendar month: expired + wasted events, valued
    at the batch's price_per_unit (converted to the batch unit).
    A missing price never silently reads as £0 (audit B17): the
    value is shown as "£X + N items with no price"."""
    if year_month is None:
        year_month = datetime.now(LONDON).strftime("%Y-%m")
    rows = db.execute(
        "SELECT e.qty, e.unit, b.unit AS batch_unit, b.price_per_unit, "
        "p.pack_contents_qty, p.pack_contents_unit "
        "FROM grocery_events e JOIN grocery_batches b "
        "ON b.id = e.batch_id LEFT JOIN products p "
        "ON p.id = b.product_id "
        "WHERE e.event_type IN ('expired', 'wasted') "
        "AND substr(e.event_date,1,7) = ?",
        (year_month,)).fetchall()
    value = 0.0
    no_price = 0
    count = 0
    for r in rows:
        count += 1
        qty_in_batch = None
        if r["unit"] == r["batch_unit"]:
            qty_in_batch = r["qty"]
        elif r["pack_contents_qty"] and r["unit"] == r["pack_contents_unit"]:
            qty_in_batch = r["qty"] / r["pack_contents_qty"]
        if qty_in_batch is None or r["price_per_unit"] is None:
            no_price += 1
        else:
            value += qty_in_batch * r["price_per_unit"]
    value = round(value, 2)
    display = f"£{value:.2f}"
    if no_price:
        display += f" + {no_price} item{'s' if no_price != 1 else ''} " \
                   "with no price"
    return {"month": year_month, "events": count, "value": value,
            "no_price_count": no_price, "display": display}


# ------------------------------------------------------------------ counts

def grocery_counts(db):
    """Per-shop and per-category counts for the Groceries tab: how
    many products, how many batches in stock, nearest expiry."""
    cats = []
    for r in db.execute(
            "SELECT c.*, COUNT(DISTINCT p.id) AS products FROM categories c "
            "LEFT JOIN products p ON p.category_id = c.id "
            "WHERE c.kind = 'grocery' AND c.is_active = 1 "
            "GROUP BY c.id ORDER BY c.name").fetchall():
        d = dict(r)
        d["in_stock"] = db.execute(
            "SELECT COUNT(*) c FROM grocery_batches b "
            "JOIN grocery_batch_stock s ON s.batch_id = b.id "
            "JOIN products p ON p.id = b.product_id "
            "WHERE p.category_id = ? AND s.qty_remaining > 0",
            (d["id"],)).fetchone()["c"]
        d["nearest_expiry"] = db.execute(
            "SELECT MIN(b.expiry_date) e FROM grocery_batches b "
            "JOIN grocery_batch_stock s ON s.batch_id = b.id "
            "JOIN products p ON p.id = b.product_id "
            "WHERE p.category_id = ? AND s.qty_remaining > 0 "
            "AND b.expiry_date IS NOT NULL",
            (d["id"],)).fetchone()["e"]
        cats.append(d)
    shops = []
    for r in db.execute(
            "SELECT s.*, COUNT(DISTINCT b.id) AS batches FROM shops s "
            "LEFT JOIN grocery_batches b ON b.shop_id = s.id "
            "WHERE s.is_active = 1 GROUP BY s.id ORDER BY s.name").fetchall():
        d = dict(r)
        d["in_stock"] = db.execute(
            "SELECT COUNT(*) c FROM grocery_batches b "
            "JOIN grocery_batch_stock s ON s.batch_id = b.id "
            "WHERE b.shop_id = ? AND s.qty_remaining > 0",
            (d["id"],)).fetchone()["c"]
        shops.append(d)
    return {"categories": cats, "shops": shops}


def product_batches_grouped(db, product_id):
    """One product's batches grouped by (product, expiry) — same
    expiry, one group with the combined remaining, individual
    batches expandable underneath (audit B8: never merge)."""
    batches = [batch_stock(db, b["id"]) for b in db.execute(
        "SELECT id FROM grocery_batches WHERE product_id = ? "
        "ORDER BY expiry_date IS NULL, expiry_date, id",
        (product_id,)).fetchall()]
    groups = {}
    order = []
    for b in batches:
        key = b["expiry_date"]
        if key not in groups:
            groups[key] = {"expiry_date": key, "batches": [],
                           "qty_remaining": 0.0, "qty_bought": 0.0}
            order.append(key)
        groups[key]["batches"].append(b)
        groups[key]["qty_remaining"] = round(
            groups[key]["qty_remaining"] + b["qty_remaining"], 4)
        groups[key]["qty_bought"] = round(
            groups[key]["qty_bought"] + b["qty_bought"], 4)
    return [groups[k] for k in order]


# ------------------------------------------------------------------ auto-expire

def auto_expire(db, today=None, created_by="auto-expire"):
    """The nightly auto-expire run (design §13, audit B9): every
    batch whose expiry date is before today (London) gets one
    `expired` event for whatever is left — the remaining amount is
    computed from the events at run time, so a half-used batch only
    expires what's left. Batches with no expiry date, or nothing
    left, are never touched. Money is never touched. Returns the
    list of batches expired (batch id, product, qty, unit)."""
    today = _london_date(today) or london_today()
    expired = []
    rows = db.execute(
        "SELECT b.id FROM grocery_batches b "
        "JOIN grocery_batch_stock s ON s.batch_id = b.id "
        "WHERE b.expiry_date IS NOT NULL AND b.expiry_date < ? "
        "AND s.qty_remaining > 0 ORDER BY b.expiry_date",
        (today.strftime("%Y-%m-%d"),)).fetchall()
    for r in rows:
        stock = batch_stock(db, r["id"], today=today)
        if stock is None or stock["qty_remaining"] <= 0:
            continue
        # Skip batches already recorded expired for the remainder
        # (an expired event covering what's left already exists).
        event, _after = add_event(
            db, r["id"], "expired", stock["qty_remaining"],
            stock["unit"], event_date=today.strftime("%Y-%m-%d"),
            created_by=created_by)
        expired.append({"batch_id": r["id"],
                        "product": stock.get("product_name"),
                        "qty": stock["qty_remaining"],
                        "unit": stock["unit"],
                        "event_id": event["id"]})
    return expired
