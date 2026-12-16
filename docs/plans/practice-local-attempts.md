# Local practice: authoring multiple-choice questions

Select an exam that has a current, explicitly confirmed scope. Enter one
question with choices, an answer and an explanation, and choose one exact part
of a local source chunk. The set is sealed for that exam revision. A newly
confirmed scope gets its own set.

The attempt view receives only the prompt and choices before explicit
submission. Unanswered, wrong, and correct are distinct. Every retry creates a
new attempt. When grading a wrong answer, the app can show the one pinned
excerpt, not the entire source. If the notice, ranges, receipt, or source
changes, previous attempt results remain visible, but prior solution or source
content cannot be requested again through that stale scope.

The flow uses local storage and deterministic grading. It does not produce
AI-generated tests, print PDFs, send data to a provider, or treat lecture
coverage as exam scope.

## Refresh and downgrade behavior

A practice question that is still open can be recovered by the same active app
session without returning its answer or explanation. On an uncertain submission
the desktop checks what was saved instead of replaying the submission. A scope
change hides outdated feedback; completed results remain available in their
original app window, including after that window's session is rotated.

Migration 015 is forward-only. A build that does not include 015 refuses the
newer database even if no practice question was created. For an existing
installation, State v2 takes a pre-migration backup. Returning to the old build
requires a **separate restored copy** of that backup; it will not contain any
writes made after the backup, including unrelated semester changes. Keep the
newer database intact rather than treating the old build as a lossless rollback.

## Multi-question mock exams

On a confirmed exam without a saved practice set, use **문항 추가** to stage
questions and **문제 세트 저장** to save them together. The local pilot
accepts up to ten questions within the existing set storage limit. Every
question needs its own exact source selection from the confirmed exam.
One saved set per revision is still the rule; existing one-question sets
and submissions are not replaced or rewritten.

Manual entries can be mixed with drafts pasted one at a time. Preview the
selected excerpt, review the returned JSON, explicitly fill the empty form,
check the wording and answer, then stage that question. Staging is local to
the editor until the separate save. If saving is refused, use **꺼내서 수정**
to move a question back to the form or remove it and review a new draft.
Editing does not transfer a draft to another source.

For `POST /api/study/practice/{exam}/author`, one question still uses the
flat form with `revision` and an optional `draft_basis`. A batch is exactly
`{revision, questions: [...]}` (2–10 items); only the reviewed items carry
their own `draft_basis` alongside their exact `locator`. A batch-wide basis
is invalid. Each supplied basis must match the current session, confirmation
and source chunk in the same transaction before any insert. Bases are not
stored. They guard reviewed source selection, not the provenance of manually
entered text. The learner projection is unchanged.

Choices can be left blank. A submission grades the whole set atomically
and records question outcomes separately. The desktop shows the score,
each selection and outcome, and, while proof stays current, answer
explanations and exact excerpts for wrong answers. An obsolete scope
leaves the score and selections available but not the answer key,
explanations, or excerpts. Retrying creates a different attempt.

This does not introduce model-generated exams, PDF export, or changes
to how exam scope is confirmed.
