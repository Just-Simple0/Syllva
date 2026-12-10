# Canvas Inbox catch-up

The desktop reconnect briefing has a separate, account-wide Canvas Inbox summary, even with no linked courses. It describes newly visible or changed conversations in the default, non-archived Canvas list, not the number of incoming or unread messages. Reading a conversation on a phone won't by itself hide it from this check. Archiving, unarchiving, deleted messages and changes during pagination may affect what the list can show; this is an observation, not a guarantee of delivery, and does not cover LearningX-only messages.

Only the official [List conversations](https://developerdocs.instructure.com/services/canvas/resources/conversations#method.conversations.index) GET is used. An access token must allow the list scope. Syllva never calls thread detail (which can mark a thread read), sends messages, or changes read state. [Canvas pagination](https://developerdocs.instructure.com/services/canvas/basics/file.pagination) must finish within 10 numeric pages of up to 50 conversations (including any end probe); opaque cursors, unsupported paging, provider errors and malformed observations are incomplete, not zero activity.

The first complete scan establishes the comparison point without counting old items. A later scan compares the latest visible set, last-message timestamp and message count, including muted conversations with an unchanged timestamp. A partial scan does not replace the last complete baseline. A subsequent quiet scan still shows the last meaningful change summary separately. Only local thread IDs, timestamps and counts are retained; subjects, previews and participants are not persisted or returned by the UI API. Changing or forgetting the credential retires the baseline.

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
recorded migrations, not its timestamp alone. Point only the older Core at
this separate directory via `SYLLVA_DATA_DIR`. The backup holds SQLite data,
not the blobs or system keychain, and restoring it does not carry over any
post-backup database writes (including unrelated course or study changes).
Do not overwrite the current library or remove migration records to force a
downgrade.
