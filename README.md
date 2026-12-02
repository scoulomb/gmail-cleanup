# Gmail Cleanup Automation

## Objective
Automate the deletion of old, low-value emails in my Gmail account.

## Scope
Delete emails that match both conditions:
- They are in the Promotions, Social or Updates category (Updates is where Gmail puts notifications), or they come from one of the sender domains in `SENDER_DOMAINS` (see "Sender list" below).
- They are older than 30 days.

Gmail search equivalent: see the "Query" section below.

Never touch emails that are starred, marked important, or in Sent or Drafts. Primary and Forums are also protected, except for messages from the listed sender domains.

## Requirements
- Language: Python 3, using the official Gmail API (`google-api-python-client`) with OAuth2.
- Emails are deleted permanently and directly. Do not move them to Trash.
- Use the OAuth scope `https://mail.google.com/`, which is required for permanent deletion. `gmail.modify` is not enough.
- Default to a dry run that lists the matching message count and a sample of senders and subjects. Delete only when I pass an explicit `--execute` flag, because permanent deletion cannot be undone.
- Built for large volumes: there are thousands of emails to delete, possibly tens of thousands. Process everything in one run.
- Page through `messages.list` with `maxResults=500` and `nextPageToken` until no pages remain. Request only IDs, not message bodies.
- Delete in batches of 1000 IDs per `messages.batchDelete` call, which is the API maximum.
- Do not collect all IDs in memory first. Stream page by page: fetch a page, delete its batch, then fetch the next. Re-run the query at the end to catch stragglers.
- Handle rate limits (HTTP 429 and 403 `rateLimitExceeded`) with exponential backoff and jitter. Retry transient 5xx errors.
- Show progress during the run (deleted so far, elapsed time, estimated remaining).
- Make the run resumable. If it is interrupted, re-running picks up where it left off, since the query only matches what is still there.
- Log how many emails were found, deleted and failed.
- Keep credentials and tokens out of git (`credentials.json`, `token.json` in `.gitignore`).
- The script must be safe to run repeatedly, for example from cron or launchd.

## Deliverables
- `cleanup.py`, `requirements.txt`
- A README section covering Google Cloud setup (enable the Gmail API, create OAuth credentials), usage and scheduling.

## Acceptance criteria
- A dry run reports the correct count for the query above.
- An `--execute` run permanently deletes only matching emails, with nothing left in Trash.
- A second run finds nothing left to delete.
- A mailbox with 10,000+ matching emails is fully cleaned in a single run, with no manual intervention.

---

## Setup

### 1. Create the virtual environment and install dependencies

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Google Cloud setup

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create a project (or pick an existing one).
2. Enable the Gmail API: **APIs & Services > Library**, search for "Gmail API", click **Enable**.
3. Configure the OAuth consent screen: **APIs & Services > OAuth consent screen**. Choose **External** (or **Internal** if the account is in a Google Workspace organization). Fill in the app name and your email.
4. Add your own Gmail address under **Test users** (on the consent screen, or **Audience** in the newer console). The app starts in "Testing" mode, and only listed test users can authorize it. If you skip this step, authorization fails with `Error 403: access_denied ... has not completed the Google verification process`.
5. Create credentials: **APIs & Services > Credentials > Create credentials > OAuth client ID**, application type **Desktop app**.
6. Download the JSON and save it as `credentials.json` in this directory.

`credentials.json` and `token.json` are listed in `.gitignore`. Never commit them.

### 3. Authorize (one time, interactive)

Run the script once in a terminal:

```sh
.venv/bin/python cleanup.py
```

A browser window opens. Sign in and grant access to the scope `https://mail.google.com/`. The script then writes `token.json` (permissions `0600`).

If the granted token lacks the scope, it is discarded and you are asked to authorize again.

#### "Google hasn't verified this app"

During the first authorization, Google shows the warnings "Google hasn't verified this app" and "You've been given access to an app that's currently being tested. You should only continue if you know the developer that invited you."

This is expected. It is your own app, running in Testing mode and not verified by Google. Click **Continue**, then grant access. On the older screen, click **Advanced**, then **Go to (app name) (unsafe)**, then grant access.

Only continue if you created the app yourself. If you do not recognize the app, do not authorize it.

## Usage

The default is a **dry run**. It deletes nothing.

```sh
.venv/bin/python cleanup.py             # dry run: count + sample of senders and subjects
.venv/bin/python cleanup.py --execute   # permanently delete the matching messages
```

Deletion uses `messages.batchDelete`. Messages do not go to Trash and cannot be recovered. Always review the dry run first.

### Emptying the Trash (`--empty-trash`)

