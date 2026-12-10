"""Explicit user statements that source ranges were covered in a local session."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from syllva.domain.errors import SyllvaError
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter


class CoverageRefused(SyllvaError):
    code = "COVERAGE_REFUSED"


class SessionCoverage:
    def __init__(self, writer: StateWriter) -> None:
        self._writer = writer

    def record(self, session_key: str, material_key: str, version: int, unit: str,
               start: int, end: int) -> int:
        """Bind the proposed range to the exact selected source revision in one transaction."""
        if (type(version) is not int or version < 1 or type(start) is not int or type(end) is not int
                or unit not in ("PAGE", "SECOND") or start > end):
            raise CoverageRefused("invalid range or version")
        low, high = (1, 1000000) if unit == "PAGE" else (0, 359999)
        if not low <= start <= end <= high:
            raise CoverageRefused("invalid range bounds")

        with self._writer.transaction():
            target = self._writer.query_one(
                "SELECT s.id AS session_row, m.id AS material_row, v.id AS version_row, v.source_version, m.kind "
                "FROM sessions s JOIN materials m ON m.course_id=s.course_id "
                "JOIN source_files f ON f.id=m.source_file_id JOIN source_versions v ON v.source_file_id=f.id "
                "WHERE s.session_id=? AND m.material_id=? AND f.deleted_at IS NULL AND m.processing_status='READY' "
                "ORDER BY v.source_version DESC LIMIT 1", (session_key, material_key),
            )
            if target is None or target["source_version"] != version:
                raise CoverageRefused("no current material version in this session's course")
            if (unit == "SECOND") != (target["kind"] == "TRANSCRIPT"):
                raise CoverageRefused("use timestamps for transcripts and pages for documents")
            key = (target["session_row"], target["material_row"], target["version_row"], unit, start, end)
            row = self._writer.query_one(
                "SELECT id FROM session_coverage WHERE session_id=? AND material_id=? AND source_version_id=? "
                "AND unit=? AND first_at=? AND last_at=? AND revoked_at IS NULL", key,
            )
            if row is not None:
                return int(row["id"])
            return self._writer.insert(
                Owner.CATALOG, Actor.UI_USER, "session_coverage",
                {**dict(zip(("session_id", "material_id", "source_version_id", "unit", "first_at", "last_at"), key, strict=True)),
                 "created_at": datetime.now(UTC).isoformat(timespec="seconds")},
            )

    def revoke(self, session_key: str, link_id: int) -> bool:
        if type(link_id) is not int or not 1 <= link_id <= (2 ** 63 - 1):
            return False
        with self._writer.transaction():
            found = self._writer.query_one(
                "SELECT cf.id, cf.revoked_at FROM session_coverage cf JOIN sessions s ON s.id=cf.session_id "
                "WHERE s.session_id=? AND cf.id=?", (session_key, link_id),
            )
            if found is None:
                return False
            if found["revoked_at"] is None:
                self._writer.update(Owner.CATALOG, Actor.UI_USER, "session_coverage", {"id": link_id},
                                    {"revoked_at": datetime.now(UTC).isoformat(timespec="seconds")})
            return True

    def sessions(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._writer.query(
            "SELECT s.session_id, s.held_on, c.course_key, c.name AS course_name FROM sessions s "
            "JOIN courses c ON c.id=s.course_id ORDER BY s.held_on DESC, s.session_id LIMIT 251",
        )]

    def materials(self, session_key: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._writer.query(
            "SELECT m.material_id, f.display_name AS title, m.kind, v.source_version "
            "FROM sessions s JOIN materials m ON m.course_id=s.course_id "
            "JOIN source_files f ON f.id=m.source_file_id AND f.deleted_at IS NULL "
            "JOIN source_versions v ON v.id=(SELECT max(n.id) FROM source_versions n WHERE n.source_file_id=f.id) "
            "WHERE s.session_id=? AND m.processing_status='READY' ORDER BY m.material_id LIMIT 251", (session_key,),
        )]

    def ranges(self, session_key: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self._writer.query(
            "SELECT cf.id, m.material_id, f.display_name AS title, v.source_version, cf.unit, cf.first_at, cf.last_at, "
            "CASE WHEN f.deleted_at IS NULL AND m.processing_status='READY' AND NOT EXISTS (SELECT 1 FROM source_versions newer "
            "WHERE newer.source_file_id=f.id AND newer.source_version>v.source_version) THEN 1 ELSE 0 END AS current "
            "FROM session_coverage cf JOIN sessions s ON s.id=cf.session_id JOIN materials m ON m.id=cf.material_id "
            "JOIN source_versions v ON v.id=cf.source_version_id JOIN source_files f ON f.id=v.source_file_id "
            "WHERE s.session_id=? AND cf.revoked_at IS NULL ORDER BY cf.id LIMIT 251", (session_key,),
        )]
