# Requirements: Gmail Cleanup Automation

## Introduction
Automate the permanent deletion of old, low-value emails in a single Gmail account. Deletion is irreversible, so the tool is safe by default (dry run) and must never touch protected mail.

## Glossary
- **Target set**: messages older than 30 days and not protected that are either in Promotions, Social or Updates, or sent from one of the listed sender domains (`SENDER_DOMAINS`, found with `--top-senders`, mostly in Primary).
- **Protected mail**: starred, important, in Sent or Drafts, or in Primary or Forums unless the sender matches `SENDER_DOMAINS`.
- **Query**: `(((category:promotions OR category:social OR category:updates) -category:primary -category:forums) OR from:(<SENDER_DOMAINS joined with OR>)) older_than:30d -is:starred -is:important -in:sent -in:drafts`. The category exclusions apply only to the category branch.

## Requirements

### R1: Safe-by-default execution
**User story:** As the mailbox owner, I want a dry run by default, so that I never delete mail by accident.

Acceptance criteria:
1. WHEN the tool runs without `--execute`, THE tool SHALL NOT delete any message.
2. WHEN running in dry-run mode, THE tool SHALL report the count of matching messages and a sample of senders and subjects.
3. WHEN `--execute` is passed, THE tool SHALL delete the target set.

### R2: Correct scope
**User story:** As the mailbox owner, I want only old low-value mail deleted, so that important mail is never lost.

Acceptance criteria:
1. THE tool SHALL match only messages older than 30 days that are in Promotions, Social or Updates, or whose sender matches a domain in `SENDER_DOMAINS`.
2. THE tool SHALL exclude starred, important, Sent and Drafts messages in all cases, and Primary and Forums messages unless the sender matches `SENDER_DOMAINS`.
3. THE dry-run count SHALL equal the number of messages the Gmail query returns.
4. THE age cutoff SHALL be expressed as `older_than:30d` and SHALL apply to the whole query, both the category branch and the sender branch.
5. THE category exclusions (`-category:primary -category:forums`) SHALL apply only to the category branch, and the safety exclusions (`-is:starred -is:important -in:sent -in:drafts`) SHALL apply to the whole query.
6. THE tool SHALL NOT search Spam or Trash in the normal cleanup query.

### R3: Permanent deletion
**User story:** As the mailbox owner, I want messages gone for good, so that nothing remains in Trash.

Acceptance criteria:
1. THE tool SHALL delete via `messages.batchDelete`, never by moving to Trash.
2. THE tool SHALL use the OAuth scope `https://mail.google.com/`.
3. AFTER a successful run, THE Trash SHALL contain none of the deleted messages.

### R4: Scale
**User story:** As the mailbox owner, I want tens of thousands of emails cleaned in one run, so that I need no manual steps.

Acceptance criteria:
1. THE tool SHALL page `messages.list` with `maxResults=500` until no `nextPageToken` remains, requesting IDs only.
2. THE tool SHALL delete in batches of at most 1000 IDs.
3. THE tool SHALL stream page by page and SHALL NOT hold all IDs in memory.
4. WHEN the main pass finishes, THE tool SHALL re-run the query to catch stragglers.
5. A mailbox with 10,000+ matching messages SHALL be fully cleaned in one run.

### R5: Resilience
**User story:** As the mailbox owner, I want the run to survive rate limits and interruptions.

Acceptance criteria:
1. WHEN the API returns HTTP 429 or 403 `rateLimitExceeded`, THE tool SHALL retry with exponential backoff and jitter.
2. WHEN the API returns a 5xx error, THE tool SHALL retry.
3. WHEN a run is interrupted, THE next run SHALL resume by re-querying what remains.
4. A second run after a complete first run SHALL find nothing to delete.
5. THE tool SHALL be safe to run repeatedly and SHALL prevent overlapping runs.

### R6: Observability
Acceptance criteria:
1. THE tool SHALL show progress: deleted so far, elapsed time, estimated remaining.
2. THE tool SHALL log counts found, deleted and failed.
3. THE tool SHALL exit non-zero IF any deletion failed (see the known limitation in design.md: failures are accumulated across passes, so a failure recovered by a later pass still gives a non-zero exit).

