-- Preserve 004/005 checksums. Scope identities before applying anything new.
-- Empty/NULL scope on pre-006 rows means the provider identity is unknown.
ALTER TABLE canvas_profile ADD COLUMN generation TEXT NOT NULL DEFAULT '';
UPDATE canvas_profile SET generation = lower(hex(randomblob(16)));
CREATE TRIGGER canvas_profile_generation_insert AFTER INSERT ON canvas_profile
BEGIN
  UPDATE canvas_profile SET generation = lower(hex(randomblob(16))) WHERE id = NEW.id;
END;
CREATE TRIGGER canvas_profile_generation_rotate AFTER UPDATE OF token_state, token_set_at ON canvas_profile
BEGIN
  UPDATE canvas_profile SET generation = lower(hex(randomblob(16))) WHERE id = NEW.id;
END;

ALTER TABLE canvas_courses ADD COLUMN generation TEXT NOT NULL DEFAULT '';
UPDATE canvas_courses SET generation = lower(hex(randomblob(16)));
CREATE TRIGGER canvas_course_generation_insert AFTER INSERT ON canvas_courses
BEGIN
  UPDATE canvas_courses SET generation = lower(hex(randomblob(16))) WHERE id = NEW.id;
END;

ALTER TABLE canvas_collections ADD COLUMN profile_generation TEXT;
ALTER TABLE canvas_collections ADD COLUMN link_generation TEXT;

ALTER TABLE activities ADD COLUMN canvas_profile_id TEXT
  CHECK (canvas_profile_id IS NULL OR (length(canvas_profile_id) = 33 AND substr(canvas_profile_id, 1, 1) = 'c'));
ALTER TABLE activities ADD COLUMN canvas_course_id TEXT
  CHECK ((canvas_profile_id IS NULL AND canvas_course_id IS NULL) OR
         (canvas_profile_id IS NOT NULL AND canvas_course_id IS NOT NULL AND
          length(canvas_course_id) BETWEEN 1 AND 64 AND canvas_course_id NOT GLOB '*[^0-9]*'
          AND origin = 'CANVAS' AND canvas_assignment_id IS NOT NULL));
DROP INDEX activities_canvas_assignment;
CREATE UNIQUE INDEX activities_canvas_assignment_scope
  ON activities(canvas_profile_id, canvas_course_id, course_id, canvas_assignment_id)
  WHERE canvas_profile_id IS NOT NULL;

-- The original inline UNIQUE cannot be dropped. Rebuild only the mirror, keeping
-- old records intact in an unattributed namespace that the collector never uses.
CREATE TABLE canvas_items_scoped (
  id INTEGER PRIMARY KEY,
  canvas_profile_id TEXT NOT NULL CHECK (canvas_profile_id = '' OR
    (length(canvas_profile_id) = 33 AND substr(canvas_profile_id, 1, 1) = 'c')),
  canvas_course_id TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('ASSIGNMENT', 'ANNOUNCEMENT', 'MODULE_ITEM')),
  resource_id TEXT NOT NULL CHECK (length(resource_id) BETWEEN 1 AND 64 AND resource_id NOT GLOB '*[^0-9]*'),
  title TEXT NOT NULL,
  module_name TEXT,
  week INTEGER CHECK (week IS NULL OR week >= 1),
  item_type TEXT,
  due_at TEXT,
  canvas_updated_at TEXT,
  attachment_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(attachment_json) AND json_type(attachment_json) = 'array'),
  active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  UNIQUE (canvas_profile_id, canvas_course_id, kind, resource_id)
);
INSERT INTO canvas_items_scoped(id,canvas_profile_id,canvas_course_id,kind,resource_id,title,module_name,week,
  item_type,due_at,canvas_updated_at,attachment_json,active,first_seen_at,last_seen_at)
SELECT id,'',canvas_course_id,kind,resource_id,title,module_name,week,item_type,due_at,canvas_updated_at,
  attachment_json,active,first_seen_at,last_seen_at FROM canvas_items;
DROP TABLE canvas_items;
ALTER TABLE canvas_items_scoped RENAME TO canvas_items;
CREATE TRIGGER canvas_items_no_delete BEFORE DELETE ON canvas_items
BEGIN
  SELECT RAISE(ABORT, 'CANVAS_ITEM_DELETE');
END;
