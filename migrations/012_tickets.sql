-- Migration 012 — Tickets tab: routes, route stations, station-pair fares.
-- Fares are Anytime Day (single + return) for one adult. Railcard
-- prices are stored ONLY when verified; otherwise the finder computes
-- 1/3 off rounded down to the nearest 5p and flags it "estimated".
-- No fare is ever guessed: a missing pair is simply absent, and the
-- finder skips any combination that needs it.
CREATE TABLE IF NOT EXISTS ticket_routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS ticket_route_stations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    route_id INTEGER NOT NULL REFERENCES ticket_routes(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    station TEXT NOT NULL,
    UNIQUE(route_id, position),
    UNIQUE(route_id, station)
);
CREATE TABLE IF NOT EXISTS ticket_fares (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_station TEXT NOT NULL,
    to_station TEXT NOT NULL,
    single_price REAL NOT NULL,
    return_price REAL NOT NULL,
    single_railcard_price REAL,
    return_railcard_price REAL,
    railcard_verified INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    checked_date TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(from_station, to_station)
);
CREATE INDEX IF NOT EXISTS idx_ticket_fares_pair
    ON ticket_fares(from_station, to_station);
CREATE INDEX IF NOT EXISTS idx_ticket_route_stations_route
    ON ticket_route_stations(route_id, position);
