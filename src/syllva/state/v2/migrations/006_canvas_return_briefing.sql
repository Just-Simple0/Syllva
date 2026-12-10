-- A bounded metadata summary, written atomically with a COMPLETE collection.
-- NULL means no briefing (including collections from before this migration).
-- Identifies the active Canvas profile and course mapping at attempt creation.
ALTER TABLE canvas_collections ADD COLUMN briefing_scope TEXT;
ALTER TABLE canvas_collections ADD COLUMN briefing_json TEXT
  CHECK (briefing_json IS NULL OR
    (status = 'COMPLETE' AND briefing_scope IS NOT NULL AND json_valid(briefing_json)
     AND json_type(briefing_json) = 'object'));
