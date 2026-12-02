# Design: Gmail Cleanup Automation

## Overview
A single Python 3 CLI (`cleanup.py`) using `google-api-python-client` with OAuth2. It streams message IDs from `messages.list` and deletes them with `messages.batchDelete`. Two optional modes extend it: `--empty-trash` (also empties Trash) and `--top-senders` (read-only sender report).

## Flow
```mermaid
flowchart TD
    A[Start] --> P{Parse args}
    P -- invalid combination --> X[argparse error, exit 2]
    P -- ok --> B[Acquire lock]
    B --> C[Authorize / load token]
    C --> T{--top-senders?}
    T -- yes --> TS[estimate_total, top_senders, report_top_senders, exit 0 or 1]
    T -- no --> E{--execute?}
    E -- no --> F[dry_run QUERY: count + sample]
    F --> FT{--empty-trash?}
    FT -- yes --> FT2[Trash header, dry_run TRASH_QUERY with includeSpamTrash]
    FT -- no --> Z[exit 0]
    FT2 --> Z
    E -- yes --> D[count_matches QUERY]
    D --> G[run_until_empty QUERY]
    G --> H[run_pass: list page of 500 IDs]
    H --> I{Buffer >= 1000?}
    I -- yes --> J[batchDelete 1000]
    I -- no --> K{More pages?}
    J --> K
    K -- yes --> H
    K -- no --> L[Flush remaining buffer]
    L --> M{Pass deleted anything and passes < 20?}
    M -- yes --> G
    M -- no --> N[Print Summary]
    N --> O{--empty-trash?}
    O -- yes --> O2[Trash header, count_matches TRASH_QUERY, run_until_empty with includeSpamTrash, print Trash Summary]
    O -- no --> R[Exit code: 1 if failed > 0, else 0]
    O2 --> R
```

## Components (all in `cleanup.py`)
| Component | Responsibility | Requirements |
|---|---|---|
| `SENDER_DOMAINS` | Tuple of 25 sender domains found with `--top-senders` | R11.1 |
| `QUERY` | Built from the category branch, the `from:(...)` branch from `SENDER_DOMAINS`, `older_than:30d` and safety exclusions | R2, R11 |
| `TRASH_QUERY` | `in:trash`, used only by the Trash step | R9 |
| `get_service` | OAuth flow, token refresh, scope check, 0600 token file | R3.2, R7 |
| `call` / `_retryable` | Backoff with jitter on 429, 403 rate limit, 5xx | R5.1, R5.2 |
| `iter_pages` | Generator of ID pages, IDs only; `include_spam_trash` flag | R4.1, R4.3, R9.4 |
| `run_pass` | Buffer to 1000, `batchDelete`, flush; forwards `include_spam_trash` | R4.2, R3.1 |
| `run_until_empty` | Repeat passes until one deletes nothing (max 20) | R4.4, R5.3, R5.4 |
| `dry_run` / `count_matches` | Count with the same listing as deletion, sample via metadata fetches | R1, R2.3, R9.2 |
| `top_senders` / `_fetch_senders` | Batched read-only `From` fetches into a `Counter` | R10 |
| `report_top_senders` | Address and domain tables | R10.7 |
| `main` | Argparse rules, lock, mode dispatch, exit code | R1, R6, R9, R10 |
| `Stats` | Progress, ETA, counters | R6 |
| lock file (`fcntl.flock`) | Prevent overlapping runs | R5.5 |

### Query construction (`SENDER_DOMAINS`, `QUERY`)
```
(((category:promotions OR category:social OR category:updates)
  -category:primary -category:forums)
 OR from:(<domain1> OR <domain2> OR ...))
older_than:30d -is:starred -is:important -in:sent -in:drafts
```
- The `-category:primary -category:forums` exclusions sit inside the category branch only. If they applied to the whole query, the sender branch could never match Primary mail, which is where those senders land.
- `older_than:30d` and the four safety exclusions apply to the whole query, so sender-matched mail is still age-limited and never starred, important, Sent or Drafts.
- `from:domain` also matches subdomains and any address containing that text (README caveat). The dry run is the check before `--execute`.
- The list is refreshed by rerunning `--top-senders` and adding domains by hand.

### Trash flow (`TRASH_QUERY`, `include_spam_trash`)
- `messages.list` skips Spam and Trash unless `includeSpamTrash=True`. `iter_pages(..., include_spam_trash=False)` adds the parameter only when True, and `run_pass`, `run_until_empty`, `dry_run` and `count_matches` forward the flag only when True. The normal query therefore never sends it.
- Without `--execute`, `--empty-trash` runs the normal dry run, prints `=== Trash step (in:trash) ===`, then `dry_run(TRASH_QUERY, include_spam_trash=True)` with a hint to rerun with `--execute --empty-trash`.
- With `--execute`, the normal cleanup and its `Summary:` line come first. Then the Trash header, `count_matches`, a second `run_until_empty` with its own `Stats`, and a `Trash Summary:` line. Failures from both steps are summed for the exit code.
- Trash deletion removes everything in Trash, not only mail the tool touched. It is irreversible, so it is opt-in.