### R7: Credential hygiene
Acceptance criteria:
1. `credentials.json` and `token.json` SHALL be listed in `.gitignore`.
2. THE token file SHALL be written with owner-only permissions.
3. WHEN no valid token exists and no terminal is attached, THE tool SHALL exit with a clear message instead of hanging.

### R8: Documentation
Acceptance criteria:
1. THE README SHALL cover Google Cloud setup (enable Gmail API, create OAuth credentials), usage and scheduling.
2. THE README SHALL document `--empty-trash`, `--top-senders` and its options, and the `SENDER_DOMAINS` list.

### R9: Empty Trash (optional)
**User story:** As the mailbox owner, I want to optionally empty the Trash in the same run, so that nothing lingers there.

Acceptance criteria:
1. WHERE `--empty-trash` is not passed, THE tool SHALL behave exactly as without the option, SHALL NOT touch Trash, and SHALL NOT send `includeSpamTrash` for the normal query.
2. WHERE `--empty-trash` is passed without `--execute`, THE tool SHALL, after the normal dry run, report the count and a sample of messages matching `in:trash` under a separate Trash header, and SHALL NOT delete any message.
3. WHERE `--empty-trash` is passed with `--execute`, THE tool SHALL, after the normal cleanup, permanently delete all messages matching `in:trash` using the same paging, batching, retry and re-check behavior.
4. THE Trash step SHALL list messages with `includeSpamTrash=True`, because `messages.list` skips Spam and Trash by default.
5. THE Trash step SHALL print its own header and its own summary line prefixed `Trash Summary:`.
6. IF any deletion fails in either the normal step or the Trash step, THEN THE tool SHALL exit with code 1.

### R10: Top senders report (read-only)
**User story:** As the mailbox owner, I want to see who sends me the most mail, so that I can decide what to add to the cleanup.

Acceptance criteria:
1. WHERE `--top-senders` is passed, THE tool SHALL only read mail and SHALL NOT delete, trash or modify any message.
2. IF `--top-senders` is combined with `--execute` or `--empty-trash`, THEN THE tool SHALL reject the command line with an argparse error (exit code 2) before any Gmail call.
3. IF `--top-query`, `--top-n` or `--top-limit` is passed without `--top-senders`, THEN THE tool SHALL reject the command line with an argparse error. IF `--top-n` or `--top-limit` is not positive, THEN THE tool SHALL reject it likewise.
4. THE tool SHALL scan messages matching `--top-query` (default `in:inbox`), stopping at `--top-limit` messages when given (default no cap).
5. THE tool SHALL fetch only the `From` header, using metadata format, and SHALL keep only a counter of addresses, not message data.
6. THE tool SHALL fetch in small batches, paced at no less than one second per batch, and WHEN a fetch is rate limited (429 or 5xx), THE tool SHALL retry the affected messages with a smaller batch and a short sleep, up to a bounded number of rounds.
7. THE tool SHALL print two tables, top sender addresses and top sender domains, each limited to `--top-n` rows (default 30) with count and percent of scanned messages, and SHALL print progress to stderr.
8. THE tool SHALL count messages it could not fetch as failed, and SHALL exit with code 1 IF any failed, else 0.

### R11: Sender domain list
**User story:** As the mailbox owner, I want mail from known bulk senders deleted even when Gmail files it in Primary.

Acceptance criteria:
1. THE tool SHALL define the sender domains in a single `SENDER_DOMAINS` tuple (25 domains found with `--top-senders`).
2. THE Query SHALL OR a `from:(...)` clause built from `SENDER_DOMAINS` with the category branch, so matching messages in Primary are targeted.
3. THE Query SHALL apply the age cutoff and safety exclusions of R2.4 and R2.5 to messages matched by sender.
4. THE README SHALL list the domains and warn that `from:domain` also matches subdomains and any address containing that text.