Optional. Without the flag, behavior is unchanged and Trash is never touched.

```sh
.venv/bin/python cleanup.py --empty-trash             # dry run: normal report, then the Trash count + sample
.venv/bin/python cleanup.py --execute --empty-trash   # normal cleanup, then permanently empty the Trash
```

- Without `--execute`, `--empty-trash` is a dry run. It reports how many messages are in Trash (query `in:trash`) and prints a sample, and deletes nothing.
- With `--execute --empty-trash`, the normal cleanup runs first, then **everything** in Trash is deleted permanently. This cannot be undone, so check the Trash in Gmail and run the dry run first.
- The Trash step prints its own header (`=== Trash step (in:trash) ===`) and its own summary line, prefixed `Trash Summary:`. Failures in either step give exit code 1.
- The Trash listing uses `includeSpamTrash=True`, because `messages.list` skips Spam and Trash by default. That setting is used only for the Trash step, never for the normal cleanup query.

### Top senders report (`--top-senders`)

Read-only. Reports who sends the most mail, so you can decide what to clean up. It never deletes, trashes or modifies anything, and it cannot be combined with `--execute` or `--empty-trash` (argparse error, exit code 2).

```sh
.venv/bin/python cleanup.py --top-senders                                  # whole inbox, top 30
.venv/bin/python cleanup.py --top-senders --top-query "in:inbox older_than:1y" --top-n 50
.venv/bin/python cleanup.py --top-senders --top-limit 500                  # quick sample
```

- `--top-query` is the Gmail query (default `in:inbox`), `--top-n` the rows per table (default 30), `--top-limit` caps messages scanned (default no cap).
- Only the `From` header is fetched (metadata format), in batches of up to 10 (auto-shrinks to 5 when Gmail throttles; paced at >=1s per batch). On 429/5xx the failed items are retried with a smaller batch and a short sleep.
- Prints two tables, top addresses and top domains, with count and percent of scanned messages. Progress goes to stderr.

### Query

Both modes use this Gmail query (the `QUERY` constant in `cleanup.py`):

```
(((category:promotions OR category:social OR category:updates) -category:primary -category:forums) OR from:(dealabs.com OR alertes.selogerneuf.com OR notif-colissimo-laposte.info OR linkedin.com OR quora.com OR newarrival.aliexpress.com OR newsletter-lesechos.lesechos.fr OR n.myprotein.com OR microsoftstore.microsoft.com OR news.darty.com OR email.showroomprive.com OR news.veepee.fr OR prive.zalando.fr OR euemail.muc-off.com OR pledgebox.com OR mail.infoq.com OR newsletter.snowleader.com OR mail.toogoodtogo.fr OR telecom-valley.fr OR news.intermarche.com OR community.blablacar.com OR ml.programme.tvmag.lefigaro.fr OR komoot.de OR news-hb.hugoboss.com OR news.laredoute.fr)) older_than:30d -is:starred -is:important -in:sent -in:drafts
```

The category exclusions (`-category:primary -category:forums`) sit inside the category branch only, so the sender branch can match Primary messages. `older_than:30d` and the safety exclusions apply to the whole query.

The dry run prints the query it used. You can paste it into the Gmail search box to compare the count. Spam and Trash are not searched by this query (Trash is handled only by `--empty-trash`).

### Sender list

`SENDER_DOMAINS` in `cleanup.py` lists sender domains found with `--top-senders` on the main inbox. Their messages are matched even when they sit in Primary. To refresh the list, rerun the report and add new domains to `SENDER_DOMAINS`:

```sh
.venv/bin/python cleanup.py --top-senders --top-limit 10000
```

Share of a 100-message sample:

| Domain | Share |
|---|---|
| dealabs.com | 12.0% |
| alertes.selogerneuf.com | 7.0% |
| notif-colissimo-laposte.info | 5.0% |
| linkedin.com | 5.0% |
| quora.com | 3.0% |
| newarrival.aliexpress.com | 3.0% |
| newsletter-lesechos.lesechos.fr | 2.0% |
| n.myprotein.com | 2.0% |
| microsoftstore.microsoft.com | 2.0% |
| news.darty.com | 2.0% |
| email.showroomprive.com | 2.0% |
| news.veepee.fr | 2.0% |
| prive.zalando.fr | 2.0% |
| euemail.muc-off.com | 1.0% |
| pledgebox.com | 1.0% |
| mail.infoq.com | 1.0% |
| newsletter.snowleader.com | 1.0% |
| mail.toogoodtogo.fr | 1.0% |
| telecom-valley.fr | 1.0% |
| news.intermarche.com | 1.0% |
| community.blablacar.com | 1.0% |
| ml.programme.tvmag.lefigaro.fr | 1.0% |
| komoot.de | 1.0% |
| news-hb.hugoboss.com | 1.0% |
| news.laredoute.fr | 1.0% |

