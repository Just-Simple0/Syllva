-- Explicit local exam proposals are append-only. No human-only gate columns change here.
CREATE TABLE exam_scope_drafts (
    id INTEGER PRIMARY KEY,
    exam_row_id INTEGER NOT NULL REFERENCES exams(id),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 80),
    notice_revision TEXT NOT NULL CHECK (length(notice_revision) BETWEEN 1 AND 80),
    ranges_json TEXT NOT NULL CHECK (length(ranges_json) BETWEEN 2 AND 8192),
    basis_hash TEXT NOT NULL CHECK (length(basis_hash) = 64 AND basis_hash NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL,
    UNIQUE (exam_row_id, revision)
);
CREATE TRIGGER exam_scope_drafts_no_update BEFORE UPDATE ON exam_scope_drafts
BEGIN SELECT RAISE(ABORT, 'EXAM_DRAFT_IMMUTABLE'); END;
CREATE TRIGGER exam_scope_drafts_no_delete BEFORE DELETE ON exam_scope_drafts
BEGIN SELECT RAISE(ABORT, 'EXAM_DRAFT_IMMUTABLE'); END;
