-- Per-complete-collection archive receipt. URLs and credentials are never stored.
ALTER TABLE canvas_collections ADD COLUMN archive_expected INTEGER
  CHECK (archive_expected IS NULL OR (archive_expected >= 0 AND status = 'COMPLETE'));
CREATE TABLE canvas_files (
  id INTEGER PRIMARY KEY,
  collection_id INTEGER NOT NULL REFERENCES canvas_collections(id),
  canvas_profile_id TEXT NOT NULL,
  canvas_course_id TEXT NOT NULL,
  course_id INTEGER NOT NULL REFERENCES courses(id),
  canvas_file_id TEXT NOT NULL
    CHECK (length(canvas_file_id) BETWEEN 1 AND 64 AND canvas_file_id NOT GLOB '*[^0-9]*'),
  status TEXT NOT NULL CHECK (status IN ('STORED','UNCHANGED','SKIPPED','FAILED')),
  reason TEXT,
  display_name TEXT,
  size INTEGER CHECK (size >= 1),
  mime_type TEXT,
  canvas_updated_at TEXT,
  source_version_id INTEGER REFERENCES source_versions(id),
  candidate_id TEXT REFERENCES intake_candidates(candidate_id),
  created_at TEXT NOT NULL,
  UNIQUE (collection_id, canvas_file_id),
  CHECK ((status IN ('STORED','UNCHANGED')) = (source_version_id IS NOT NULL)),
  CHECK ((status IN ('SKIPPED','FAILED')) = (reason IS NOT NULL))
);
CREATE INDEX canvas_files_scope_history ON canvas_files
  (canvas_profile_id, canvas_course_id, course_id, canvas_file_id, id);
