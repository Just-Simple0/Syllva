-- Local user-authored sets and attempts. No model output or scope-confirmation writes.
CREATE TABLE practice_sets (
    id INTEGER PRIMARY KEY,
    draft_id INTEGER NOT NULL UNIQUE REFERENCES exam_scope_drafts(id),
    gate_id INTEGER NOT NULL REFERENCES exam_scope_confirmations(gate_id),
    question_json TEXT NOT NULL CHECK(length(question_json) BETWEEN 2 AND 12000),
    created_at TEXT NOT NULL
);
CREATE TRIGGER practice_sets_requires_exact_proof BEFORE INSERT ON practice_sets
BEGIN
    SELECT RAISE(ABORT, 'GATE_PRACTICE_SCOPE_MISMATCH') WHERE NOT EXISTS (
        SELECT 1 FROM exam_scope_confirmations c JOIN exam_scope_drafts d ON d.id=c.draft_id
        JOIN exams e ON e.id=d.exam_row_id
        WHERE c.draft_id=NEW.draft_id AND c.gate_id=NEW.gate_id AND e.scope_gate_id=c.gate_id
          AND e.scope_confirmed=1 AND NOT EXISTS (SELECT 1 FROM exam_scope_drafts n
             WHERE n.exam_row_id=e.id AND n.revision>d.revision)
    );
END;
CREATE TRIGGER practice_sets_no_update BEFORE UPDATE ON practice_sets
BEGIN SELECT RAISE(ABORT, 'PRACTICE_SET_IMMUTABLE'); END;
CREATE TRIGGER practice_sets_no_delete BEFORE DELETE ON practice_sets
BEGIN SELECT RAISE(ABORT, 'PRACTICE_SET_IMMUTABLE'); END;

CREATE TABLE practice_attempts (
    attempt_id TEXT PRIMARY KEY CHECK (length(attempt_id)=32 AND attempt_id NOT GLOB '*[^0-9a-f]*'),
    set_id INTEGER NOT NULL REFERENCES practice_sets(id),
    session_digest TEXT NOT NULL CHECK (length(session_digest)=64 AND session_digest NOT GLOB '*[^0-9a-f]*'),
    retry_of TEXT REFERENCES practice_attempts(attempt_id),
    started_at TEXT NOT NULL,
    submitted_at TEXT,
    selected_choice INTEGER CHECK (selected_choice BETWEEN 0 AND 7),
    outcome TEXT CHECK (outcome IN ('UNANSWERED','WRONG','CORRECT')),
    CHECK ((submitted_at IS NULL) = (outcome IS NULL)),
    CHECK ((outcome IN ('WRONG','CORRECT')) = (selected_choice IS NOT NULL)),
    CHECK (outcome IS NOT NULL OR selected_choice IS NULL)
);
CREATE INDEX practice_attempts_set_id ON practice_attempts(set_id);
CREATE TRIGGER practice_retry_same_set BEFORE INSERT ON practice_attempts WHEN NEW.retry_of IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'PRACTICE_RETRY_MISMATCH') WHERE NOT EXISTS (
        SELECT 1 FROM practice_attempts a WHERE a.attempt_id=NEW.retry_of AND a.set_id=NEW.set_id AND a.submitted_at IS NOT NULL
    );
END;
CREATE TRIGGER practice_attempts_once BEFORE UPDATE ON practice_attempts
WHEN OLD.submitted_at IS NOT NULL OR NEW.submitted_at IS NULL
  OR NEW.set_id IS NOT OLD.set_id OR NEW.retry_of IS NOT OLD.retry_of OR NEW.session_digest IS NOT OLD.session_digest
  OR NEW.attempt_id IS NOT OLD.attempt_id OR NEW.started_at IS NOT OLD.started_at
BEGIN SELECT RAISE(ABORT, 'PRACTICE_ATTEMPT_IMMUTABLE'); END;
CREATE TRIGGER practice_attempts_no_delete BEFORE DELETE ON practice_attempts
BEGIN SELECT RAISE(ABORT, 'PRACTICE_ATTEMPT_IMMUTABLE'); END;
