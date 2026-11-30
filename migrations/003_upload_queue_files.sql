-- Migration 003 — upload-queue files + richer statuses (v2 -> v3 user_version)
--
-- Applies to an EXISTING user_version-2 database in place (i.e. after
-- migration 002). Safe to run repeatedly: each column is added only if
-- missing (the runner guards with PRAGMA table_info).
-- No rows are deleted or rewritten; existing queue rows keep their
-- status/payload exactly.
--
-- Run with:  python migrate.py [--db PATH]
-- which applies this file's statements and stamps PRAGMA user_version = 3.
--
-- What changes:
--   * upload_queue.description — the uploader's own words ("weekly shop
--     at Tesco", "lunch — cheeseburger, 840 kcal", ...). FRIDAY reads
--     this alongside the photos; user-stated facts (dish, calories,
--     price) are ground truth for it, never invented by the model.
--   * upload_queue.files — JSON array of relative paths (from the data
--     dir, e.g. ["uploads/7/photo.jpg"]) of the uploaded images.
--     Files live on disk under <data-dir>/uploads/<queue-id>/ and are
--     NEVER committed (see .gitignore).
--   * upload_queue.result_summary — one plain line written by the agent
--     that resolved the item (what it found / wrote / why it needs review).
--   * Statuses grow from pending/done/failed to:
--       pending -> processing -> done | needs_review | failed
--     (claim moves pending->processing; resolve moves
--     processing->done/needs_review/failed). The column is plain TEXT so
--     no schema change is needed for the new values.

ALTER TABLE upload_queue ADD COLUMN description TEXT;
ALTER TABLE upload_queue ADD COLUMN files TEXT;
ALTER TABLE upload_queue ADD COLUMN result_summary TEXT;
