"""Save supported files from a complete Canvas collection to the local library."""

from __future__ import annotations

import io
import json
import time
from collections.abc import Callable, Mapping
from typing import Any

from syllva.canvas import http
from syllva.canvas.attachments import (
    AttachmentError,
    FileContent,
    FileReader,
    read_file,
    references,
)
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobError
from syllva.state.v2.ownership import Actor, Owner
from syllva.state.v2.writer import StateWriter

MAX_FILES_PER_COURSE = 20
ARCHIVE_SECONDS = 45.0

_SCOPE = ("canvas_course_id", "profile_id", "profile_generation", "link_generation")
_SKIPPED = frozenset({"FILE_LOCKED", "FILE_BAD_NAME", "FILE_SIZE_UNSUPPORTED", "FILE_TYPE_UNSUPPORTED"})


class CanvasArchive:
    def __init__(self, writer: StateWriter, intake: LocalIntake, *, kick: Callable[[], None] = lambda: None,
                 open_reader: Callable[..., Any] = http.open_canvas_connection,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._writer = writer
        self._intake = intake
        self._kick = kick
        self._open_reader = open_reader
        self._monotonic = monotonic

    def archive(self, link: Mapping[str, Any], collection_id: int, collected: Mapping[str, list[dict[str, Any]]],
                token: str, *, current: Callable[[], bool], now: Callable[[], str]) -> None:
        refs = references(collected)
        if not refs or not current():
            return
        cid, pid, local = str(link["canvas_course_id"]), str(link["profile_id"]), int(link["course_id"])
        counts = self._writer.query(
            "SELECT canvas_file_id, max(id) AS last FROM canvas_files "
            "WHERE canvas_profile_id = ? AND canvas_course_id = ? AND course_id = ? GROUP BY canvas_file_id",
            (pid, cid, local),
        )
        order = {r["canvas_file_id"]: int(r["last"]) for r in counts}
        file_hosts = tuple(json.loads(link["file_hosts"]))
        stop_at = self._monotonic() + ARCHIVE_SECONDS
        scope = {key: str(link[key]) for key in _SCOPE}

        def live() -> bool:
            return current() and self._writer.query_one(
                "SELECT 1 FROM canvas_profile WHERE id = 1 AND generation = ? AND file_hosts = ?",
                (scope["profile_generation"], link["file_hosts"]),
            ) is not None

        def save(fid: str, **values: Any) -> None:
            self._writer.insert(Owner.SYSTEM, Actor.CANVAS_COLLECTOR, "canvas_files", {
                "collection_id": collection_id, "canvas_profile_id": pid, "canvas_course_id": cid,
                "course_id": local, "canvas_file_id": fid, "created_at": now(), **values,
            })

        def attempt(reader: FileReader, fid: str) -> None:
            content: FileContent
            try:
                content = read_file(reader, cid, refs[fid], token, max_bytes=self._intake.config.max_bytes,
                                    file_hosts=file_hosts, current=live, monotonic=self._monotonic,
                                    stop_at=stop_at)
            except (AttachmentError, http.CanvasCheckError) as exc:
                reason = exc.code if isinstance(exc, http.CanvasCheckError) else str(exc)
                with self._writer.transaction():
                    if live():
                        save(fid, status="SKIPPED" if reason in _SKIPPED else "FAILED", reason=reason)
                return
            meta = content.metadata
            fields = {"display_name": meta.display_name, "size": meta.size, "mime_type": meta.mime_type,
                      "canvas_updated_at": meta.updated_at}
            # Identity belongs to a proven Canvas file and local course, not a title or bare ID.
            with self._writer.transaction():
                if not live():
                    return
                previous = self._writer.query_one(
                    "SELECT v.id AS source_version_id, COALESCE(a.applied_candidate_id, cf.candidate_id) AS candidate_id, "
                    "cf.canvas_updated_at, v.blob_sha256 FROM canvas_files cf "
                    "LEFT JOIN canvas_revision_acceptances a ON a.archived_candidate_id = cf.candidate_id "
                    "JOIN source_versions v ON v.id = COALESCE(a.applied_version_id, cf.source_version_id) "
                    "WHERE cf.canvas_profile_id = ? AND cf.canvas_course_id = ? AND cf.course_id = ? "
                    "AND cf.canvas_file_id = ? ORDER BY cf.id DESC LIMIT 1", (pid, cid, local, fid),
                )
                if previous is not None and previous["blob_sha256"] == content.sha256:
                    # Renaming or relabeling previously archived bytes is not a new PDF archive.
                    try:
                        healthy = self._intake.blobs.verify(content.sha256)
                    except BlobError:
                        healthy = None
                    if healthy is True:
                        save(fid, status="UNCHANGED", source_version_id=previous["source_version_id"],
                             candidate_id=previous["candidate_id"], **fields)
                        return
                    if healthy is False:
                        save(fid, status="FAILED", reason="ARCHIVE_BLOB_CORRUPT", **fields)
                        return
                    # The provider again supplied exactly the previously archived bytes.
                    # Restore a missing blob without creating a new library revision.
                    self._intake.blobs.put_bytes(content.data)
                    save(fid, status="STORED", source_version_id=previous["source_version_id"],
                         candidate_id=previous["candidate_id"], **fields)
                    return
                pdf_change = None
                if meta.mime_type == "application/pdf":
                    previous_pdf = self._writer.query_one(
                        "SELECT v.blob_sha256 FROM canvas_files cf JOIN source_versions v ON v.id=cf.source_version_id "
                        "WHERE cf.canvas_profile_id=? AND cf.canvas_course_id=? AND cf.course_id=? AND cf.canvas_file_id=? "
                        "AND cf.mime_type='application/pdf' AND cf.status IN ('STORED','UNCHANGED') "
                        "ORDER BY cf.id DESC LIMIT 1", (pid, cid, local, fid),
                    )
                    if previous_pdf is None:
                        pdf_change = "NEW_LOCAL_PDF"
                    elif previous_pdf["blob_sha256"] != content.sha256:
                        pdf_change = "REVISED_PDF"
            review = "CANVAS_REVISION_REVIEW" if previous is not None else None
            prior_stamp = previous["canvas_updated_at"] if previous is not None else None
            revision_proven = bool(prior_stamp and meta.updated_at and meta.updated_at > prior_stamp)

            def receipt(candidate_id: str, version: int | None) -> None:
                if version is None:
                    save(fid, status="FAILED", reason="INTAKE_REJECTED", **fields)
                else:
                    save(fid, status="STORED", source_version_id=version, candidate_id=candidate_id, change_kind=pdf_change, **fields)

            if self._intake.store_canvas_receipt(
                scope=scope, course_hint=str(link["course_key"]), current=live, write_receipt=receipt,
                stream=io.BytesIO(content.data), display_name=meta.display_name, mime_type=meta.mime_type,
                review_reason=review, now=now(),
                previous_candidate=previous["candidate_id"] if previous is not None else None,
                previous_version=previous["source_version_id"] if previous is not None else None,
                revision_proven=revision_proven,
            ):
                self._kick()

        # Open per file so the HTTP request budget and pinned origin cannot span the whole course;
        # cap the whole pass as well. Prioritize files least recently checked on later syncs.
        for fid in sorted(refs, key=lambda key: (order.get(key, 0), key))[:MAX_FILES_PER_COURSE]:
            if not live() or self._monotonic() >= stop_at:
                break
            try:
                with self._open_reader(str(link["origin"])) as reader:
                    attempt(reader, fid)
            except http.CanvasCheckError as exc:
                with self._writer.transaction():
                    if live():
                        save(fid, status="FAILED", reason=exc.code)
