-- Keep provider names visible without making them upload-routing aliases.
-- Existing local catalogs keep their current behavior; only Canvas-created rows opt out.
ALTER TABLE courses ADD COLUMN infer_display_name INTEGER NOT NULL DEFAULT 1
  CHECK (infer_display_name IN (0, 1));
