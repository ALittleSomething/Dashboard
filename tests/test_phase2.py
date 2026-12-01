#!/usr/bin/env python3
"""Phase 2 tests — uploads + FRIDAY queue vision (local only, temp DB).

Run:  /tmp/phase2-venv/bin/python tests/test_phase2.py
(exits non-zero if any check fails; prints a summary at the end)

Covers:
- migration 001+002+003+004+005 on a v1-shaped DB (user_version 1 -> 10, rows kept)
- upload endpoint (multipart, multiple files + description + kind)
- queue claim/resolve state machine (double-claim, bad status, 404s)
- FRIDAY queue analysis against a stub Ollama server (groceries /
  receipt / food with + without calories / low confidence / bad JSON /
  Ollama unreachable) — rows written only through the real API
- phase 1 regression: Agents tab renders, roster + events endpoints,
  FRIDAY ops run_check against the local app
- compose files parse as YAML; FRIDAY requirements include Pillow

NOT tested here: `docker build` / `docker compose up` and the real
llava model — Docker is not installed on this VM and there is no GPU.
The FRIDAY image build + the `ollama pull llava` step must be done on
the VPS at deploy time.
"""
import base64
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "agents", "friday"))

TMP = tempfile.mkdtemp(prefix="phase2-test-")
DATA = os.path.join(TMP, "data")
os.makedirs(DATA)
DB = os.path.join(DATA, "dashboard.db")

os.environ["DASHBOARD_DB"] = DB
os.environ["DASHBOARD_API_KEY"] = "test-key"
os.environ["DASHBOARD_PASSWORD"] = "test-pass"
os.environ["DASHBOARD_SECRET_KEY"] = "test-secret"

import app as app_mod  # noqa: E402  (env must be set before import)
import friday as friday_mod  # noqa: E402

CHECKS = []


def check(name, cond, extra=""):
    CHECKS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" — {extra}" if extra and not cond else ""))


PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8Xw8AAwMCAO+ip1sAAAAASUVORK5CYII=")
TODAY = date.today()


def build_v1_db(path):
    """A v1-shaped DB: v2 tables only, user_version 1, the 3 real entries."""
    conn = sqlite3.connect(path)
    conn.executescript(open(os.path.join(REPO, "schema.sql")).read())
    for table in ("agents", "agent_events", "upload_queue"):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("PRAGMA user_version=1")
    for day, item, kcal in (("2026-11-29", "Coffee Shake", 595),
                            ("2026-11-29", "The Chicken Cruncher", 268),
                            ("2026-11-29", "Large Mixed Popcorn (Sweet and Salt)", 736)):
        conn.execute(
            "INSERT INTO calorie_entries (entry_date, item, kcal) VALUES (?,?,?)",
            (day, item, kcal))
    for name, payee, due in (("Rent", "YPP Lettings", 1),
                             ("Council Tax", None, 17)):
        conn.execute("INSERT INTO bills (name, payee, due_day) VALUES (?,?,?)",
                     (name, payee, due))
    for key in ("daily_calorie_target", "monthly_budget", "category_budgets"):
        conn.execute("INSERT INTO settings (key, value) VALUES (?, '')", (key,))
    conn.commit()
    conn.close()


# ---------------------------------------------------------------- stub Ollama

def _exp(days):
    return (TODAY + timedelta(days=days)).strftime("%Y-%m-%d")


