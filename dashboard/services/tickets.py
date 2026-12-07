#!/usr/bin/env python3
"""Tickets: saved routes, station-pair fares, split-ticket finder.

A route is an ordered list of stations (the train stops at every one,
so a split ticket never needs a change of train). Fares are Anytime
Day single + return for one adult, stored per station pair; a pair
with no fare is simply absent, and the finder skips any combination
that needs it — a fare is never guessed.

Railcard prices: stored only when verified. Otherwise the finder
computes 1/3 off, rounded DOWN to the nearest 5p, and flags the price
"estimated" everywhere it is shown.

The finder enumerates, for one passenger: the direct journey (one
return, or two singles), every single split (one intermediate
station), and every two-split (two intermediate stations). Each leg
is covered by a return or by two singles. Options with any purchase
over the per-purchase cap are dropped. Ranking is by out-of-pocket
under the chosen discount mode, then fewest purchases, then raw total.
Passengers are independent (fares don't interact), so the combined
result is each passenger's best option under the same mode.
"""
import math

from .. import config, copy
from ..util import as_int, num, valid_date, parse_hhmm

DISCOUNT_PER_PURCHASE = 5.00  # the £5-off shown in the finder


def railcard_estimate(full_price):
    """1/3 off, rounded DOWN to the nearest 5p. Pence math throughout
    so 7.65 -> 5.10 and 5.80 -> 3.85, never 3.87."""
    pence = int(round(float(full_price) * 100))
    return ((pence * 2 // 3) // 5 * 5) / 100


def fare_row(db, a, b):
    """The fare row for a pair, either direction (fares are the same
    both ways on the routes stored here; a directed fare is still
    honoured when only one direction exists)."""
    return db.execute(
        "SELECT * FROM ticket_fares WHERE "
        "(from_station = ? AND to_station = ?) OR "
        "(from_station = ? AND to_station = ?) LIMIT 1",
        (a, b, b, a)).fetchone()


def fare_view(db, a, b):
    """One pair as JSON: single/return prices plus railcard prices,
    each flagged estimated when computed rather than stored-verified.
    None when the pair has no fare."""
    row = fare_row(db, a, b)
    if row is None:
        return None
    d = dict(row)
    for kind in ("single", "return"):
        stored = d.get(f"{kind}_railcard_price")
        if stored is None:
            d[f"{kind}_railcard_price"] = railcard_estimate(
                d[f"{kind}_price"])
            d[f"{kind}_railcard_estimated"] = True
        else:
            d[f"{kind}_railcard_estimated"] = not bool(
                d.get("railcard_verified"))
    return d


def _ticket(frm, to, kind, price, estimated):
    return {"from": frm, "to": to, "kind": kind,
            "price": round(float(price), 2),
            "estimated": bool(estimated)}


def _leg_ways(db, a, b, railcard):
    """The ways to cover one leg both ways: a return ticket, or two
    singles (out + back). Empty when the leg has no fare."""
    fare = fare_view(db, a, b)
    if fare is None:
        return []
    if railcard:
        single = fare["single_railcard_price"]
        ret = fare["return_railcard_price"]
        est_single = fare["single_railcard_estimated"]
        est_return = fare["return_railcard_estimated"]
    else:
        single = fare["single_price"]
        ret = fare["return_price"]
        est_single = est_return = False
    return [
        [_ticket(a, b, "return", ret, est_return)],
        [_ticket(a, b, "single", single, est_single),
         _ticket(b, a, "single", single, est_single)],
    ]


def _out_of_pocket(tickets, mode):
    """Out-of-pocket totals for one option under each discount mode.
    first-only discounts the first ticket bought, capped at its price;
    per-purchase discounts every purchase, each capped at its price."""
    prices = [t["price"] for t in tickets]
    raw = round(sum(prices), 2)
    first = round(raw - min(DISCOUNT_PER_PURCHASE, prices[0]), 2) \
        if prices else raw
    per = round(sum(max(0.0, p - DISCOUNT_PER_PURCHASE)
                    for p in prices), 2)
    return {"raw": raw, "none": raw, "first-only": first,
            "per-purchase": per}


def _option(kind, splits, tickets):
    oop = _out_of_pocket(tickets, None)
    return {
        "kind": kind,
        "splits": list(splits),
        "tickets": tickets,
        "purchases": len(tickets),
        "total_raw": oop["raw"],
        "out_of_pocket_none": oop["none"],
        "out_of_pocket_first_only": oop["first-only"],
        "out_of_pocket_per_purchase": oop["per-purchase"],
        "estimated": any(t["estimated"] for t in tickets),
    }


def find_options(db, stations, railcard, max_per_purchase):
    """All valid options for one passenger, best first under no
    discount (the caller re-sorts for the chosen discount mode —
    the order is the same for every mode except ties, and the API
    sorts by the requested mode before returning).

    Returns (options, skipped_missing): options are dicts as built
    by _option; skipped_missing counts the leg combinations dropped
    because a fare was missing.
    """
    if len(stations) < 2:
        raise ValueError(copy.ERR_TICKET_FIND_STATIONS)
    if railcard not in config.TICKET_RAILCARDS:
        raise ValueError(copy.ERR_TICKET_FIND_RAILCARD)
    has_railcard = (railcard == "26-30")
    cap = num(max_per_purchase)
    if cap is None or cap <= 0:
        raise ValueError(copy.ERR_TICKET_FIND_CAP)
    origin, dest = stations[0], stations[-1]
    mids = stations[1:-1]
    options = []
    skipped = [0]

    def _collect(kind, splits, leg_pairs):
        """leg_pairs: list of (from, to). Cartesian-product the ways
        to cover each leg; keep the combinations whose every ticket
        is within the cap."""
        ways = [_leg_ways(db, a, b, has_railcard) for a, b in leg_pairs]
        if any(not w for w in ways):
            skipped[0] += 1
            return
        combos = [[]]
        for leg_ways in ways:
            combos = [c + [w] for c in combos for w in leg_ways]
        for combo in combos:
            tickets = [t for way in combo for t in way]
            if all(t["price"] <= cap for t in tickets):
                options.append(_option(kind, splits, tickets))

    _collect("direct", [], [(origin, dest)])
    for i, split in enumerate(mids):
        _collect("single-split", [split],
                 [(origin, split), (split, dest)])
    for i in range(len(mids)):
        for j in range(i + 1, len(mids)):
            _collect("two-split", [mids[i], mids[j]],
                     [(origin, mids[i]), (mids[i], mids[j]),
                      (mids[j], dest)])
    options.sort(key=lambda o: (o["total_raw"], o["purchases"]))
    return options, skipped[0]


def _mode_key(mode):
    return {"none": "out_of_pocket_none",
            "first-only": "out_of_pocket_first_only",
            "per-purchase": "out_of_pocket_per_purchase"}[mode]


def find_for_passengers(db, stations, passengers, max_per_purchase,
                        discount_mode):
    """Ranked options per passenger plus the combined best.

    passengers: [{railcard: "none" | "26-30"}]. Each passenger's list
    is ranked by out-of-pocket under discount_mode, then purchases,
    then raw total; the combined best takes each passenger's top
    option. first-only is shown two ways combined: one discount per
    passenger's account, and one discount shared across all of them.
    """
    if discount_mode not in config.TICKET_DISCOUNT_MODES:
        raise ValueError(copy.ERR_TICKET_FIND_DISCOUNT)
    if not passengers or len(passengers) > config.TICKET_MAX_PASSENGERS:
        raise ValueError(copy.ERR_TICKET_FIND_PASSENGERS)
    key = _mode_key(discount_mode)
    per_passenger = []
    skipped_total = 0
    for pax in passengers:
        railcard = str(pax.get("railcard") or "none").strip()
        options, skipped = find_options(db, stations, railcard,
                                        max_per_purchase)
        skipped_total += skipped
        options.sort(key=lambda o: (o[key], o["purchases"],
                                    o["total_raw"]))
        per_passenger.append({
            "railcard": railcard,
            "options": options[:10],
            "option_count": len(options),
        })
    best = [p["options"][0] if p["options"] else None
            for p in per_passenger]
    combined = None
    if all(best):
        raw = round(sum(o["total_raw"] for o in best), 2)
        first_each = round(sum(o["out_of_pocket_first_only"]
                               for o in best), 2)
        first_shared = round(
            raw - min(DISCOUNT_PER_PURCHASE,
                      best[0]["tickets"][0]["price"]), 2)
        combined = {
            "total_raw": raw,
            "out_of_pocket_none": raw,
            "out_of_pocket_first_only_each": first_each,
            "out_of_pocket_first_only_shared": first_shared,
            "out_of_pocket_per_purchase": round(
                sum(o["out_of_pocket_per_purchase"] for o in best), 2),
            "purchases": sum(o["purchases"] for o in best),
        }
    return {"passengers": per_passenger, "combined": combined,
            "skipped_missing_fares": skipped_total}


# ------------------------------------------------------------------
# Routes / fares CRUD (thin; validation errors are ValueErrors)
# ------------------------------------------------------------------

def route_dict(db, row):
    d = dict(row)
    d["stations"] = [r["station"] for r in db.execute(
        "SELECT station FROM ticket_route_stations "
        "WHERE route_id = ? ORDER BY position", (d["id"],)).fetchall()]
    return d


def list_routes(db):
    return [route_dict(db, r) for r in db.execute(
        "SELECT * FROM ticket_routes ORDER BY name").fetchall()]


def get_route(db, route_id):
    row = db.execute("SELECT * FROM ticket_routes WHERE id = ?",
                     (route_id,)).fetchone()
    return route_dict(db, row) if row else None


def create_route(db, name, stations):
    name = str(name or "").strip()
    if not name:
        raise ValueError(copy.ERR_TICKET_ROUTE_NAME_REQUIRED)
    clean = []
    for s in stations or []:
        s = str(s or "").strip()
        if s and s not in clean:
            clean.append(s)
    if len(clean) < 2:
        raise ValueError(copy.ERR_TICKET_ROUTE_STATIONS)
    if db.execute("SELECT 1 FROM ticket_routes WHERE name = ?",
                  (name,)).fetchone():
        raise ValueError(copy.ERR_TICKET_ROUTE_NAME_EXISTS)
    cur = db.execute("INSERT INTO ticket_routes (name) VALUES (?)",
                     (name,))
    route_id = cur.lastrowid
    for pos, station in enumerate(clean):
        db.execute(
            "INSERT INTO ticket_route_stations "
            "(route_id, position, station) VALUES (?,?,?)",
            (route_id, pos, station))
    db.commit()
    return get_route(db, route_id)


def delete_route(db, route_id):
    if get_route(db, route_id) is None:
        raise LookupError(copy.ERR_TICKET_ROUTE_NOT_FOUND)
    db.execute("DELETE FROM ticket_route_stations WHERE route_id = ?",
               (route_id,))
    db.execute("DELETE FROM ticket_routes WHERE id = ?", (route_id,))
    db.commit()


def _fare_price(value, required=True):
    price = num(value)
    if price is None:
        if required:
            raise ValueError(copy.ERR_TICKET_FARE_PRICES)
        return None
    if price <= 0:
        raise ValueError(copy.ERR_TICKET_FARE_PRICES)
    return round(price, 2)


def upsert_fare(db, data):
    frm = str(data.get("from_station") or "").strip()
    to = str(data.get("to_station") or "").strip()
    if not frm or not to:
        raise ValueError(copy.ERR_TICKET_FARE_PRICES)
    if frm == to:
        raise ValueError(copy.ERR_TICKET_FARE_SAME_STATION)
    single = _fare_price(data.get("single_price"))
    ret = _fare_price(data.get("return_price"))
    rc_single = _fare_price(data.get("single_railcard_price"),
                            required=False)
    rc_return = _fare_price(data.get("return_railcard_price"),
                            required=False)
    verified = 1 if data.get("railcard_verified") in (1, True, "1",
                                                      "true") else 0
    if rc_single is None and rc_return is None:
        verified = 0
    source = str(data.get("source") or "").strip() or None
    checked = valid_date(data.get("checked_date"))
    db.execute(
        "INSERT INTO ticket_fares "
        "(from_station, to_station, single_price, return_price, "
        " single_railcard_price, return_railcard_price, "
        " railcard_verified, source, checked_date) "
        "VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(from_station, to_station) DO UPDATE SET "
        "single_price = excluded.single_price, "
        "return_price = excluded.return_price, "
        "single_railcard_price = excluded.single_railcard_price, "
        "return_railcard_price = excluded.return_railcard_price, "
        "railcard_verified = excluded.railcard_verified, "
        "source = excluded.source, "
        "checked_date = excluded.checked_date, "
        "updated_at = datetime('now')",
        (frm, to, single, ret, rc_single, rc_return, verified,
         source, checked))
    db.commit()
    return fare_view(db, frm, to)


def list_fares(db):
    out = []
    for row in db.execute(
            "SELECT * FROM ticket_fares "
            "ORDER BY from_station, to_station").fetchall():
        out.append(fare_view(db, row["from_station"],
                             row["to_station"]))
    return out


def delete_fare(db, fare_id):
    row = db.execute("SELECT id FROM ticket_fares WHERE id = ?",
                     (fare_id,)).fetchone()
    if row is None:
        raise LookupError(copy.ERR_TICKET_FARE_NOT_FOUND)
    db.execute("DELETE FROM ticket_fares WHERE id = ?", (fare_id,))
    db.commit()


def find_from_input(db, data):
    """Validate a /api/tickets/find payload and run the finder."""
    stations = data.get("stations")
    if not stations and data.get("route_id") is not None:
        route = get_route(db, as_int(data.get("route_id")))
        if route is None:
            raise LookupError(copy.ERR_TICKET_ROUTE_NOT_FOUND)
        stations = route["stations"]
    if not stations or not isinstance(stations, list):
        raise ValueError(copy.ERR_TICKET_FIND_STATIONS)
    clean = []
    for s in stations:
        s = str(s or "").strip()
        if s and s not in clean:
            clean.append(s)
    if len(clean) < 2:
        raise ValueError(copy.ERR_TICKET_FIND_STATIONS)
    passengers = data.get("passengers") or [{"railcard": "none"}]
    if not isinstance(passengers, list):
        raise ValueError(copy.ERR_TICKET_FIND_PASSENGERS)
    cap = num(data.get("max_per_purchase"))
    if cap is None:
        cap = 5.00
    mode = str(data.get("discount_mode") or "none").strip()
    result = find_for_passengers(db, clean, passengers, cap, mode)
    result["stations"] = clean
    result["max_per_purchase"] = cap
    result["discount_mode"] = mode
    result["travel_date"] = valid_date(data.get("travel_date"))
    for key in ("outbound_time", "return_time"):
        mins = parse_hhmm(data.get(key))
        result[key] = data.get(key) if mins is not None else None
    return result
