#!/usr/bin/env python3
"""Import CoFID (McCance & Widdowson's Composition of Foods
Integrated Dataset) into the dashboard's local lookup table.

CoFID is the UK's official nutrient database: ~2,898 foods, 185
nutrients, last updated 2021, Open Government Licence, no account,
no key, NO API — a free Excel download from gov.uk:

  Publication page (human-readable):
    https://www.gov.uk/government/publications/composition-of-foods-integrated-dataset-cofid
  Direct Excel download (verified 1 Dec 2026 — HTTP 200, 4.42 MB,
  content-type application/vnd.openxmlformats-officedocument.
  spreadsheetml.sheet, Last-Modified 18 Mar 2021):
    https://assets.publishing.service.gov.uk/media/60538b91e90e07527df82ae4/McCance_Widdowsons_Composition_of_Foods_Integrated_Dataset_2021..xlsx
  (the double "..xlsx" in the filename is genuine — it is in the
  government's own content-disposition header.)

What this does:
- downloads the Excel (unless --xlsx points at a local copy),
- reads the "1.3 Proximates" sheet (energy, protein, fat, carbs,
  sugars, saturated fat, fibre) and the "1.4 Inorganics" sheet
  (sodium), joined on Food Code — all values per 100g,
- writes them into a `cofid_foods` table in the dashboard DB
  (code, name, group, energy_kcal, protein_g, carbs_g, sugars_g,
  fat_g, saturated_fat_g, fibre_g, sodium_mg). CoFID publishes
  sodium, not salt — salt is computed from sodium (x 0.0025) on
  display, never stored (audit R3).

Idempotent: re-running upserts by food code (INSERT ... ON
CONFLICT(code) DO UPDATE), so a second run changes nothing unless
the file changed. Offline afterwards: the foods service searches
cofid_foods locally; no network is needed at lookup time.

RUN THIS BY HAND, ONCE, AFTER DEPLOY (or locally against a copy of
the DB file) — it must NOT run during container build/deploy:
it downloads a 4.4 MB file and takes ~10 s, and the lookup table is
reference data, not app state.

    python scripts/import_cofid.py --db /data/dashboard.db
    python scripts/import_cofid.py --xlsx ./CoFID_2021.xlsx --db ./dashboard.db
    python scripts/import_cofid.py --dry-run   # parse + count, no writes

Value conventions (from the CoFID user guide):
- 'Tr' (trace) -> 0.0: present in a negligible amount, not unknown.
- 'N' (no reliable information) -> NULL: unknown stays unknown,
  never 0 for unknown (audit B2/B12).
- blank -> NULL.
- Fibre is AOAC fibre when present, else NSP (Englyst fibre).
"""
import argparse
import os
import sqlite3
import sys
import tempfile

import requests
import openpyxl

COFID_PAGE_URL = ("https://www.gov.uk/government/publications/"
                  "composition-of-foods-integrated-dataset-cofid")
COFID_XLSX_URL = ("https://assets.publishing.service.gov.uk/media/"
                  "60538b91e90e07527df82ae4/McCance_Widdowsons_"
                  "Composition_of_Foods_Integrated_Dataset_2021..xlsx")
COFID_VERSION = "2021"

# Sheet names in the 2021 workbook. Each has three header rows
# (long name / code / short name); data starts on row 4.
PROXIMATES_SHEET = "1.3 Proximates"
INORGANICS_SHEET = "1.4 Inorganics"

# 1-based column indexes in the Proximates sheet.
COL_CODE = 1
COL_NAME = 2
COL_GROUP = 4
COL_PROTEIN = 10
COL_FAT = 11
COL_CARBS = 12
COL_KCAL = 13
COL_SUGARS = 17
COL_NSP = 25
COL_AOAC_FIBRE = 26
COL_SAT_FAT_FOOD = 28
# 1-based column index of Sodium (mg) in the Inorganics sheet.
COL_SODIUM = 8

USER_AGENT = "Dashboard/1.0 (personal food dashboard; CoFID import)"


