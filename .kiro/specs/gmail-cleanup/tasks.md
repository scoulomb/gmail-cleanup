# Implementation Plan

- [x] 1. Project scaffolding
  - Create `requirements.txt` (pinned versions) and `.gitignore` covering `credentials.json`, `token.json`, the lock file, `.venv/`, `__pycache__/`
  - _Requirements: R7.1_

- [x] 2. OAuth and service setup
  - [x] 2.1 Implement `get_service` with scope `https://mail.google.com/`, token refresh, scope check, owner-only token file
  - [x] 2.2 Exit with a clear message when non-interactive and no valid token exists
  - _Requirements: R3.2, R7.2, R7.3_

- [x] 3. Resilient API calls
  - Implement a `call` wrapper with exponential backoff and jitter for HTTP 429, 403 `rateLimitExceeded`, and 5xx
  - _Requirements: R5.1, R5.2_

- [x] 4. Streaming listing and deletion
  - [x] 4.1 `iter_pages` generator: `maxResults=500`, IDs only, follows `nextPageToken`
  - [x] 4.2 `run_pass`: buffer IDs, call `messages.batchDelete` in batches of 1000, flush remainder
  - [x] 4.3 Repeat passes until one deletes nothing (with a max pass cap)
  - _Requirements: R3.1, R4.1, R4.2, R4.3, R4.4, R5.3, R5.4_

- [x] 5. Dry run and safety
  - Dry run by default with count and sample of senders and subjects, `--execute` flag, lock file against overlapping runs
  - _Requirements: R1, R2, R5.5_

- [x] 6. Observability
  - Progress with elapsed time and ETA, found/deleted/failed summary, non-zero exit on failures
  - _Requirements: R6_

- [x] 7. Documentation
  - README sections: Google Cloud setup, usage, scheduling (cron and launchd), OAuth "Testing" mode 7-day token expiry note
  - _Requirements: R8_

- [ ] 8. Manual validation on a real mailbox
  - [ ] 8.1 Dry-run count matches the Gmail UI search for the effective query
  - [ ] 8.2 `--execute` on a small test set deletes only matching mail, Trash stays empty
  - [ ] 8.3 Second run reports 0 matches
  - [ ] 8.4 Run on 10,000+ matches completes in one run
  - _Requirements: R2.3, R3.3, R4.5, R5.4_

- [x] 9. Unit tests with a mocked Gmail service
  - Cover retry classification, backoff, batching at 1000, termination when a pass deletes 0
  - _Requirements: R4.2, R5_

- [ ] 10. Schedule
  - Add cron or launchd job after task 8 passes and the OAuth app is published to avoid 7-day token expiry
  - _Requirements: R5.5_

- [x] 11. Age cutoff of 30 days
  - [x] 11.1 Use `older_than:30d` in `QUERY`, applied to the whole query
  - [x] 11.2 Update the README scope, query and glossary wording to 30 days
  - _Requirements: R2.1, R2.4, R2.5_

- [x] 12. Empty Trash option (`--empty-trash`)
  - [x] 12.1 Add `TRASH_QUERY` (`in:trash`) and an `include_spam_trash` flag on `iter_pages`, `run_pass`, `run_until_empty`, `dry_run` and `count_matches`, sent only for the Trash step
  - [x] 12.2 Dry run: after the normal dry run, print the Trash header, count and sample, delete nothing
  - [x] 12.3 With `--execute`: after the normal cleanup, permanently delete Trash with its own header and `Trash Summary:` line, and sum failures for the exit code
  - [x] 12.4 Unit tests for flag-off behavior, flag forwarding and Trash failures
  - _Requirements: R9.1, R9.2, R9.3, R9.4, R9.5, R9.6, R6.3, R8.2_

- [x] 13. Top senders report (`--top-senders`)
  - [x] 13.1 Add `--top-senders`, `--top-query`, `--top-n`, `--top-limit` and the argparse rejection rules (with `--execute` or `--empty-trash`, options without `--top-senders`, non-positive values)
  - [x] 13.2 `top_senders`: metadata-only `From` fetches in batches of 10, paced at 1 s per batch, shrink-on-throttle (floor 5) with bounded retry rounds, `--top-limit` cap
  - [x] 13.3 `report_top_senders`: address and domain tables, progress on stderr, exit 1 if any fetch failed
  - [x] 13.4 Unit tests for counting, limit, 429 retry, failed fetches, read-only guarantee and CLI rejection
  - _Requirements: R10.1, R10.2, R10.3, R10.4, R10.5, R10.6, R10.7, R10.8, R8.2_

- [x] 14. Sender domain list in the query (`SENDER_DOMAINS`)
  - [x] 14.1 Define the `SENDER_DOMAINS` tuple (25 domains found with `--top-senders`)
  - [x] 14.2 Build `QUERY` with the `from:(...)` branch OR'd with the category branch, category exclusions inside the category branch only
  - [x] 14.3 Unit tests for the query shape (exclusions placement, cutoff and safety exclusions on the whole query)
  - [x] 14.4 README sender list, refresh instructions and `from:domain` caveats
  - _Requirements: R11.1, R11.2, R11.3, R11.4, R2.5, R8.2_