CANNED = {
    "groceries": lambda: json.dumps({
        "type": "groceries", "confidence": 92, "store": "Tesco",
        "items": [
            {"name": "Semi-skimmed milk", "quantity": 1, "unit": "bottle",
             "price": 1.65, "expiry_date": _exp(5), "notes": ""},
            {"name": "Chicken breasts", "quantity": 1, "unit": "pack",
             "price": 4.50, "expiry_date": _exp(3), "notes": ""}],
        "total_price": 6.15, "receipt_date": None, "dish": None,
        "calories_visible": None, "account": "Revolut Main",
        "summary": "Two grocery items from Tesco"}),
    "receipt": lambda: json.dumps({
        "type": "receipt", "confidence": 95, "store": "Tesco",
        "items": [
            {"name": "Milk", "quantity": 1, "unit": "bottle",
             "price": 1.65, "expiry_date": None, "notes": ""},
            {"name": "Bread", "quantity": 1, "unit": "loaf",
             "price": 1.20, "expiry_date": None, "notes": ""}],
        "total_price": 2.85, "receipt_date": TODAY.strftime("%Y-%m-%d"),
        "dish": None, "calories_visible": None, "payment_method": "Zilch",
        "summary": "Tesco receipt, 2 items"}),
    "receipt-no-account": lambda: json.dumps({
        "type": "receipt", "confidence": 95, "store": "Tesco",
        "items": [
            {"name": "Milk", "quantity": 1, "unit": "bottle",
             "price": 1.65, "expiry_date": None, "notes": ""}],
        "total_price": 1.65, "receipt_date": TODAY.strftime("%Y-%m-%d"),
        "dish": None, "calories_visible": None,
        "summary": "Tesco receipt, account not readable"}),
    "food-no-kcal": lambda: json.dumps({
        "type": "food", "confidence": 88, "store": "Five Guys",
        "items": [{"name": "Cheeseburger", "quantity": 1, "unit": None,
                   "price": 9.95, "expiry_date": None, "notes": ""}],
        "total_price": 9.95, "receipt_date": None, "dish": "Cheeseburger",
        "calories_visible": None,
        "payment_path": "Zilch -> PayPal+ -> Revolut",
        "summary": "A cheeseburger from Five Guys"}),
    "food-label-kcal": lambda: json.dumps({
        "type": "food", "confidence": 90, "store": None,
        "items": [{"name": "Protein bar", "quantity": 1, "unit": "bar",
                   "price": None, "expiry_date": None, "notes": ""}],
        "total_price": None, "receipt_date": None, "dish": "Protein bar",
        "calories_visible": {"item": "Protein bar", "kcal": 210},
        "summary": "A protein bar, 210 kcal on the label"}),
    "low-confidence": lambda: json.dumps({
        "type": "groceries", "confidence": 40, "store": None, "items": [],
        "total_price": None, "receipt_date": None, "dish": None,
        "calories_visible": None,
        "summary": "blurry photo, can't tell"}),
    "not-json": lambda: "I see a photo of some food, looks tasty.",
}


