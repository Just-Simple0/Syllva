"""Ownership and write-permission rules (design §2 I2-I4, implementation spec §5.1).

This module is the single table of who may write what. ``StateWriter`` enforces
it; the schema triggers are the last line of defence behind it.
"""

from __future__ import annotations

from enum import StrEnum


class Owner(StrEnum):
    SOURCE = "SOURCE"
    AI = "AI"
    USER = "USER"
    CATALOG = "CATALOG"  # academic structure: courses, sessions, materials, ... (not agent-writable)
    SYSTEM = "SYSTEM"  # processing bookkeeping: jobs, checkpoints, allocations, blob refs
    SETTINGS = "SETTINGS"  # the user's connections (Canvas profile, course links); never secrets (R3-1)


class Actor(StrEnum):
    INGESTER = "INGESTER"
    CORE_AGENT_OUTPUT = "CORE_AGENT_OUTPUT"
    UI_USER = "UI_USER"
    SYSTEM_MIGRATION = "SYSTEM_MIGRATION"
    CANVAS_COLLECTOR = "CANVAS_COLLECTOR"  # the Canvas sync and connection recovery (R3-2); see ACTOR_TABLES


TABLE_OWNERS: dict[str, Owner] = {
    "blobs": Owner.SOURCE,
    "source_files": Owner.SOURCE,
    "source_versions": Owner.SOURCE,
    "derivatives": Owner.SOURCE,
    "ai_artifacts": Owner.AI,
    "artifact_bases": Owner.AI,
    "artifact_citations": Owner.AI,
    "user_notes": Owner.USER,
    "consolidated_note_sections": Owner.USER,
    "courses": Owner.CATALOG,
    "course_aliases": Owner.CATALOG,
    "sessions": Owner.CATALOG,
    "session_coverage": Owner.CATALOG,
    "materials": Owner.CATALOG,
    "material_usage": Owner.CATALOG,
    "activities": Owner.CATALOG,
    "exams": Owner.CATALOG,
    "exam_scope_drafts": Owner.CATALOG,
    "practice_sets": Owner.CATALOG,
    "practice_attempts": Owner.CATALOG,
    "practice_question_results": Owner.CATALOG,
    "intake_candidates": Owner.CATALOG,  # intake review queue (spec §11): ingester + the user's confirmation
    "blob_refs": Owner.SYSTEM,
    "jobs": Owner.SYSTEM,
    "processing_records": Owner.SYSTEM,
    "checkpoints": Owner.SYSTEM,
    "entity_allocations": Owner.SYSTEM,
    "canvas_profile": Owner.SETTINGS,
    "canvas_courses": Owner.SETTINGS,
    "canvas_items": Owner.SOURCE,  # what Canvas showed (a mirror; no AI output or citation points at it)
    "canvas_collections": Owner.SYSTEM,
    "canvas_inbox_baselines": Owner.SYSTEM,
    "canvas_files": Owner.SYSTEM,
    "recording_calendar": Owner.SYSTEM,
    "canvas_revision_acceptances": Owner.CATALOG,
}

# Tables whose rows may be deleted (through ``StateWriter.delete``): connection settings only.
DELETABLE_TABLES = frozenset({"canvas_profile", "canvas_courses"})

# Tables no generic write may touch: the Human-Proof audit trail is written only
# by the gate commit path (R2), and schema bookkeeping only by the migrator.
GATE_ONLY_TABLES = frozenset({"human_gate_log", "human_gate_uses", "exam_scope_confirmations"})
# user_edits is written only by StateWriter itself when a USER row is edited.
UNWRITABLE_TABLES = GATE_ONLY_TABLES | {"schema_migrations", "user_edits"}

# Identifiers that gates and references point at; never updated after insert.
IMMUTABLE_COLUMNS: dict[str, frozenset[str]] = {
    "materials": frozenset({"material_id", "source_file_id"}),
    "material_usage": frozenset({"material_id"}),
    "exams": frozenset({"exam_id"}),
    "activities": frozenset({"activity_id", "course_id", "origin", "canvas_assignment_id",
                              "canvas_profile_id", "canvas_course_id"}),
    "user_notes": frozenset({"note_id"}),
    "courses": frozenset({"course_key", "infer_display_name"}),
    "sessions": frozenset({"session_id"}),
    "session_coverage": frozenset({"id", "session_id", "material_id", "source_version_id", "unit",
                                   "first_at", "last_at", "created_at"}),
    "source_files": frozenset({"source_id"}),
    "intake_candidates": frozenset({"candidate_id", "channel", "source_version_id", "size_bytes", "replaces_material"}),
    "canvas_profile": frozenset({"profile_id", "origin", "user_id", "generation"}),
    "canvas_courses": frozenset({"canvas_course_id", "course_id", "generation", "term_starts_on", "term_ends_on"}),
    "canvas_items": frozenset({"canvas_profile_id", "canvas_course_id", "kind", "resource_id", "first_seen_at"}),
    "canvas_inbox_baselines": frozenset({"profile_id", "generation"}),
    "canvas_collections": frozenset({"canvas_course_id", "started_at", "profile_generation", "link_generation"}),
}

