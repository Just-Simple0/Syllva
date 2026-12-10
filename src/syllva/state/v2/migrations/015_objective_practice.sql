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
    attempt_id TEXT PRIMARY KEY NOT NULL CHECK (length(attempt_id)=32 AND attempt_id NOT GLOB '*[^0-9a-f]*'),
    set_id INTEGER NOT NULL REFERENCES practice_sets(id),
    session_digest TEXT NOT NULL CHECK (length(session_digest)=64 AND session_digest NOT GLOB '*[^0-9a-f]*'),
    window_digest TEXT NOT NULL CHECK (length(window_digest)=64 AND window_digest NOT GLOB '*[^0-9a-f]*'),
    retry_of TEXT REFERENCES practice_attempts(attempt_id),
    started_at TEXT NOT NULL,
    submitted_at TEXT,
    selected_choice INTEGER CHECK (selected_choice IS NULL OR (typeof(selected_choice)='integer' AND selected_choice BETWEEN 0 AND 7)),
    outcome TEXT CHECK (outcome IN ('UNANSWERED','WRONG','CORRECT')),
    CHECK ((submitted_at IS NULL) = (outcome IS NULL)),
    CHECK ((outcome IN ('WRONG','CORRECT')) = (selected_choice IS NOT NULL)),
    CHECK (outcome IS NOT NULL OR selected_choice IS NULL)
);
CREATE INDEX practice_attempts_set_id ON practice_attempts(set_id);
CREATE INDEX practice_attempts_submitted_clock ON practice_attempts(submitted_at) WHERE submitted_at IS NOT NULL;
CREATE UNIQUE INDEX practice_one_pending_per_window ON practice_attempts(set_id, window_digest) WHERE submitted_at IS NULL;
CREATE TRIGGER practice_retry_same_set BEFORE INSERT ON practice_attempts WHEN NEW.retry_of IS NOT NULL
BEGIN
    SELECT RAISE(ABORT, 'PRACTICE_RETRY_MISMATCH') WHERE NOT EXISTS (
        SELECT 1 FROM practice_attempts a WHERE a.attempt_id=NEW.retry_of AND a.set_id=NEW.set_id
          AND a.window_digest=NEW.window_digest AND a.submitted_at IS NOT NULL
    );
END;
-- An authenticated window may explicitly start fresh after its session changes.
-- Reuse its unsubmitted slot, never its old identity; completed attempts are immutable.
CREATE TRIGGER practice_replace_old_window_pending BEFORE INSERT ON practice_attempts
WHEN NEW.submitted_at IS NULL AND EXISTS (
    SELECT 1 FROM practice_attempts a WHERE a.set_id=NEW.set_id AND a.window_digest=NEW.window_digest
      AND a.submitted_at IS NULL AND a.session_digest<>NEW.session_digest
)
BEGIN
    UPDATE practice_attempts SET attempt_id=NEW.attempt_id, session_digest=NEW.session_digest,
        retry_of=NEW.retry_of, started_at=NEW.started_at
    WHERE set_id=NEW.set_id AND window_digest=NEW.window_digest AND submitted_at IS NULL
      AND session_digest<>NEW.session_digest;
    SELECT RAISE(IGNORE);
END;

CREATE TRIGGER practice_attempts_once BEFORE UPDATE ON practice_attempts
BEGIN
    SELECT RAISE(ABORT, 'PRACTICE_ATTEMPT_IMMUTABLE')
    WHERE OLD.submitted_at IS NOT NULL OR NEW.set_id IS NOT OLD.set_id OR NEW.window_digest IS NOT OLD.window_digest
       OR (NEW.submitted_at IS NOT NULL AND (
           NEW.attempt_id IS NOT OLD.attempt_id OR NEW.session_digest IS NOT OLD.session_digest
           OR NEW.retry_of IS NOT OLD.retry_of OR NEW.started_at IS NOT OLD.started_at))
       OR (NEW.submitted_at IS NULL AND (
           NEW.attempt_id IS OLD.attempt_id OR NEW.session_digest IS OLD.session_digest));
    SELECT RAISE(ABORT, 'PRACTICE_RETRY_MISMATCH') WHERE NEW.retry_of IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM practice_attempts a WHERE a.attempt_id=NEW.retry_of AND a.set_id=NEW.set_id
          AND a.window_digest=NEW.window_digest AND a.submitted_at IS NOT NULL
    );
END;
CREATE TRIGGER practice_attempts_no_delete BEFORE DELETE ON practice_attempts
BEGIN SELECT RAISE(ABORT, 'PRACTICE_ATTEMPT_IMMUTABLE'); END;
