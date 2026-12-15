# Canvas in the v2 desktop app

[한국어](lms-sync.ko.md) · [Operator Guide](README.md)

The old standalone KNU LMS scheduler, probe and enrollment scripts are retired. The v2 Core does not read their manifests or YAML, and this change does not remove any saved local files or keychain entries.

1. Open Canvas settings in the desktop app. Enter the institution's Canvas origin and use only the token for the account you own and intend to connect. Do not share the token in the repository, a prompt, or a support message.
2. Choose **Load Canvas courses**. For each course you want, use **Create and link local course** on a fresh install, or enter the key of an existing local course and link it. Creating the link does not start a sync.
3. Start a sync and check its per-course result before relying on the recap. A successful manual sync establishes the first baseline for each link. Automatic catch-up skips links without a complete baseline; failed or incomplete checks do not change it.
4. Check the archive totals for supported Canvas attachments. Unchecked, restricted and failed files are not confirmed backups. Keep or upload important originals independently when the report is incomplete.

Syllva keeps the token in the operating-system keychain. It reads Canvas and never submits work or changes its status on Canvas. Independent LearningX notifications remain useful. The app does not fetch LearningX internal content, write Notion, or start an external scheduler.
