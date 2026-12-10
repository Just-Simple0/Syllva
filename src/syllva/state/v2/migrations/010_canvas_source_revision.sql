-- A machine-confirmed replacement must have Canvas provenance, a matching target
-- and no human verification on that target. The normal user replacement is separate.
DROP TRIGGER intake_state_transitions_ro_insert;
INSERT INTO intake_state_transitions(from_state, to_state) VALUES ('RECEIVED', 'AUTO_CONFIRMED');
CREATE TRIGGER intake_state_transitions_ro_insert BEFORE INSERT ON intake_state_transitions
BEGIN SELECT RAISE(ABORT, 'READ_ONLY_TABLE'); END;
CREATE TRIGGER intake_candidates_canvas_revision BEFORE UPDATE OF state ON intake_candidates
WHEN OLD.state = 'RECEIVED' AND NEW.state = 'AUTO_CONFIRMED'
  AND (OLD.channel <> 'CANVAS' OR OLD.replaces_material IS NULL OR NEW.material_id IS NOT OLD.replaces_material
       OR NOT EXISTS (
         SELECT 1 FROM materials m JOIN source_versions v ON v.source_file_id = m.source_file_id
         JOIN source_files f ON f.id = m.source_file_id
         WHERE m.id = NEW.material_id AND v.id = OLD.source_version_id AND v.supersedes_id IS NOT NULL
           AND f.provider = 'canvas' AND f.deleted_at IS NULL
           AND NOT EXISTS (SELECT 1 FROM material_usage u WHERE u.material_id = m.id AND u.verified = 1)
       ))
BEGIN SELECT RAISE(ABORT, 'CANVAS_REVISION_ONLY'); END;

-- Acceptance points a reviewed archive candidate to the user-applied version
-- without overwriting either the original receipt or the archive's source bytes.
CREATE TABLE canvas_revision_acceptances (
  archived_candidate_id TEXT NOT NULL PRIMARY KEY REFERENCES intake_candidates(candidate_id),
  applied_candidate_id TEXT NOT NULL UNIQUE REFERENCES intake_candidates(candidate_id),
  applied_version_id INTEGER NOT NULL REFERENCES source_versions(id),
  confirmed_at TEXT NOT NULL
);
CREATE TRIGGER canvas_revision_acceptances_valid BEFORE INSERT ON canvas_revision_acceptances
WHEN NEW.archived_candidate_id IS NOT NULL AND NEW.applied_candidate_id IS NOT NULL
AND NEW.applied_version_id IS NOT NULL AND NEW.confirmed_at IS NOT NULL AND NOT EXISTS (
  SELECT 1 FROM intake_candidates archived JOIN source_versions av ON av.id = archived.source_version_id
  JOIN intake_candidates applied ON applied.candidate_id = NEW.applied_candidate_id
  JOIN source_versions pv ON pv.id = applied.source_version_id
  WHERE archived.candidate_id = NEW.archived_candidate_id AND archived.channel = 'CANVAS'
    AND archived.state = 'NEEDS_REVIEW' AND applied.channel = 'CANVAS' AND applied.state = 'CONFIRMED'
    AND applied.replaces_material = applied.material_id AND pv.id = NEW.applied_version_id
    AND pv.supersedes_id IS NOT NULL AND av.blob_sha256 = pv.blob_sha256
    AND EXISTS (SELECT 1 FROM canvas_files cf WHERE cf.candidate_id = archived.candidate_id AND cf.source_version_id = av.id)
)
BEGIN SELECT RAISE(ABORT, 'CANVAS_ACCEPTANCE_MISMATCH'); END;
CREATE TRIGGER canvas_revision_acceptances_no_update BEFORE UPDATE ON canvas_revision_acceptances
BEGIN SELECT RAISE(ABORT, 'CANVAS_ACCEPTANCE_IMMUTABLE'); END;
CREATE TRIGGER canvas_revision_acceptances_no_delete BEFORE DELETE ON canvas_revision_acceptances
BEGIN SELECT RAISE(ABORT, 'CANVAS_ACCEPTANCE_IMMUTABLE'); END;