class StubOllama(BaseHTTPRequestHandler):
    mode = "groceries"

    def log_message(self, *a):
        pass

    def _json(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/tags":
            self._json({"models": [{"name": "llava:latest"},
                                   {"name": "dolphin-mistral:latest"}]})
        else:
            self.send_error(404)

    def do_POST(self):
        if self.path != "/api/generate":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        assert body.get("model") == "llava:latest", body.get("model")
        assert body.get("images"), "no images sent to vision"
        assert body.get("stream") is False
        text = CANNED[self.mode]()
        self._json({"model": "llava:latest", "response": text, "done": True})


# ---------------------------------------------------------------- servers

def start_server(handler_or_app, host="127.0.0.1", port=0):
    from werkzeug.serving import make_server
    if isinstance(handler_or_app, type):
        srv = ThreadingHTTPServer((host, port), handler_or_app)
    else:
        srv = make_server(host, port, handler_or_app, threaded=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def main():
    # -- 1. migration on a v1-shaped DB ------------------------------
    build_v1_db(DB)
    v = sqlite3.connect(DB).execute("PRAGMA user_version").fetchone()[0]
    check("v1-shaped DB starts at user_version 1", v == 1, f"got {v}")
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migrate.py exits 0", r.returncode == 0, r.stderr[-300:])
    conn = sqlite3.connect(DB)
    v = conn.execute("PRAGMA user_version").fetchone()[0]
    check("migration stamps user_version 11", v == 11, f"got {v}")
    check("3 calorie entries preserved", conn.execute(
        "SELECT COUNT(*) FROM calorie_entries").fetchone()[0] == 3)
    check("1,599 kcal preserved", conn.execute(
        "SELECT SUM(kcal) FROM calorie_entries").fetchone()[0] == 1599)
    check("2 bills / 5 settings preserved "
          "(3 + contract_hours_per_week from migration 005 + "
          "1 budget setting — anchor day only — from migration 006; "
          "the old period start/end settings are no longer seeded)",
          conn.execute("SELECT COUNT(*) FROM bills").fetchone()[0] == 2
          and conn.execute("SELECT COUNT(*) FROM settings").fetchone()[0] == 5)
    check("5 agents seeded", conn.execute(
        "SELECT COUNT(*) FROM agents").fetchone()[0] == 5)
    check("10 work days seeded by migration 005", conn.execute(
        "SELECT COUNT(*) FROM work_days").fetchone()[0] == 10)
    check("10 accounts + 2 budgets seeded by migration 006",
          conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 10
          and conn.execute("SELECT COUNT(*) FROM budgets").fetchone()[0] == 2)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(upload_queue)")}
    check("upload_queue has description/files/result_summary",
          {"description", "files", "result_summary"} <= cols, str(sorted(cols)))
    conn.close()
    r = subprocess.run(
        [sys.executable, os.path.join(REPO, "migrations", "migrate.py"),
         "--db", DB], capture_output=True, text=True)
    check("migration re-run is a clean no-op",
          r.returncode == 0 and "Already at user_version 11" in r.stdout,
          r.stdout[-200:])

    # -- 2. start the app ---------------------------------------------
    srv = start_server(app_mod.app)
    base = f"http://127.0.0.1:{srv.server_port}"
    hdr = {"X-Api-Key": "test-key"}
    s = requests.Session()
    r = s.get(base + "/dashboard", allow_redirects=False)
    check("dashboard without login redirects to /login",
          r.status_code == 302 and "/login" in r.headers.get("Location", ""))
    r = s.post(base + "/login", data={"password": "wrong"})
    check("wrong password rejected", r.status_code == 200
          and "Wrong password" in r.text)
    r = s.post(base + "/login", data={"password": "test-pass"},
               allow_redirects=False)
    check("correct password logs in", r.status_code == 302)
    r = s.get(base + "/dashboard?tab=agents")
    check("Agents tab renders with FRIDAY",
          r.status_code == 200 and "FRIDAY" in r.text)
    r = s.get(base + "/dashboard?tab=uploads")
    check("Uploads tab renders with the form",
          r.status_code == 200 and "Upload photos" in r.text
          and 'id="upload-form"' in r.text)
    check("API rejects a missing key",
          requests.get(base + "/api/agents").status_code == 401)
    r = requests.get(base + "/api/agents", headers=hdr)
    check("GET /api/agents returns 5 agents",
          r.status_code == 200 and len(r.json()) == 5,
          f"got {r.status_code}")
    check("GET /api/agents/events returns a list",
          requests.get(base + "/api/agents/events", headers=hdr).status_code == 200)

    # -- 3. uploads ----------------------------------------------------
    def upload(files, description="", kind="auto", session=None):
        data = {"description": description, "kind": kind}
        return (session or s).post(base + "/api/uploads", data=data,
                                   files=[("images", f) for f in files])

    r = requests.post(base + "/api/uploads", data={"kind": "auto"},
                      files=[("images", ("a.png", PNG_1X1, "image/png"))],
                      allow_redirects=False)
    check("upload without a session redirects to login",
          r.status_code in (301, 302), f"got {r.status_code}")
    r = upload([])
    check("upload with no files -> 400", r.status_code == 400, r.text[:120])
    r = upload([("a.txt", b"hello", "text/plain")])
    check("upload with a non-image -> 400", r.status_code == 400, r.text[:120])
    r = upload([("a.png", PNG_1X1, "image/png")], kind="nonsense")
    check("upload with a bad kind -> 400", r.status_code == 400, r.text[:120])
    r = upload([("a.png", PNG_1X1, "image/png")] * 11)
    check("upload with 11 files -> 400", r.status_code == 400, r.text[:120])

    r = upload([("shop1.png", PNG_1X1, "image/png"),
                ("shop2.png", PNG_1X1, "image/png")],
               description="Weekly shop at Tesco", kind="groceries")
    check("upload 2 photos + description -> 201",
          r.status_code == 201, r.text[:200])
    item1 = r.json()
    check("queue row is pending with kind + description",
          item1["status"] == "pending" and item1["kind"] == "groceries"
          and item1["description"] == "Weekly shop at Tesco",
          json.dumps(item1)[:200])
    check("queue row lists 2 stored files",
          len(item1["files"]) == 2
          and all(f.startswith(f"uploads/{item1['id']}/") for f in item1["files"]),
          json.dumps(item1["files"]))
    check("files exist on disk under data/uploads/<id>/",
          all(os.path.isfile(os.path.join(DATA, f)) for f in item1["files"]))
    r = s.get(base + item1["file_urls"][0])
    check("uploaded photo is served back (200, image/png)",
          r.status_code == 200 and r.headers.get("Content-Type", "").startswith("image/"),
          f"{r.status_code} {r.headers.get('Content-Type')}")
    r = s.get(base + f"/uploads/{item1['id']}/..%2F..%2Fdashboard.db")
    check("path traversal out of the upload dir is blocked",
          r.status_code in (400, 404), f"got {r.status_code}")
    r = requests.get(base + "/api/queue/pending", headers=hdr)
    check("GET /api/queue/pending counts 1",
          r.status_code == 200 and r.json().get("pending") == 1, r.text[:120])

    # -- 4. claim / resolve state machine ------------------------------
    qid = item1["id"]
    r = requests.post(base + f"/api/queue/{qid}/claim", headers=hdr, json={})
    check("claim without an agent still works (agent optional)",
          r.status_code == 200 and r.json()["status"] == "processing",
          r.text[:120])
    r = requests.post(base + f"/api/queue/{qid}/claim", headers=hdr,
                      json={"agent": "FRIDAY"})
    check("double-claim -> 409", r.status_code == 409, r.text[:120])
    r = requests.post(base + "/api/queue/99999/claim", headers=hdr,
                      json={"agent": "FRIDAY"})
    check("claim on an unknown id -> 404", r.status_code == 404)
    r = requests.post(base + f"/api/queue/{qid}/claim", headers=hdr,
                      json={"agent": "NOPE"})
    check("claim with an unknown agent -> 400 (checked first)",
          r.status_code == 400, r.text[:120])
    r = requests.post(base + f"/api/queue/{qid}/resolve", headers=hdr,
                      json={"status": "bogus"})
    check("resolve with a bad status -> 400", r.status_code == 400)
    r = requests.post(base + f"/api/queue/{qid}/resolve", headers=hdr,
                      json={"status": "done", "result_summary": "test"})
    check("resolve processing -> done",
          r.status_code == 200 and r.json()["status"] == "done"
          and r.json()["result_summary"] == "test", r.text[:160])
    r = requests.post(base + f"/api/queue/{qid}/resolve", headers=hdr,
                      json={"status": "done"})
    check("resolve on a done item -> 409", r.status_code == 409)

    # resolve from pending must fail: make a second item and try it
    r = upload([("x.png", PNG_1X1, "image/png")], kind="auto")
    item2 = r.json()
    r = requests.post(base + f"/api/queue/{item2['id']}/resolve", headers=hdr,
                      json={"status": "done"})
    check("resolve from pending -> 409", r.status_code == 409, r.text[:120])
    r = requests.get(base + "/api/queue?status=pending", headers=hdr)
    check("GET /api/queue?status=pending filters",
          r.status_code == 200 and len(r.json()) == 1
          and r.json()[0]["id"] == item2["id"], r.text[:160])
    r = requests.get(base + "/api/queue?status=bogus", headers=hdr)
    check("GET /api/queue with a bad status -> 400", r.status_code == 400)

    # -- 5. FRIDAY queue analysis (stub Ollama) ------------------------
    ollama = start_server(StubOllama)
    ollama_url = f"http://127.0.0.1:{ollama.server_port}"

    def make_friday(url):
        api = friday_mod.DashboardAPI(base, "test-key")
        ssh = friday_mod.SSHRunner("/nonexistent/key", "friday@127.0.0.1",
                                   enabled=False)
        return friday_mod.Friday(api, None, ssh, dry_run=True,
                                 health_urls=[("Dashboard", base + "/login", 200, False)],
                                 cert_domains=[], ollama_url=url,
                                 data_dir=DATA)

    def queue_row(qid):
        rows = requests.get(base + "/api/queue", headers=hdr).json()
        return next(r for r in rows if r["id"] == qid)

    def counts():
        c = requests.get(base + "/api/summary", headers=hdr).json()["totals"]
        return c["grocery_batches"], c["transactions"], c["entries"]

    # 5a. groceries (item2 is pending, kind auto)
    StubOllama.mode = "groceries"
    fr = make_friday(ollama_url)
    check("FRIDAY sees llava on the stub Ollama", fr.vision_available())
    check("process_one_queue_item claims + processes one item",
          fr.process_one_queue_item() is True)
    row = queue_row(item2["id"])
    check("groceries item resolves to done",
          row["status"] == "done", json.dumps(row)[:300])
    check("groceries summary names the shop + count",
          "Tesco" in (row["result_summary"] or "")
          and "2 grocery item(s)" in (row["result_summary"] or ""),
          row["result_summary"])
    g, t, e = counts()
    check("2 grocery rows written via the API", g == 2, f"got {g}")
    check("1 shopping transaction written + linked", t == 1, f"got {t}")
    items = requests.get(base + "/api/groceries", headers=hdr).json()
    check("grocery rows carry store + expiry + purchase link",
          all(i["shop_name"] == "Tesco" and i["expiry_date"] and i["purchase_id"]
              for i in items), json.dumps(items)[:300])
    check("milk got the fridge storage inference",
          any(i["name"] == "Semi-skimmed milk" and i["storage"] == "fridge"
              for i in items))
    check("nothing processed when the queue is empty",
          fr.process_one_queue_item() is False)

    # 5b. receipt
    r = upload([("receipt.png", PNG_1X1, "image/png")], kind="receipt")
    rid = r.json()["id"]
    StubOllama.mode = "receipt"
    check("receipt item processes", make_friday(ollama_url).process_one_queue_item() is True)
    row = queue_row(rid)
    check("receipt resolves to done",
          row["status"] == "done", json.dumps(row)[:300])
    g, t, e = counts()
    check("receipt adds 2 more grocery rows + 1 transaction",
          g == 4 and t == 2, f"groceries={g} tx={t}")

    # 5b2. receipt with no readable account -> needs_review, nothing
    # written (no spending without an account — FRIDAY never guesses)
    before = counts()
    r = upload([("noacct.png", PNG_1X1, "image/png")], kind="receipt")
    nid = r.json()["id"]
    StubOllama.mode = "receipt-no-account"
    make_friday(ollama_url).process_one_queue_item()
    row = queue_row(nid)
    check("receipt with no readable account -> needs_review",
          row["status"] == "needs_review", json.dumps(row)[:300])
    check("unresolvable-account receipt says the account isn't readable",
          "account that paid isn't readable" in (row["result_summary"] or ""),
          row["result_summary"])
    check("unresolvable-account receipt wrote nothing",
          counts() == before, f"{before} -> {counts()}")

    # 5c. food, no calories anywhere -> needs_review, no calorie row
    r = upload([("burger.png", PNG_1X1, "image/png")],
               description="Lunch at Five Guys", kind="food")
    fid = r.json()["id"]
    StubOllama.mode = "food-no-kcal"
    make_friday(ollama_url).process_one_queue_item()
    row = queue_row(fid)
    check("food without calories -> needs_review",
          row["status"] == "needs_review", json.dumps(row)[:300])
    check("needs_review summary says calories are missing",
          "no calorie figure" in (row["result_summary"] or ""),
          row["result_summary"])
    g, t, e = counts()
    check("no calorie row written for the unpriced dish", e == 3, f"got {e}")

    # 5d. food, calories in the user's description -> done, row written
    r = upload([("burger2.png", PNG_1X1, "image/png")],
               description="Cheeseburger, 840 kcal", kind="food")
    fid2 = r.json()["id"]
    StubOllama.mode = "food-no-kcal"
    make_friday(ollama_url).process_one_queue_item()
    row = queue_row(fid2)
    check("food with calories in the description -> done",
          row["status"] == "done", json.dumps(row)[:300])
    g, t, e = counts()
    check("calorie row written (840 kcal, linked purchase)",
          e == 4, f"got {e}")
    entries = requests.get(base + "/api/calories", headers=hdr).json()
    new = [x for x in entries if x["item"] == "Cheeseburger" and x["kcal"] == 840]
    check("calorie row has the right item/kcal/purchase link",
          len(new) == 1 and new[0]["purchase_id"] is not None,
          json.dumps(new)[:300])

    # 5e. food, calories printed on the label -> done
    r = upload([("bar.png", PNG_1X1, "image/png")], kind="food")
    bid = r.json()["id"]
    StubOllama.mode = "food-label-kcal"
    make_friday(ollama_url).process_one_queue_item()
    row = queue_row(bid)
    check("food with calories on the label -> done",
          row["status"] == "done", json.dumps(row)[:300])
    entries = requests.get(base + "/api/calories", headers=hdr).json()
    check("label-calorie row written (210 kcal)",
          any(x["item"] == "Protein bar" and x["kcal"] == 210 for x in entries))

    # 5f. low confidence -> needs_review, nothing written
    before = counts()
    r = upload([("blur.png", PNG_1X1, "image/png")], kind="auto")
    lid = r.json()["id"]
    StubOllama.mode = "low-confidence"
    make_friday(ollama_url).process_one_queue_item()
    row = queue_row(lid)
    check("low-confidence item -> needs_review",
          row["status"] == "needs_review", json.dumps(row)[:300])
    check("low-confidence item wrote nothing", counts() == before,
          f"{before} -> {counts()}")

    # 5g. model returns non-JSON -> needs_review, nothing written
    before = counts()
    r = upload([("weird.png", PNG_1X1, "image/png")], kind="auto")
    wid = r.json()["id"]
    StubOllama.mode = "not-json"
    make_friday(ollama_url).process_one_queue_item()
    row = queue_row(wid)
    check("non-JSON vision reply -> needs_review",
          row["status"] == "needs_review", json.dumps(row)[:300])
    check("non-JSON reply wrote nothing", counts() == before)

    # 5h. Ollama unreachable -> needs_review, nothing written
    before = counts()
    r = upload([("down.png", PNG_1X1, "image/png")], kind="auto")
    did = r.json()["id"]
    make_friday("http://127.0.0.1:1").process_one_queue_item()
    row = queue_row(did)
    check("Ollama unreachable -> needs_review (never faked)",
          row["status"] == "needs_review", json.dumps(row)[:300])
    check("unreachable Ollama wrote nothing", counts() == before)

    # 5i. events were logged for the processed items
    evs = requests.get(base + "/api/agents/events", headers=hdr).json()
    friday_evs = [x for x in evs if x["agent"] == "FRIDAY"
                  and "Upload #" in x["event"]]
    check("FRIDAY logged an event per processed item",
          len(friday_evs) >= 7, f"got {len(friday_evs)}")

    # -- 6. image downscaling + vision JSON extraction (unit) ----------
    from PIL import Image
    big = io.BytesIO()
    Image.new("RGB", (2000, 1500), "red").save(big, "PNG")
    big_path = os.path.join(TMP, "big.png")
    open(big_path, "wb").write(big.getvalue())
    fr = make_friday(ollama_url)
    imgs, truncated = fr._prepare_images([big_path])
    raw = base64.b64decode(imgs[0])
    w, h = Image.open(io.BytesIO(raw)).size
    check("downscaled photo is at most 1024px on its long side",
          max(w, h) <= 1024, f"{w}x{h}")
    check("extract_vision_json pulls JSON out of prose",
          friday_mod.extract_vision_json(
              'Here you go:\n{"type": "food", "confidence": 80}\nbye') == {
              "type": "food", "confidence": 80})
    check("extract_vision_json returns None for non-JSON",
          friday_mod.extract_vision_json("no json here at all") is None)
    check("parse_description_food reads 'dish, NNN kcal'",
          friday_mod.parse_description_food("Cheeseburger, 840 kcal")
          == ("Cheeseburger", 840))
    check("parse_description_food returns (None, None) for plain text",
          friday_mod.parse_description_food("weekly shop") == (None, None))
    check("_clean_expiry rejects a date a year out",
          friday_mod._clean_expiry("2030-01-01") is None)
    check("_clean_expiry accepts a near date",
          friday_mod._clean_expiry(_exp(5)) == _exp(5))
    _accts = [{"id": 1, "name": "Revolut Main"},
              {"id": 2, "name": "HSBC Advance"},
              {"id": 3, "name": "Monzo"}]
    check("FRIDAY resolver: exact account name wins",
          friday_mod._resolve_account_id({"account": "Revolut Main"},
                                         _accts) == 1)
    check("FRIDAY resolver: Zilch card resolves via the alias map",
          friday_mod._resolve_account_id({"payment_method": "Zilch"},
                                         _accts) == 1)
    check("FRIDAY resolver: last leg of the payment path is the funder",
          friday_mod._resolve_account_id(
              {"payment_path": "Zilch -> PayPal+ -> Revolut"}, _accts) == 1)
    check("FRIDAY resolver: ambiguous label stays unresolved (never guessed)",
          friday_mod._resolve_account_id({"account": "Curve"}, _accts) is None
          and friday_mod._resolve_account_id({}, _accts) is None)
    check("FRIDAY alias map matches the shared payment_parsers map",
          friday_mod.ACCOUNT_ALIASES["zilch"] == "Revolut Main"
          and friday_mod.ACCOUNT_ALIASES["hsbc"] == "HSBC Advance")

    # -- 7. phase 1 regression: ops run_check --------------------------
    fr = make_friday(ollama_url)
    try:
        fr.run_check()
        check("FRIDAY ops run_check completes without raising", True)
    except Exception as e:  # noqa: BLE001
        check("FRIDAY ops run_check completes without raising", False, str(e))
    r = requests.get(base + "/api/agents", headers=hdr).json()
    frow = next(a for a in r if a["name"] == "FRIDAY")
    check("FRIDAY heartbeat wrote last_seen + a task",
          bool(frow.get("last_seen")) and bool(frow.get("current_task")),
          json.dumps(frow)[:200])

    # -- 8. compose files + requirements -------------------------------
    import yaml
    for f in ("docker-compose.yml",
              "agents/friday/docker-compose.yml"):
        data = yaml.safe_load(open(os.path.join(REPO, f)))
        check(f"compose file parses as YAML: {f}", isinstance(data, dict))
    fcomp = yaml.safe_load(
        open(os.path.join(REPO, "agents/friday/docker-compose.yml")))
    check("FRIDAY compose joins the ai-core network",
          "ai-core_ai-core" in (fcomp.get("networks") or {})
          and "ai-core_ai-core" in
          (fcomp["services"]["friday"].get("networks") or []))
    vols = fcomp["services"]["friday"].get("volumes") or []
    check("FRIDAY compose mounts the data volume read-only",
          any(str(v).startswith("dashboard_data:/data:ro") for v in vols),
          str(vols))
    check("FRIDAY compose sets OLLAMA_URL + queue env",
          "OLLAMA_URL" in (fcomp["services"]["friday"].get("environment") or {})
          and "FRIDAY_QUEUE_SECONDS" in
          (fcomp["services"]["friday"].get("environment") or {}))
    reqs = open(os.path.join(REPO, "agents/friday/requirements.txt")).read()
    check("FRIDAY requirements include Pillow (downscaling)",
          "Pillow" in reqs)
    check("uploads/ is in .gitignore",
          "uploads/" in open(os.path.join(REPO, ".gitignore")).read())
    check("no uploaded files or DBs are inside the repo",
          not any(p.endswith((".db", ".png")) or "/uploads/" in p
                  for p in _repo_files()))

    srv.shutdown()
    ollama.shutdown()
    passed = sum(1 for _n, ok in CHECKS if ok)
    print(f"\n{passed}/{len(CHECKS)} checks passed")
    if passed != len(CHECKS):
        print("FAILURES:")
        for name, ok in CHECKS:
            if not ok:
                print(f"  - {name}")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(0 if passed == len(CHECKS) else 1)


def _repo_files():
    out = []
    for root, _dirs, files in os.walk(REPO):
        if ".git" in root or "__pycache__" in root:
            continue
        for f in files:
            out.append(os.path.join(root, f))
    return out


if __name__ == "__main__":
    main()