# Human-only columns (design §5.5). Only the gate commit path may set them.
HUMAN_ONLY_COLUMNS: dict[str, frozenset[str]] = {
    "material_usage": frozenset({"verified", "verified_gate_id"}),
    "exams": frozenset({"scope_confirmed", "scope_gate_id"}),
    "activities": frozenset({"submission_status", "submission_gate_id"}),
    "user_notes": frozenset({"adopted_from_artifact_id", "adopt_gate_id"}),
}

# Spec §5.1 matrix, with CATALOG/SYSTEM made explicit.
#   SOURCE  <- INGESTER (create only)
#   AI      <- CORE_AGENT_OUTPUT (create only; content is validated before, spec §8.7)
#   USER    <- UI_USER (explicit edits, history kept)
#   CATALOG <- INGESTER, UI_USER
#   SYSTEM  <- INGESTER
#   SETTINGS <- UI_USER (the user's own connection), CANVAS_COLLECTOR (start-up cleanup of an
#               interrupted PENDING token intent only; R3 plan §6.1)
#   CANVAS_COLLECTOR is further limited by ACTOR_TABLES / ACTOR_COLUMNS (R3 plan §6.2).
#   SYSTEM_MIGRATION may write every owner (still not human-only columns or gate tables).
ALLOWED: dict[Owner, frozenset[Actor]] = {
    Owner.SOURCE: frozenset({Actor.INGESTER, Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    Owner.AI: frozenset({Actor.CORE_AGENT_OUTPUT, Actor.SYSTEM_MIGRATION}),
    Owner.USER: frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
    Owner.CATALOG: frozenset({Actor.INGESTER, Actor.UI_USER, Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    Owner.SYSTEM: frozenset({Actor.INGESTER, Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    Owner.SETTINGS: frozenset({Actor.UI_USER, Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
}

# An actor limited to some tables (whatever the owner matrix allows).
ACTOR_TABLES: dict[Actor, frozenset[str]] = {
    Actor.CANVAS_COLLECTOR: frozenset({"canvas_items", "canvas_collections", "canvas_inbox_baselines", "activities",
                                       "canvas_profile", "canvas_courses", "canvas_files", "recording_calendar", "intake_candidates"}),
}
# A table only some actors may write (whatever the owner matrix allows).
TABLE_WRITERS: dict[str, frozenset[Actor]] = {
    "session_coverage": frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
    "exam_scope_drafts": frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
    "practice_sets": frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
    "practice_attempts": frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
    "practice_question_results": frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
    "canvas_items": frozenset({Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    "canvas_collections": frozenset({Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    "canvas_inbox_baselines": frozenset({Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    "canvas_files": frozenset({Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    "recording_calendar": frozenset({Actor.CANVAS_COLLECTOR, Actor.SYSTEM_MIGRATION}),
    "canvas_revision_acceptances": frozenset({Actor.UI_USER, Actor.SYSTEM_MIGRATION}),
}
# Columns an actor may set on a table: (insert, update). The collector's activity updates
# are further limited to origin='CANVAS' rows by StateWriter (R3 plan §6.2).
ACTOR_COLUMNS: dict[tuple[Actor, str], tuple[frozenset[str], frozenset[str]]] = {
    (Actor.UI_USER, "consolidated_note_sections"): (
        frozenset({"exam_row_id", "section", "revision", "draft_id", "gate_id", "title", "body", "change_reason", "citation_json"}),
        frozenset(),
    ),
    (Actor.UI_USER, "practice_sets"): (
        frozenset({"draft_id", "gate_id", "question_json", "created_at"}), frozenset(),
    ),
    (Actor.UI_USER, "practice_question_results"): (
        frozenset({"attempt_id", "results_json"}), frozenset(),
    ),
    (Actor.UI_USER, "practice_attempts"): (
        frozenset({"attempt_id", "set_id", "window_digest", "session_digest", "retry_of", "started_at"}),
        frozenset({"submitted_at", "selected_choice", "outcome"}),
    ),
    (Actor.UI_USER, "exam_scope_drafts"): (
        frozenset({"exam_row_id", "revision", "title", "notice_revision", "ranges_json", "basis_hash", "created_at"}),
        frozenset(),
    ),
    (Actor.UI_USER, "session_coverage"): (
        frozenset({"session_id", "material_id", "source_version_id", "unit", "first_at", "last_at", "created_at"}),
        frozenset({"revoked_at"}),
    ),
    (Actor.CANVAS_COLLECTOR, "canvas_inbox_baselines"): (
        frozenset({"profile_id", "generation", "state"}),
        frozenset({"state", "snapshot_json", "last_complete_json", "previous_changes_json"}),
    ),
    (Actor.CANVAS_COLLECTOR, "activities"): (
        frozenset({"activity_id", "course_id", "title", "due_at", "created_at", "origin", "canvas_assignment_id",
                   "canvas_updated_at", "updated_at", "canvas_profile_id", "canvas_course_id"}),
        frozenset({"title", "due_at", "canvas_updated_at", "updated_at"}),
    ),
    (Actor.CANVAS_COLLECTOR, "intake_candidates"): (
        frozenset({"candidate_id", "channel", "display_name", "mime_type", "size_bytes", "source_version_id",
                   "state", "replaces_material", "created_at", "updated_at"}),
        frozenset({"state", "updated_at", "material_id"}),
    ),
    (Actor.CANVAS_COLLECTOR, "recording_calendar"): (
        frozenset({"collection_id", "canvas_resource_id", "held_on", "week"}), frozenset(),
    ),
    (Actor.CANVAS_COLLECTOR, "canvas_files"): (frozenset({
        "collection_id", "canvas_profile_id", "canvas_course_id", "course_id", "canvas_file_id", "status",
        "reason", "display_name", "size", "mime_type", "canvas_updated_at", "source_version_id", "candidate_id",
        "created_at", "change_kind",
    }), frozenset()),
    (Actor.CANVAS_COLLECTOR, "canvas_profile"): (frozenset(), frozenset({"token_state", "token_set_at"})),
}


def may_write(table: str, actor: Actor) -> bool:
    """The owner matrix narrowed by ACTOR_TABLES and TABLE_WRITERS."""

    if actor not in ALLOWED[owner_of(table)]:
        return False
    if actor in ACTOR_TABLES and table not in ACTOR_TABLES[actor]:
        return False
    return table not in TABLE_WRITERS or actor in TABLE_WRITERS[table]

# SOURCE and AI rows are never rewritten: AI output is never relabelled and
# source content changes arrive as new source_versions (design §4.4).
INSERT_ONLY_OWNERS = frozenset({Owner.SOURCE, Owner.AI})
# Bookkeeping columns on SOURCE tables that the ingester may update in place.
SOURCE_MUTABLE_COLUMNS: dict[str, frozenset[str]] = {
    "source_files": frozenset({"deleted_at", "display_name"}),
    # the Canvas mirror follows Canvas; identity columns are immutable (IMMUTABLE_COLUMNS)
    "canvas_items": frozenset({"title", "module_name", "week", "item_type", "due_at", "canvas_updated_at",
                               "attachment_json", "active", "last_seen_at", "linked_assignment_id"}),
}


def owner_of(table: str) -> Owner:
    try:
        return TABLE_OWNERS[table]
    except KeyError:
        raise KeyError(f"unknown or unwritable table: {table}") from None


# Material processing status transitions (design §2 I3). PARTIAL never goes to READY.
STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "PENDING": frozenset({"PROCESSING", "FAILED"}),
    "PROCESSING": frozenset({"READY", "PARTIAL", "NEEDS_REVIEW", "FAILED"}),
    "READY": frozenset({"PENDING"}),
    "PARTIAL": frozenset({"PENDING", "PROCESSING", "NEEDS_REVIEW", "FAILED"}),
    "NEEDS_REVIEW": frozenset({"PENDING", "FAILED"}),
    "FAILED": frozenset({"PENDING"}),
}


# Intake candidate states (spec §11.2). The schema holds the same pairs in the
# read-only intake_state_transitions table and rejects any other change; this copy
# lets the writer refuse early with a clear error. A contract test keeps them equal.
INTAKE_TRANSITIONS: dict[str, frozenset[str]] = {
    "RECEIVED": frozenset({"CLASSIFYING", "CONFIRMED", "AUTO_CONFIRMED"}),  # direct confirmation only for a replacement
    "CLASSIFYING": frozenset({"NEEDS_REVIEW", "AUTO_CONFIRMED", "RECEIVED"}),
    "NEEDS_REVIEW": frozenset({"CONFIRMED", "DISMISSED"}),
    "AUTO_CONFIRMED": frozenset({"PROCESSING", "QUEUED"}),
    "CONFIRMED": frozenset({"PROCESSING", "QUEUED"}),
    "QUEUED": frozenset({"PROCESSING"}),
    "PROCESSING": frozenset({"READY", "PARTIAL", "FAILED", "QUEUED"}),
    "READY": frozenset({"QUEUED"}),
    "PARTIAL": frozenset({"QUEUED"}),
    "FAILED": frozenset({"QUEUED"}),
    "DUPLICATE": frozenset({"DISMISSED"}),
    "UNSUPPORTED": frozenset({"DISMISSED"}),
    "DISMISSED": frozenset(),
}
INTAKE_INITIAL_STATES = frozenset({"RECEIVED", "DUPLICATE", "UNSUPPORTED"})
# The user confirms (NEEDS_REVIEW -> CONFIRMED) and dismisses; everything else is processing.
INTAKE_USER_TRANSITIONS = frozenset({("NEEDS_REVIEW", "CONFIRMED"), ("NEEDS_REVIEW", "DISMISSED"), ("RECEIVED", "CONFIRMED"),
                                     ("DUPLICATE", "DISMISSED"), ("UNSUPPORTED", "DISMISSED")})


def can_transition(old: str, new: str) -> bool:
    return old == new or new in STATUS_TRANSITIONS.get(old, frozenset())
