"""R3-4: official activity metadata cannot widen evidence or the locator capability."""

from __future__ import annotations

import io

import pytest
from conftest import gate

from syllva.ephemeral.memory import MemoryEphemeralStore
from syllva.intake.v2 import LocalIntake
from syllva.library.blobs import BlobStore
from syllva.retrieval.service import LocatorNotAuthorized, RetrievalService

from test_v2_canvas_collect import A, M, NOW, Canvas, assignment, item, link, linked, make_sync, module
from test_v2_recording_calendar import configure

pytestmark = pytest.mark.contract


def collect(linked, *, conflicting=False):
    first = [item(1, "2026-09-01", "ExternalTool")]
    second = [item(2, "2026-09-08", "ExternalTool"), item(3, "HW1", "Assignment", content_id=101)]
    if conflicting:
        first.append(item(4, "Also HW1", "Assignment", content_id=101))
    fake = Canvas({A: ([assignment(1)], None), M: ([module(1, "1주차", first), module(2, "2주차", second)], None)})
    assert make_sync(linked, fake).run()[0]["status"] == "COMPLETE"


def support(linked, intake, text, day, *, verified):
    candidate = intake.receive(io.BytesIO(("[00:00:01] " + text + "\n").encode()), display_name="reading.txt")
    assert intake.classify(candidate.candidate_id).state == "NEEDS_REVIEW"
    state = intake.confirm(candidate.candidate_id, course_key="NET", kind="TRANSCRIPT", new_session_held_on=day)
    assert intake.process(candidate.candidate_id).state == "READY"
    if verified:
        gate_id = gate(linked.connection, "VERIFY_MATERIAL", "material", state.material_id, state.material_id)
        linked.connection.execute("INSERT INTO material_usage(material_id, verified, verified_gate_id) "
                                  "SELECT id,1,? FROM materials WHERE material_id=?", (gate_id, state.material_id))
    return state.material_id


def test_exact_current_recording_week_withholds_unsafe_unverified_and_other_week_support(linked):
    configure(linked)
    collect(linked)
    blobs = BlobStore(linked.layout.blobs_dir, linked.layout.tmp_dir)
    intake = LocalIntake(linked.writer(), blobs)
    good = support(linked, intake, "TCP flow control uses a receiving window.", "2026-09-08", verified=True)
    support(linked, intake, "Homework submission answer is option A.", "2026-09-08", verified=True)
    support(linked, intake, "First week course background.", "2026-09-01", verified=True)
    support(linked, intake, "Unverified reading for TCP study.", "2026-09-08", verified=False)
    service = RetrievalService(linked.reader(), blobs, MemoryEphemeralStore())
    package = service.get_activity_context("NET-A01", caller_scope="ui")
    assert package.entity["week"] == 2 and package.entity["official_constraints_usage"] == "NO_ANSWER_GENERATION"
    assert [i.entity_id for i in package.sources] == [good]
    assert package.context_id and service.get_source_chunk(
        package.context_id, str(package.sources[0].locator), caller_scope="ui").entity_id == good
    with pytest.raises(LocatorNotAuthorized):
        service.get_source_chunk(package.context_id, str(package.sources[0].locator), caller_scope="another-ui")
    incomplete = make_sync(linked, Canvas({A: ([], link(A, 3))}))
    assert incomplete.run()[0]["status"] == "INCOMPLETE"
    with pytest.raises(LocatorNotAuthorized):
        service.get_source_chunk(package.context_id, str(package.sources[0].locator), caller_scope="ui")
    assert service.get_activity_context("NET-A01", caller_scope="ui").context_id is None


def test_conflicting_module_weeks_return_activity_metadata_without_locator_power(linked):
    configure(linked)
    collect(linked, conflicting=True)
    blobs = BlobStore(linked.layout.blobs_dir, linked.layout.tmp_dir)
    service = RetrievalService(linked.reader(), blobs, MemoryEphemeralStore())
    package = service.get_activity_context("NET-A01", caller_scope="ui")
    assert package.entity["title"] == "HW1" and package.entity["week"] is None
    assert not package.sources and package.context_id is None