### Top senders (`top_senders`, `report_top_senders`)
- Read-only: only `messages.list` (via `iter_pages`) and `messages.get` with `format=metadata`, `metadataHeaders=["From"]` and a `fields` mask. Nothing is deleted or modified.
- `estimate_total` uses `resultSizeEstimate` (capped by `--top-limit`) so progress can show an ETA. This is an estimate, unlike the exact count used for deletion.
- Fetches use `new_batch_http_request`, `TOP_BATCH_SIZE = 10` per batch. A batch costs about 5 quota units per message, and larger batches (30) were seen to return 403.
- Pacing: each batch takes at least `TOP_MIN_INTERVAL = 1.0` s (about 50 units/s, well under the 250 units/s per-user limit).
- Shrink on throttle: per-item 429/5xx errors (via `_retryable`) collect the message IDs for a retry round. On any retry the batch size is halved (floor `TOP_MIN_BATCH = 5`) and the tool sleeps 1 s. After a clean batch the size grows by 1 back toward the original. At most `TOP_MAX_ROUNDS = 8` rounds are tried per page, then the remaining IDs count as failed.
- Non-retryable item errors (for example 404) count as failed and are logged. A whole-batch failure after `call` retries counts the chunk as failed and the scan continues.
- `--top-limit` stops the scan once `scanned + failed` reaches the limit. Progress goes to stderr every 1000 scanned messages.
- Only a `Counter` of lowercased addresses is kept. `report_top_senders` derives a domain counter from it and prints two tables (rank, count, percent of scanned) of `--top-n` rows, with `_clean` stripping control characters from header text.
- Exit code is 1 if any message failed, else 0.

### Argparse rejection rules (`main`)
All checked before the lock and before any Gmail call, so errors exit with code 2 and never touch the mailbox:
1. `--top-senders` with `--execute` or `--empty-trash` is rejected.
2. `--top-query`, `--top-n` or `--top-limit` set to a non-default value without `--top-senders` is rejected.
3. `--top-n < 1` or `--top-limit < 1` is rejected.

Note: exit code 2 is also used when another run holds the lock.

## Key decisions
- **Query shape**: the category exclusions live inside the category branch only (see above). The safety exclusions and the age cutoff wrap everything, so protection does not rely on category exclusivity.
- **Age cutoff**: `older_than:30d` replaces the original 6 months. The sender branch uses the same cutoff.
- **ETA source**: for deletion, a counting pass (about 1 call per 500 IDs) runs before deleting, giving a real total instead of the unreliable `resultSizeEstimate`. Dry run counts with the same listing.
- **Termination**: the re-check loop stops when a pass deletes 0, or after 20 passes, so persistent failures cannot loop forever.
- **Failures**: a failed batch is counted and logged, the run continues, and the exit code is 1.
- **Trash/Spam**: the normal query never targets them. Only the opt-in Trash step does, with `includeSpamTrash=True`.

## Known limitations and issues
### Summary and exit code accumulate across passes (known issue)
`run_until_empty` and `Stats` add `found` and `failed` across all passes. A message whose batch failed in pass 1 is listed again in pass 2, so it is counted twice in `found`, and its failure stays in `failed` even when pass 2 deletes it. Consequences:
- `Summary: found N` can exceed the number of unique messages. (Example in the README: found 31938 for 30469 unique messages.)
- `failed` can be above 0 although nothing is left undeleted.
- `main` returns 1 when `failed > 0`, so a run where pass 2 recovers every failed batch still exits 1. Scheduled runs would report a failure that did not happen.
- The same applies to the Trash step, and failures from both steps are summed.

**Proposed fix (not implemented):** base the exit code on what the last pass left undeleted. In `run_until_empty`, keep the last pass's `failed` (and `found`) as the "remaining failures" value and return it. `main` exits 1 only when that value is above 0, or when the pass cap was hit with matches still present. Optionally report, in the Summary, unique found (the first pass's `found`), total deleted, and remaining failed, and keep the per-pass lines for detail. Apply the same logic to the Trash step. Tests needed: pass 1 fails and pass 2 recovers gives exit 0, persistent failure gives exit 1, cap hit gives exit 1.

### Other
- `from:domain` matching can be broader than the listed domain (subdomains, address text).
- The `--top-senders` total is an estimate, so its ETA is approximate.

## Risks
- Deletion is irreversible. Mitigation: dry-run default, explicit flag, protection exclusions. `--empty-trash` adds a second irreversible step, so it is opt-in and has its own dry run.
- The sender branch can reach Primary mail. Mitigation: the list is explicit, the age cutoff and safety exclusions still apply, and the dry run shows the count and a sample.
- Deleting while holding a `nextPageToken` could skip items. Mitigation: the re-check passes.
- `--top-senders` can hit Gmail rate limits. Mitigation: small paced batches and shrink-on-throttle.
- OAuth "Testing" mode expires refresh tokens after 7 days. Mitigation: documented in the README.

## Verification strategy
- Manual: dry-run count vs. Gmail UI search; `--execute` on a small test account; second run reports 0.
- Unit tests (`test_cleanup.py`) with a mocked service cover retry classification, backoff, batching, termination, and the newer options.
