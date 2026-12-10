-- A bounded metadata summary, written atomically with a scoped COMPLETE collection.
-- NULL means no briefing (including collections from before this migration).
ALTER TABLE canvas_collections ADD COLUMN briefing_json TEXT
  CHECK (briefing_json IS NULL OR
    (status = 'COMPLETE' AND profile_generation IS NOT NULL AND link_generation IS NOT NULL
     AND json_valid(briefing_json) AND json_type(briefing_json) = 'object'));
