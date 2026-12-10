-- An append-only proof linking one native gate receipt to one exact immutable scope draft.
CREATE TABLE exam_scope_confirmations (
    gate_id INTEGER PRIMARY KEY REFERENCES human_gate_log(id),
    exam_row_id INTEGER NOT NULL REFERENCES exams(id),
    draft_id INTEGER NOT NULL UNIQUE REFERENCES exam_scope_drafts(id)
);
CREATE TRIGGER exam_scope_confirmation_match BEFORE INSERT ON exam_scope_confirmations
BEGIN
    SELECT RAISE(ABORT, 'EXAM_SCOPE_PROOF_MISMATCH') WHERE NOT EXISTS (
        SELECT 1 FROM exams e JOIN exam_scope_drafts d ON d.exam_row_id=e.id
        JOIN human_gate_log g ON g.id=NEW.gate_id
        JOIN human_gate_uses u ON u.gate_id=g.id
        WHERE e.id=NEW.exam_row_id AND e.scope_confirmed=1 AND e.scope_gate_id=g.id
          AND d.id=NEW.draft_id AND g.action='CONFIRM_EXAM_SCOPE' AND g.target_kind='exam' AND g.target_id=e.exam_id
          AND u.used_by='exams:' || e.exam_id
          AND NOT EXISTS (SELECT 1 FROM exam_scope_drafts newer WHERE newer.exam_row_id=e.id AND newer.revision>d.revision)
    );
END;
CREATE TRIGGER exam_scope_confirmations_no_update BEFORE UPDATE ON exam_scope_confirmations
BEGIN SELECT RAISE(ABORT, 'EXAM_SCOPE_PROOF_IMMUTABLE'); END;
CREATE TRIGGER exam_scope_confirmations_no_delete BEFORE DELETE ON exam_scope_confirmations
BEGIN SELECT RAISE(ABORT, 'EXAM_SCOPE_PROOF_IMMUTABLE'); END;