Caveats:
- `from:domain` also matches subdomains and any address containing that text, so it can match more than you expect.
- Always run the dry run first (`.venv/bin/python cleanup.py`) and check the count and sample before using `--execute`.

### What a run does

- Counts the matches first, so progress shows a real total and ETA.
- Lists IDs 500 per page and deletes in batches of 1000.
- Re-runs the query until a pass deletes nothing, with a cap of 20 passes. Hitting the cap prints a warning.
- Retries HTTP 429, 403 `rateLimitExceeded` and 5xx with exponential backoff and jitter.
- Prints progress (deleted, failed, elapsed, ETA) and a final summary: `Summary: found N, deleted N, failed N, elapsed H:MM:SS`.
- Is resumable. If interrupted, run it again. The query only matches what is left.

#### Example run

Output of `.venv/bin/python cleanup.py --execute` on a mailbox with 30,469 matching messages. Repetitive progress lines are trimmed with `...`.

```text
Found 30469 matching messages; deleting.
Progress: deleted 1000/30469, failed 0, elapsed 0:00:08, ETA 0:03:59
Progress: deleted 2000/30469, failed 0, elapsed 0:00:16, ETA 0:03:56
Progress: deleted 3000/30469, failed 0, elapsed 0:00:25, ETA 0:03:56
...
Progress: deleted 17000/30469, failed 0, elapsed 0:02:52, ETA 0:02:16
WARN: HTTP 500, retry 1/8 in 0.6s
ERROR: batchDelete of 1000 messages failed (HTTP 400): ['failedPrecondition']
Progress: deleted 17000/30469, failed 1000, elapsed 0:03:18, ETA 0:02:37
Progress: deleted 18000/30469, failed 1000, elapsed 0:03:29, ETA 0:02:25
...
ERROR: batchDelete of 469 messages failed (HTTP 400): ['failedPrecondition']
Progress: deleted 29000/30469, failed 1469, elapsed 0:04:37, ETA 0:00:14
Pass 1: found 30469, deleted 29000, failed 1469
Progress: deleted 30000/30469, failed 1469, elapsed 0:04:52, ETA 0:00:04
Progress: deleted 30469/30469, failed 1469, elapsed 0:04:57, ETA 0:00:00
Pass 2: found 1469, deleted 1469, failed 0
Pass 3: found 0, deleted 0, failed 0
Summary: found 31938, deleted 30469, failed 1469, elapsed 0:05:01
```

What this shows:

