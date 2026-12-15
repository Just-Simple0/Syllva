# Operations and Recovery

[한국어](operations.ko.md) · [Operator Guide](README.md)

## Normal inspection

Start with:

```bash
syllva doctor
syllva status
syllva jobs --limit 20
```

Then run bounded work deliberately:

```bash
syllva sync --max-jobs 20
syllva process --max-jobs 20
syllva run --max-jobs 20
```

Use `syllva retry <job-id>` only after you understand why the job failed. `syllva reprocess <entity-id>` is an explicit operator action and should not be used to hide uncertain external state.

## Single active worker

Worker mutation commands share a local single-active-worker lock. If a second process reports that another worker is active, do not bypass the lock to make progress. Investigate the existing owner/process first.

This lock is local process safety, not a distributed lease.

## Schedulers

The repository includes:

- `deployment/macos/com.syllva.uls.plist`
- `deployment/windows/uls-task.xml`

Edit absolute paths and validate manual `syllva run` behavior before registering a scheduler. Scheduled processes may not inherit your interactive shell environment, so credential availability must be handled deliberately through private OS/service mechanisms.

Do not enable the optional LMS schedule until its separate gates pass.

## Consolidated study notes

Under **Study room · Consolidated notes**, choose a confirmed exam, then enter
the section title, body, reason and a source page or transcript timestamp.
Preview the before and after text, then explicitly save that section.
Other sections and previous revisions are preserved.

If the exam scope or source changes, the old text stays available and the
citation is marked for review. Reconfirm the scope and select current
evidence before saving that section again. The first version supports up to
24 sections per exam and one citation per section. The exam picker and citation
choices can show older exams and later source pages. It does not generate notes
or export PDFs.

## Desktop v2 library backup and recovery

The desktop library stores both `state.sqlite3` and `blobs/` under the
same data directory. The original materials and derived evidence in
`blobs/` are not included in a SQLite snapshot. Saving one archived PDF
also does not back up the library or study history.

1. Quit Syllva and stop any other Core processes writing to this data
   directory. Make a SQLite backup and copy the matching `blobs/` tree
   before allowing writers to resume.
2. Preserve the current data directory. With the same Syllva version,
   place the snapshot as `state.sqlite3` and the matching tree as
   `blobs/` in a separate, empty data directory. Run the test Core under
   a separate OS user with its own credential store, or in a VM that
   does not share the live credential store. Create the restore directory
   and place the copied files under that test user's ownership with
   private permissions; do not change ownership of the original library.
   Point the test Core at that copy with `SYLLVA_DATA_DIR`. The data directory alone does not
   isolate credentials: startup can clean up a pending Canvas profile
   in the OS credential store, even while offline.
3. With external providers disconnected, verify an actual archived PDF,
   a transcript excerpt, and a submitted practice record with its
   evidence. A database-only restore can retain history without the
   files needed to display its evidence.

Keep backup copies private. This procedure does not restore OS
credentials, items that were never archived, or remote provider state.
The following sections cover the older worker-based workflow.

## Backups

Back up together:

- `config.yaml` (without embedded secrets);
- metadata-only `sources.json`;
- SQLite state using a safe SQLite backup mechanism.

Do not assume copying only the main SQLite file while WAL writes are active is a complete backup. Back up credentials separately using OS secret storage, not inside the Syllva archive.

## Restore

1. Stop worker schedulers and MCP processes.
2. Preserve the current state as a separate recovery copy.
3. Restore the selected config/state together.
4. Run `syllva status` and `syllva doctor`.
5. Perform a bounded source/context smoke check.
6. Reconcile Drive/Notion against the restored local provenance before enabling automation.

Restoring an older SQLite database does **not** roll back external providers or human approvals.

## Unknown external outcome

If a provider mutation times out or its response is lost, treat the result as unknown until readback resolves it. Never convert “request returned an error” directly into “the external write definitely did not happen.”

### Review an AI-assisted practice question

Select a confirmed exam and an exact source location in the practice authoring form.
Preview the local drafting prompt; Syllva does not call a model, upload the excerpt,
or copy it automatically. Before moving it to another tool, check whether the
course material may be shared there. Paste the returned single-question JSON
into Syllva, preview it, and optionally fill a blank authoring form. Verify the
question, answer, and evidence yourself before saving. Expired scope, altered
source selection, and a different session cannot publish the linked draft.
The model's output is a draft, not a new source of evidence.

The frozen v2 specification (§11.2 and §16, item 10) leaves legacy external LLM
adapters disabled and defers a managed AI route to a separate design decision.
This workflow does not re-enable those adapters or select a provider.
