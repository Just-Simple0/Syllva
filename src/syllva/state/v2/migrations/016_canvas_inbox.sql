-- One bounded observation per account connection. No provider text or user details.
CREATE TABLE canvas_inbox_baselines (
  profile_id TEXT PRIMARY KEY NOT NULL REFERENCES canvas_profile(profile_id) ON DELETE CASCADE,
  generation TEXT NOT NULL CHECK (length(generation) = 32),
  state TEXT NOT NULL CHECK (state IN ('CHECKING', 'INCOMPLETE', 'COMPLETE')),
  snapshot_json TEXT CHECK (snapshot_json IS NULL OR
    (length(snapshot_json) <= 200000 AND json_valid(snapshot_json) AND json_type(snapshot_json) = 'object')),
  last_complete_json TEXT CHECK (last_complete_json IS NULL OR
    (length(last_complete_json) <= 512 AND json_valid(last_complete_json) AND json_type(last_complete_json) = 'object')),
  previous_changes_json TEXT CHECK (previous_changes_json IS NULL OR
    (length(previous_changes_json) <= 512 AND json_valid(previous_changes_json) AND json_type(previous_changes_json) = 'object')),
  CHECK ((snapshot_json IS NULL) = (last_complete_json IS NULL)),
  CHECK (state != 'COMPLETE' OR snapshot_json IS NOT NULL)
);
-- A credential rotation retires the observation state with the old generation.
CREATE TRIGGER canvas_inbox_retire_on_token_intent
AFTER UPDATE OF token_state, token_set_at ON canvas_profile
BEGIN
  DELETE FROM canvas_inbox_baselines WHERE profile_id = OLD.profile_id;
END;
