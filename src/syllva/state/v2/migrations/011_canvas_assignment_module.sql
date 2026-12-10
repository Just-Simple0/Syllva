-- A course module may explicitly reference a Canvas assignment. A due date,
-- similarly numbered material, or mere position is not week evidence.
ALTER TABLE canvas_items ADD COLUMN linked_assignment_id TEXT
  CHECK (linked_assignment_id IS NULL OR
    (kind = 'MODULE_ITEM' AND item_type = 'Assignment' AND
     length(linked_assignment_id) BETWEEN 1 AND 64 AND linked_assignment_id NOT GLOB '*[^0-9]*'));