- Deleting 30,469 matches took about 5 minutes. Progress advances roughly 1000 messages per batch.
- The transient HTTP 500 was retried with backoff and succeeded.
- Two batches failed with HTTP 400 `failedPrecondition`. A failed batch is skipped and is not fatal.
- Pass 2 found those same 1469 messages again and deleted them.
- Pass 3 found nothing, so the run ended.
- The Summary counts retried messages in both `found` and `failed`. That is why `found` (31938) is higher than the number of unique messages (30469). `failed 1469` does not mean those messages were lost, because pass 2 deleted them.
- This run exits with code 1, because the exit code is based on `failed` being above 0, even though pass 2 recovered every message (see [Exit codes](#exit-codes)).

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success (dry run, or `--execute` with no failed deletions) |
| 1 | One or more batches failed to delete, or no valid token and no terminal to authorize |
| 2 | Another run holds the lock (`cleanup.lock`) |

### Lock file

`cleanup.lock` in the script directory prevents overlapping runs through an exclusive `flock`. The OS releases it when the process exits, even after a crash, so a leftover file is harmless. A second run while one is active exits with code 2. The lock is taken before authorization, so a run waiting on the browser OAuth step also holds it.

## Scheduling

Scheduled runs are non-interactive. If the token is missing, invalid or cannot be refreshed, the script exits with code 1 and a message instead of opening a browser. Fix it by running `cleanup.py` manually in a terminal.

Use absolute paths and the venv's Python. Replace `/Users/you/gmail-cleanup` below. Schedule only `--execute` once you are happy with the dry-run output.

### cron

Edit with `crontab -e`. This runs every Sunday at 03:00:

```cron
0 3 * * 0 cd /Users/you/gmail-cleanup && .venv/bin/python cleanup.py --execute >> cleanup.log 2>&1
```

On macOS, cron may need Full Disk Access if the project is in a protected folder such as Documents or Desktop.

### launchd (macOS)

Save as `~/Library/LaunchAgents/com.example.gmail-cleanup.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.gmail-cleanup</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/gmail-cleanup/.venv/bin/python</string>
    <string>/Users/you/gmail-cleanup/cleanup.py</string>
    <string>--execute</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/you/gmail-cleanup</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key>
    <integer>0</integer>
    <key>Hour</key>
    <integer>3</integer>
    <key>Minute</key>
    <integer>0</integer>
  </dict>
  <key>StandardOutPath</key>
  <string>/Users/you/gmail-cleanup/cleanup.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/you/gmail-cleanup/cleanup.log</string>
</dict>
</plist>
```

Load and test it:

```sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.gmail-cleanup.plist
launchctl kickstart gui/$(id -u)/com.example.gmail-cleanup
```

Unload with `launchctl bootout gui/$(id -u)/com.example.gmail-cleanup`. launchd runs missed jobs when the Mac wakes, and the lock file guards against overlap.

## OAuth "Testing" mode: 7-day token expiry

While the OAuth consent screen's publishing status is **Testing** and the user type is External, Google expires refresh tokens after **7 days**. A scheduled job then fails with exit code 1 and the "interactive authorization is required" message, and you must re-run `cleanup.py` in a terminal every week.

To avoid this, in **OAuth consent screen** click **Publish app** to move it to **In production**. For a personal app used only by you, you can leave it unverified. Google shows an unverified-app warning at authorization, and you click through it once. Workspace accounts can instead choose the **Internal** user type, which has no such expiry.

Tokens can also stop working if you revoke access, change your Google password, or leave them unused for six months. The remedy is the same: run `cleanup.py` manually to re-authorize.

After publishing, the existing `token.json` was issued under Testing mode and may still expire. Delete it and authorize once more (see below).

## Troubleshooting

### "ERROR: another run holds .../cleanup.lock; another cleanup is running." (exit code 2)

Another process holds the `flock`. It is a live process, often an earlier run still waiting for you to finish the browser OAuth step. Find it:

```sh
lsof cleanup.lock
```

Then end it: press Ctrl+C in its terminal, or run `kill <PID>` with the PID from `lsof`. Run `cleanup.py` again afterwards.

A stale `cleanup.lock` file on its own is harmless. The lock belongs to the process, not the file, and the OS releases it on exit. Do not delete the file to "fix" this error.

### "Error 403: access_denied ... has not completed the Google verification process"

Your account is not listed as a test user. Add it under **OAuth consent screen > Test users** (or **Audience**) in the Google Cloud Console, then run `cleanup.py` again.

### "No valid Gmail token and interactive authorization is required" (exit code 1)

The token is missing, invalid or expired, and the run had no terminal (cron or launchd). The most common cause is the 7-day expiry in Testing mode. Publish the app to **In production** as described above, then re-authorize manually.

### Re-authorizing: delete `token.json`

To start the authorization over (token expired, wrong account, scope changed), delete the token and run the script in a terminal:

```sh
rm token.json
.venv/bin/python cleanup.py
```

## Running the tests

```sh
.venv/bin/python -m unittest test_cleanup -v
```

## Status

The script, tests and documentation are done. Still pending:

- Manual validation against a real mailbox (tasks 8.1 to 8.4).
- The schedule (task 10). The cron and launchd examples above are not installed yet.

---



## Note on process

- Built with Kiro spec-driven development. Requirements, design and tasks live in `.kiro/specs/gmail-cleanup/`; they were generated from the README text before the Setup section (itself written from a short initial prompt). Sub-agents executed the tasks in dependency order, and humans approved destructive steps (dry run by default, explicit `--execute`).
- The AI-Driven Development Lifecycle (AI-DLC) is the broader AWS methodology (Inception, Construction, Operations), where AI proposes and a human validates in short iterations. Kiro's spec-driven workflow is one way to apply it and covers mainly Construction and part of Inception. This project is an example of that part only: there was no team Inception phase (intent, user stories, units of work) and no Operations phase yet (manual validation tasks 8.1 to 8.4 and the schedule in task 10 are pending).
- The later features (30-day cutoff, `--empty-trash`, `--top-senders`, the sender domain list) were coded first, and the spec was updated afterwards to match. The intended order is the reverse: update the spec first, then implement.
- Known limitation: the summary and exit code accumulate `found` and `failed` across passes, so a run where pass 2 recovers failed batches still exits 1. It is documented in `.kiro/specs/gmail-cleanup/design.md` (Known limitations) and not fixed yet.

## Results

We went from 100% to 53% of usage.

![Mailbox usage before and after cleanup](res.png)

The cleanup was done this way far more easily and efficiently than it could have been from the Gmail app or the Gmail web interface, which make bulk deletion of this size slow and impractical.