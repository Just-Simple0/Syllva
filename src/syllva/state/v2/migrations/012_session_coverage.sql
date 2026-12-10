-- User-confirmed coverage is separate from material verification and exam scope.
CREATE TABLE session_coverage (
  id INTEGER PRIMARY KEY,
  session_id INTEGER NOT NULL REFERENCES sessions(id),
  material_id INTEGER NOT NULL REFERENCES materials(id),
  source_version_id INTEGER NOT NULL REFERENCES source_versions(id),
  unit TEXT NOT NULL CHECK (unit IN ('PAGE','SECOND')),
  first_at INTEGER NOT NULL,
  last_at INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT,
  CHECK (first_at <= last_at AND
    ((unit = 'PAGE' AND first_at >= 1 AND last_at <= 1000000)
     OR (unit = 'SECOND' AND first_at >= 0 AND last_at <= 359999)))
);
CREATE UNIQUE INDEX session_coverage_unique_current ON session_coverage
  (session_id, material_id, source_version_id, unit, first_at, last_at) WHERE revoked_at IS NULL;
CREATE TRIGGER session_coverage_scope BEFORE INSERT ON session_coverage
WHEN NEW.session_id IS NOT NULL AND NEW.material_id IS NOT NULL AND NEW.source_version_id IS NOT NULL
AND NOT EXISTS (
  SELECT 1 FROM sessions s JOIN materials m ON m.course_id=s.course_id
  JOIN source_files f ON f.id=m.source_file_id AND f.deleted_at IS NULL
  JOIN source_versions v ON v.source_file_id=f.id
  WHERE s.id=NEW.session_id AND m.id=NEW.material_id AND v.id=NEW.source_version_id
    AND NOT EXISTS (SELECT 1 FROM source_versions later WHERE later.source_file_id=f.id
                    AND later.source_version>v.source_version)
)
BEGIN SELECT RAISE(ABORT, 'COVERAGE_SCOPE'); END;
CREATE TRIGGER session_coverage_append_only BEFORE DELETE ON session_coverage
BEGIN SELECT RAISE(ABORT, 'COVERAGE_HISTORY'); END;
CREATE TRIGGER session_coverage_immutable BEFORE UPDATE ON session_coverage
WHEN OLD.revoked_at IS NOT NULL OR NEW.revoked_at IS NULL OR
  NEW.id IS NOT OLD.id OR NEW.session_id IS NOT OLD.session_id OR NEW.material_id IS NOT OLD.material_id OR
  NEW.source_version_id IS NOT OLD.source_version_id OR NEW.unit IS NOT OLD.unit OR
  NEW.first_at IS NOT OLD.first_at OR NEW.last_at IS NOT OLD.last_at OR NEW.created_at IS NOT OLD.created_at
BEGIN SELECT RAISE(ABORT, 'COVERAGE_HISTORY'); END;
