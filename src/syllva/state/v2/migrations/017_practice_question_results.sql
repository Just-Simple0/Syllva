-- Immutable per-question outcomes for multi-question submissions.
-- Older single-question attempts remain represented by the original columns.
CREATE TABLE practice_question_results (
    attempt_id TEXT PRIMARY KEY NOT NULL REFERENCES practice_attempts(attempt_id),
    results_json TEXT NOT NULL CHECK (length(results_json) BETWEEN 2 AND 3000)
);
CREATE TRIGGER practice_question_results_submitted BEFORE INSERT ON practice_question_results
BEGIN
    SELECT RAISE(ABORT, 'GATE_PRACTICE_RESULT_REQUIRES_SUBMITTED_MOCK') WHERE NOT EXISTS (
        SELECT 1 FROM practice_attempts a JOIN practice_sets p ON p.id=a.set_id
        WHERE a.attempt_id=NEW.attempt_id AND a.submitted_at IS NOT NULL AND substr(p.question_json, 1, 1)='['
    );
END;
CREATE TRIGGER practice_question_results_no_update BEFORE UPDATE ON practice_question_results
BEGIN SELECT RAISE(ABORT, 'PRACTICE_ATTEMPT_IMMUTABLE'); END;
CREATE TRIGGER practice_question_results_no_delete BEFORE DELETE ON practice_question_results
BEGIN SELECT RAISE(ABORT, 'PRACTICE_ATTEMPT_IMMUTABLE'); END;
