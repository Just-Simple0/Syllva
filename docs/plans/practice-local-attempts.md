# Local practice: one manually authored multiple-choice question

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
