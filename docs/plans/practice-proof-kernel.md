# Local objective practice foundation

The executable kernel accepts a finite manually authored question set. Each
question points at one exact chunk part, inside one explicitly confirmed exam
range. The backend supplies the newest native confirmation receipt and verified
local source/derivative records, not a browser-provided scope or an old
confirmation boolean.

A pending attempt exposes question IDs, question text, and choice text only.
Correct answers, explanations, and internal evidence are not part of this
projection. The submit transition is atomic, distinguishes unanswered from
wrong, and does not overwrite an earlier result. A retry has a distinct ID and
references a submitted attempt. Source/version or scope changes prevent a new
attempt and prevent re-opening evidence, but the attempt results remain.

This PR connects the kernel to the verified local scope projection and does not
yet expose an HTTP route, persist practice sets or attempts, or display an exam
attempt in the desktop app. A subsequent adapter must re-derive the scope
inside its state transaction, authorize the current session on every attempt,
and serialize only the intended safe projections.