def _parse_value(raw):
    """One CoFID cell -> float or None. 'Tr' is 0.0 (trace, not
    unknown); 'N' and blank are None (unknown, never 0)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if text in ("", "N", "n"):
        return None
    if text in ("Tr", "tr"):
        return 0.0
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def _parse_workbook(path):
    """Read the two sheets -> {code: row dict}. Rows without a food
    code or name are skipped."""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if PROXIMATES_SHEET not in wb.sheetnames:
        raise ValueError(
            f"sheet {PROXIMATES_SHEET!r} not in workbook "
            f"(sheets: {wb.sheetnames})")
    if INORGANICS_SHEET not in wb.sheetnames:
        raise ValueError(
            f"sheet {INORGANICS_SHEET!r} not in workbook")
    foods = {}
    ws = wb[PROXIMATES_SHEET]
    for row in ws.iter_rows(min_row=4, values_only=True):
        code = str(row[COL_CODE - 1]).strip() if row[COL_CODE - 1] else None
        name = str(row[COL_NAME - 1]).strip() if row[COL_NAME - 1] else None
        if not code or not name:
            continue
        fibre = _parse_value(row[COL_AOAC_FIBRE - 1])
        if fibre is None:
            fibre = _parse_value(row[COL_NSP - 1])
        foods[code] = {
            "code": code,
            "name": name,
            "group": str(row[COL_GROUP - 1]).strip()
            if row[COL_GROUP - 1] else None,
            "energy_kcal": _parse_value(row[COL_KCAL - 1]),
            "protein_g": _parse_value(row[COL_PROTEIN - 1]),
            "carbs_g": _parse_value(row[COL_CARBS - 1]),
            "sugars_g": _parse_value(row[COL_SUGARS - 1]),
            "fat_g": _parse_value(row[COL_FAT - 1]),
            "saturated_fat_g": _parse_value(row[COL_SAT_FAT_FOOD - 1]),
            "fibre_g": fibre,
            "sodium_mg": None,
        }
    ws = wb[INORGANICS_SHEET]
    n_sodium = 0
    for row in ws.iter_rows(min_row=4, values_only=True):
        code = str(row[COL_CODE - 1]).strip() if row[COL_CODE - 1] else None
        if not code or code not in foods:
            continue
        sodium = _parse_value(row[COL_SODIUM - 1])
        if sodium is not None:
            foods[code]["sodium_mg"] = sodium
            n_sodium += 1
    wb.close()
    return foods, n_sodium


def _ensure_table(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS cofid_foods ("
        " code TEXT PRIMARY KEY, name TEXT NOT NULL, "
        " group_code TEXT, energy_kcal REAL, protein_g REAL, "
        " carbs_g REAL, sugars_g REAL, fat_g REAL, "
        " saturated_fat_g REAL, fibre_g REAL, sodium_mg REAL, "
        " source_version TEXT NOT NULL DEFAULT '2021', "
        " imported_at TEXT NOT NULL DEFAULT (datetime('now')))")


def import_cofid(db_path, xlsx_path=None, url=COFID_XLSX_URL,
                 dry_run=False):
    """Download (unless xlsx_path is given), parse and import.
    Returns {"foods": N, "with_sodium": M, "written": K}."""
    tmp = None
    if xlsx_path is None:
        fd, tmp = tempfile.mkstemp(suffix=".xlsx")
        os.close(fd)
        resp = requests.get(url, headers={"User-Agent": USER_AGENT},
                            timeout=120)
        resp.raise_for_status()
        with open(tmp, "wb") as f:
            f.write(resp.content)
        xlsx_path = tmp
    try:
        foods, n_sodium = _parse_workbook(xlsx_path)
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    written = 0
    if not dry_run:
        conn = sqlite3.connect(db_path)
        try:
            _ensure_table(conn)
            for row in foods.values():
                conn.execute(
                    "INSERT INTO cofid_foods (code, name, group_code, "
                    "energy_kcal, protein_g, carbs_g, sugars_g, fat_g, "
                    "saturated_fat_g, fibre_g, sodium_mg, source_version) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(code) DO UPDATE SET name=excluded.name, "
                    "group_code=excluded.group_code, "
                    "energy_kcal=excluded.energy_kcal, "
                    "protein_g=excluded.protein_g, "
                    "carbs_g=excluded.carbs_g, "
                    "sugars_g=excluded.sugars_g, fat_g=excluded.fat_g, "
                    "saturated_fat_g=excluded.saturated_fat_g, "
                    "fibre_g=excluded.fibre_g, "
                    "sodium_mg=excluded.sodium_mg, "
                    "source_version=excluded.source_version, "
                    "imported_at=datetime('now')",
                    (row["code"], row["name"], row["group"],
                     row["energy_kcal"], row["protein_g"], row["carbs_g"],
                     row["sugars_g"], row["fat_g"],
                     row["saturated_fat_g"], row["fibre_g"],
                     row["sodium_mg"], COFID_VERSION))
                written += 1
            conn.commit()
        finally:
            conn.close()
    return {"foods": len(foods), "with_sodium": n_sodium,
            "written": written}


def main():
    ap = argparse.ArgumentParser(
        description="Import CoFID 2021 into the dashboard DB "
                    "(local lookup table cofid_foods).")
    ap.add_argument("--db", default=os.environ.get(
        "DASHBOARD_DB", os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "dashboard.db")),
        help="SQLite DB path")
    ap.add_argument("--xlsx", default=None,
                    help="Local CoFID .xlsx file (skips the download)")
    ap.add_argument("--url", default=COFID_XLSX_URL,
                    help="Override the download URL")
    ap.add_argument("--dry-run", action="store_true",
                    help="Parse and count, but write nothing")
    args = ap.parse_args()
    print(f"CoFID {COFID_VERSION} import")
    print(f"  source: {args.xlsx or args.url}")
    print(f"  db: {args.db}")
    try:
        result = import_cofid(args.db, xlsx_path=args.xlsx,
                              url=args.url, dry_run=args.dry_run)
    except (requests.RequestException, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"  foods parsed: {result['foods']}")
    print(f"  with sodium: {result['with_sodium']}")
    if args.dry_run:
        print("  dry run — nothing written")
    else:
        print(f"  rows written/upserted: {result['written']}")
        print("  Done. Lookups are offline from here on.")


if __name__ == "__main__":
    main()
