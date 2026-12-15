# Canvas Inbox catch-up

The desktop reconnect briefing has a separate, account-wide Canvas Inbox summary, even with no linked courses. It describes newly visible or changed conversations in the default, non-archived Canvas list, not the number of incoming or unread messages. Reading a conversation on a phone won't by itself hide it from this check. Archiving, unarchiving, deleted messages and changes during pagination may affect what the list can show; this is an observation, not a guarantee of delivery, and does not cover LearningX-only messages.

Only the official [List conversations](https://developerdocs.instructure.com/services/canvas/resources/conversations#method.conversations.index) GET is used. An access token must allow the list scope. Syllva never calls thread detail (which can mark a thread read), sends messages, or changes read state. [Canvas pagination](https://developerdocs.instructure.com/services/canvas/basics/file.pagination) must finish within 10 numeric pages of up to 50 conversations (including any end probe); opaque cursors, unsupported paging, provider errors and malformed observations are incomplete, not zero activity.

The first complete scan establishes the comparison point without counting old items. A later scan compares the latest visible set, last-message timestamp and message count, including muted conversations with an unchanged timestamp. A partial scan does not replace the last complete baseline. A subsequent quiet scan still shows the last meaningful change summary separately. Only local thread IDs, timestamps and counts are retained; subjects, previews and participants are not persisted or returned by the UI API. Changing or forgetting the credential retires the baseline.

A retry of a previously captured sync is pinned to that connection and cannot carry old failures across a credential replacement. If an additional network-online event is queued while a check is busy, it may instead start a fresh check of the connection current when the queue drains, without carrying the previous run's retry scope.

Replacing a token for the same account can retain the course links, but automatic checks skip those courses until a manual collection completes on the new connection. After replacing the token, choose **지금 동기화** and check the results for your linked courses. Inbox can already be checked independently; it does not confirm course collection or restore the recording calendar.

Validation uses synthetic Canvas fixtures. No institutional deployment or account has been checked.

## Recovering an existing local library

Migration 016 is forward-only. Once it commits, an older Core that does not
ship 016 cannot open that database, even if Inbox has never checked for
messages. Use a compatible newer Core to reopen the current library and retain
writes made since the upgrade.

If an older Core is necessary, stop the app and Core. Keep a separate copy of
the **entire current Syllva data directory** (including the current database
and `blobs/`) intact. In a separate data directory, use the blob files from that
copy and restore a verified `backups/state-*-pre-migration.sqlite3` whose schema
is supported by the older Core as `state.sqlite3`. Select the backup by its
recorded migrations, not its timestamp alone. A SQL backup alone does not
carry the blob bytes, the system keychain or any post-backup database writes.

**Do not start the older Core with the current OS user's credential store**,
even with a separate `SYLLVA_DATA_DIR` or with networking disconnected. Canvas
startup recovery can delete a profile's keychain entry when the restored
database contains an interrupted connect or forget. The credential is keyed by
profile, not by data directory, so that deletion could affect the current
library.

Start the older Core only under a separate OS user or in a separate VM with
an isolated, initially empty credential store and no access to the current
store. Point that instance to the restored directory via `SYLLVA_DATA_DIR`
and do not copy or share keychain entries. If you cannot isolate credentials,
inspect the backup without starting Core or open the current library with a
compatible newer Core instead. Do not overwrite the current library or remove
migration records to force a downgrade.
