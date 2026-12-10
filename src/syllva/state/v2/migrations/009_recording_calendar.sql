-- The latest attempt for the matching generations closes/reopens the calendar.
-- Keep history without treating a Canvas publication date as a recording date.
ALTER TABLE canvas_courses ADD COLUMN term_starts_on TEXT;
ALTER TABLE canvas_courses ADD COLUMN term_ends_on TEXT;
ALTER TABLE canvas_collections ADD COLUMN calendar_ready INTEGER NOT NULL DEFAULT 0
  CHECK (calendar_ready IN (0, 1) AND (calendar_ready = 0 OR status = 'COMPLETE'));
CREATE TABLE recording_calendar (
  id INTEGER PRIMARY KEY,
  collection_id INTEGER NOT NULL REFERENCES canvas_collections(id),
  canvas_resource_id TEXT NOT NULL,
  held_on TEXT NOT NULL CHECK (length(held_on) = 10),
  week INTEGER NOT NULL CHECK (week BETWEEN 1 AND 53),
  UNIQUE (collection_id, canvas_resource_id)
);
