# Native confirmation of a local exam scope

This R5 slice confirms an explicit local exam-scope draft. It does not
determine the instructor's exam coverage or generate or grade questions.

- The frozen §6.2 material-hash fingerprint and §6.5
  `{exam_id, material_ids[]}` envelope are unchanged. The Core constructs the
  native summary from the newest explicit draft. The summary includes the
  revision, notice label, every page/second range and its material/version,
  and the full canonical draft-basis digest. The existing request hash and
  Shell MAC already bind that summary. Draft input cannot supply either the
  hash or dialog text.
- Before issuing a nonce and again inside the writer's outer commit
  transaction, Core resolves the newest immutable draft, validates current,
  complete source and derivative identity and verifies the bounded chunk
  index. If the notice or ranges change without source-byte changes, the new
  revision changes the authenticated summary. A stale draft cannot commit.
- Native confirmation writes the gate log, protected exam fields, and a
  unique immutable receipt referencing the exact draft in one transaction.
  The old bit and receipt are not a claim about a newer draft. A replacement,
  incompatible derivative, bad index or changed range leaves no current
  confirmation. Headless mode still cannot confirm.

Actual platform-native review is separate from the synthetic Core/Shell
protocol and browser-control tests. No AI calls, scope inference, tests or
grades are produced by this change.
