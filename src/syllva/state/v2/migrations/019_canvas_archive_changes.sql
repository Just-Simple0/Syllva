ALTER TABLE canvas_files ADD COLUMN change_kind TEXT CHECK (
    change_kind IS NULL OR
    (change_kind IN ('NEW_LOCAL_PDF', 'REVISED_PDF') AND status='STORED'
        AND source_version_id IS NOT NULL AND COALESCE(mime_type, '')='application/pdf')
);

CREATE INDEX canvas_files_archive_changes ON canvas_files(collection_id, id) WHERE change_kind IS NOT NULL;
