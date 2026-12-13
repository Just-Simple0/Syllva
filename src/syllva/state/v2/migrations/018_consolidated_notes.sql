CREATE TABLE consolidated_note_sections (
    exam_row_id INTEGER NOT NULL REFERENCES exams(id),
    section INTEGER NOT NULL CHECK (section BETWEEN 1 AND 24),
    revision INTEGER NOT NULL CHECK (revision BETWEEN 1 AND 1000),
    draft_id INTEGER NOT NULL REFERENCES exam_scope_drafts(id),
    gate_id INTEGER NOT NULL REFERENCES human_gate_log(id),
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 120),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 4000),
    change_reason TEXT NOT NULL CHECK (length(change_reason) BETWEEN 1 AND 300),
    citation_json TEXT NOT NULL CHECK (json_valid(citation_json)),
    PRIMARY KEY (exam_row_id, section, revision)
) WITHOUT ROWID;

CREATE TRIGGER consolidated_note_proof BEFORE INSERT ON consolidated_note_sections
BEGIN
    SELECT RAISE(ABORT, 'GATE_NOTE_PROOF_REQUIRED') WHERE NOT EXISTS (
        SELECT 1 FROM exam_scope_confirmations c
        JOIN exams e ON e.id=c.exam_row_id
        JOIN exam_scope_drafts d ON d.id=c.draft_id AND d.exam_row_id=e.id
        WHERE c.exam_row_id=NEW.exam_row_id AND c.draft_id=NEW.draft_id AND c.gate_id=NEW.gate_id
          AND e.scope_confirmed=1 AND e.scope_gate_id=c.gate_id
          AND NOT EXISTS (SELECT 1 FROM exam_scope_drafts n WHERE n.exam_row_id=e.id AND n.revision>d.revision)
    );
    SELECT RAISE(ABORT, 'NOTE_REVISION_REQUIRED') WHERE NEW.revision != 1 + COALESCE((
        SELECT MAX(s.revision) FROM consolidated_note_sections s
        WHERE s.exam_row_id=NEW.exam_row_id AND s.section=NEW.section
    ), 0);
END;

CREATE TRIGGER consolidated_note_no_update BEFORE UPDATE ON consolidated_note_sections
BEGIN SELECT RAISE(ABORT, 'NOTE_REVISION_IMMUTABLE'); END;

CREATE TRIGGER consolidated_note_no_delete BEFORE DELETE ON consolidated_note_sections
BEGIN SELECT RAISE(ABORT, 'NOTE_REVISION_IMMUTABLE'); END;
