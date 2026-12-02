#!/usr/bin/env python3
"""Gmail cleanup automation: permanently delete old, low-value mail."""

import json
import os
import random
import re
import sys
import time
import types
from pathlib import Path

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://mail.google.com/"]
BASE_DIR = Path(__file__).resolve().parent
CREDENTIALS_FILE = BASE_DIR / "credentials.json"
TOKEN_FILE = BASE_DIR / "token.json"

MAX_RETRIES = 8
BACKOFF_BASE = 1.0  # seconds
BACKOFF_CAP = 64.0  # seconds
RATE_LIMIT_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}


def _save_token(creds: Credentials, path: Path = TOKEN_FILE) -> None:
    """Write the token file with owner-only permissions (0600)."""
    # Create with 0600 from the start so it is never world-readable.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    # Enforce on pre-existing files, where the mode arg to os.open is ignored.
    os.chmod(path, 0o600)


def _load_token(path: Path = TOKEN_FILE):
    """Load stored credentials, or None if absent, unreadable or missing the scope."""
    if not path.exists():
        return None
    try:
        creds = Credentials.from_authorized_user_file(str(path), SCOPES)
    except (ValueError, KeyError):
        return None
    # Scope check: a token granted with narrower scopes must not be reused.
    if not creds.has_scopes(SCOPES):
        return None
    return creds


def _is_interactive() -> bool:
    """True only when both stdin and stdout are attached to a TTY."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def get_service():
    """Return an authorized Gmail API service (scope https://mail.google.com/)."""
    creds = _load_token()

    if creds is not None and not creds.valid:
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                _save_token(creds)
            except RefreshError:
                creds = None
        else:
            creds = None

    if creds is None:
        # Covers: no token, unusable token, or failed refresh. Never start a
        # browser flow under cron/launchd; fail with a clear message instead.
        if not _is_interactive():
            print(
                "ERROR: no valid Gmail token and interactive authorization is "
                "required (token missing, invalid, or refresh failed). Run "
                f"'python {Path(__file__).name}' manually in a terminal once "
                "to authorize, then scheduled runs will work.",
                file=sys.stderr,
            )
            sys.exit(1)
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
        creds = flow.run_local_server(port=0)
        _save_token(creds)
    elif TOKEN_FILE.exists():
        # Tighten permissions on a token file created by an older run.
        os.chmod(TOKEN_FILE, 0o600)

    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def _error_reasons(exc: HttpError) -> set:
    """Extract the `reason` values from a Google API error body."""
    try:
        data = json.loads(exc.content.decode("utf-8"))
        errors = data.get("error", {}).get("errors", [])
        return {e.get("reason") for e in errors if isinstance(e, dict)}
    except (ValueError, AttributeError, UnicodeDecodeError):
        return set()


def _retryable(exc: Exception) -> bool:
    """True for HTTP 429, 403 rate-limit errors and 5xx responses."""
    if not isinstance(exc, HttpError):
        return False
    status = exc.resp.status
    if status == 429 or 500 <= status <= 599:
        return True
    if status == 403:
        return bool(_error_reasons(exc) & RATE_LIMIT_REASONS)
    return False


def call(request, retries: int = MAX_RETRIES, sleep=time.sleep):
    """Execute a googleapiclient request, retrying transient errors.

    Uses exponential backoff with full jitter. Non-retryable errors and the
    final failure after `retries` retries are re-raised.
    """
    attempt = 0
    while True:
        try:
            return request.execute(num_retries=0)
        except HttpError as exc:
            if not _retryable(exc) or attempt >= retries:
                raise
            delay = random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * 2**attempt))
            print(
                f"WARN: HTTP {exc.resp.status}, retry {attempt + 1}/{retries} "
                f"in {delay:.1f}s",
                file=sys.stderr,
            )
            sleep(delay)
            attempt += 1


PAGE_SIZE = 500  # messages.list maximum useful page size (R4.1)


def iter_pages(service, query: str, call=call, include_spam_trash: bool = False):
    """Yield lists of message IDs, one list per `messages.list` page.

    Requests IDs only (`fields` restricts the response), pages with
    maxResults=500 and follows `nextPageToken` until it is absent. Pages are
    yielded lazily so callers never hold all IDs in memory (R4.3).

    `messages.list` excludes Spam and Trash by default. Only when
    `include_spam_trash` is True is `includeSpamTrash=True` sent (used for the
    Trash step); otherwise the request is unchanged.
    """
    extra = {"includeSpamTrash": True} if include_spam_trash else {}
    page_token = None
    while True:
        request = service.users().messages().list(
            userId="me",
            q=query,
            maxResults=PAGE_SIZE,
            pageToken=page_token,
            fields="nextPageToken,messages/id",
            **extra,
        )
        response = call(request)
        ids = [m["id"] for m in response.get("messages", [])]
        if ids:
            yield ids
        page_token = response.get("nextPageToken")
        if not page_token:
            return


BATCH_SIZE = 1000  # messages.batchDelete maximum IDs per request (R4.2)


def _delete_batch(service, ids, call=call):
    """Delete one batch of IDs. Returns (deleted, failed) counts.

    A failed batch is logged and counted, never raised, so the run continues
    (R5.3).
    """
    try:
        call(service.users().messages().batchDelete(userId="me", body={"ids": ids}))
    except HttpError as exc:
        print(
            f"ERROR: batchDelete of {len(ids)} messages failed "
            f"(HTTP {exc.resp.status}): {sorted(r for r in _error_reasons(exc) if r)}",
            file=sys.stderr,
        )
        return 0, len(ids)
    return len(ids), 0


def _fmt_duration(seconds) -> str:
    """Format seconds as H:MM:SS, or '?' when unknown."""
    if seconds is None:
        return "?"
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}"


class Stats:
    """Run counters with progress, elapsed time and ETA (R6.1, R6.2).

    `total` is the pre-counted number of matches (None if unknown, in which
    case ETA is shown as '?').
    """

    def __init__(self, total=None, clock=time.monotonic, out=None):
        self.total = total
        self.clock = clock
        self.out = out
        self.start = clock()
        self.found = self.deleted = self.failed = 0

    def elapsed(self) -> float:
        return self.clock() - self.start

    def eta(self):
        """Seconds remaining at the current deletion rate, or None if unknown."""
        if not self.total or self.deleted <= 0:
            return None
        remaining = max(0, self.total - self.deleted)
        return self.elapsed() / self.deleted * remaining

    def progress_line(self) -> str:
        of = f"/{self.total}" if self.total else ""
        return (
            f"Progress: deleted {self.deleted}{of}, failed {self.failed}, "
            f"elapsed {_fmt_duration(self.elapsed())}, "
            f"ETA {_fmt_duration(self.eta())}"
        )

    def report(self) -> None:
        print(self.progress_line(), file=self.out or sys.stderr, flush=True)

    def summary_line(self) -> str:
        return (
            f"Summary: found {self.found}, deleted {self.deleted}, "
            f"failed {self.failed}, elapsed {_fmt_duration(self.elapsed())}"
        )


def run_pass(service, query: str, call=call, iter_pages=iter_pages, stats=None,
             include_spam_trash: bool = False):
    """Run one list-and-delete pass over `query`.

    Buffers IDs from `iter_pages`, calls `messages.batchDelete` whenever the
    buffer reaches 1000, and flushes the remainder at the end. Memory use is
    bounded by one page plus one batch (R4.3).

    If `stats` is given, it is updated and a progress line printed after each
    batch (R6.1). Returns a (found, deleted, failed) tuple for this pass.
    `include_spam_trash` is forwarded to `iter_pages` only when True.
    """
    list_kwargs = {"include_spam_trash": True} if include_spam_trash else {}
    found = deleted = failed = 0
    buffer = []

    def record(d, f):
        nonlocal deleted, failed
        deleted += d
        failed += f
        if stats is not None:
            stats.deleted += d
            stats.failed += f
            stats.report()

    for page in iter_pages(service, query, call=call, **list_kwargs):
        found += len(page)
        if stats is not None:
            stats.found += len(page)
        buffer.extend(page)
        while len(buffer) >= BATCH_SIZE:
            batch, buffer = buffer[:BATCH_SIZE], buffer[BATCH_SIZE:]
            record(*_delete_batch(service, batch, call=call))
    if buffer:
        record(*_delete_batch(service, buffer, call=call))
    return found, deleted, failed


MAX_PASSES = 20  # hard cap so persistent failures cannot loop forever (R5.4)


def run_until_empty(service, query: str, max_passes: int = MAX_PASSES, run_pass=run_pass,
                    stats=None, include_spam_trash: bool = False):
    """Repeat `run_pass` until a pass deletes nothing, or `max_passes` is hit.

    Re-checking catches messages skipped while deleting under a live
    `nextPageToken` (R4.4). A pass that deletes 0 (nothing found, or every
    batch failed) ends the loop, so persistent failures terminate (R5.4).

    Returns (found, deleted, failed, passes, capped): `found` counts every
    ID seen across passes, `capped` is True if the loop stopped on the cap
    while the last pass still deleted something. `include_spam_trash` is
    forwarded to `run_pass` only when True.
    """
    pass_kwargs = {"include_spam_trash": True} if include_spam_trash else {}
    if stats is not None:
        pass_kwargs["stats"] = stats
    found = deleted = failed = passes = 0
    capped = False
    while passes < max_passes:
        f, d, x = run_pass(service, query, **pass_kwargs)
        passes += 1
        found += f
        deleted += d
        failed += x
        print(
            f"Pass {passes}: found {f}, deleted {d}, failed {x}",
            file=sys.stderr,
        )
        if d == 0:
            break
    else:
        capped = True
        print(
            f"WARN: stopped after {max_passes} passes; matches may remain",
            file=sys.stderr,
        )
    return found, deleted, failed, passes, capped


# Sender domains found with `--top-senders` on the main inbox. They sit in the
# Primary category. `from:domain` also matches subdomains and the address text.
SENDER_DOMAINS = (
    "dealabs.com",
    "alertes.selogerneuf.com",
    "notif-colissimo-laposte.info",
    "linkedin.com",
    "quora.com",
    "newarrival.aliexpress.com",
    "newsletter-lesechos.lesechos.fr",
    "n.myprotein.com",
    "microsoftstore.microsoft.com",
    "news.darty.com",
    "email.showroomprive.com",
    "news.veepee.fr",
    "prive.zalando.fr",
    "euemail.muc-off.com",
    "pledgebox.com",
    "mail.infoq.com",
    "newsletter.snowleader.com",
    "mail.toogoodtogo.fr",
    "telecom-valley.fr",
    "news.intermarche.com",
    "community.blablacar.com",
    "ml.programme.tvmag.lefigaro.fr",
    "komoot.de",
    "news-hb.hugoboss.com",
    "news.laredoute.fr",
)

# The category exclusions apply only to the category branch, so the sender
# branch can match Primary messages. Safety exclusions apply to the whole query.
QUERY = (
    "(((category:promotions OR category:social OR category:updates) "
    "-category:primary -category:forums) "
    f"OR from:({' OR '.join(SENDER_DOMAINS)})) "
    "older_than:30d -is:starred -is:important -in:sent -in:drafts"
)
TRASH_QUERY = "in:trash"
LOCK_FILE = BASE_DIR / "cleanup.lock"
SAMPLE_SIZE = 10


class LockError(Exception):
    """Raised when another run already holds the lock."""


class RunLock:
    """Exclusive non-blocking flock; released by the OS even if we crash."""

    def __init__(self, path: Path = LOCK_FILE):
        self.path = path
        self._fd = None

    def __enter__(self):
        import fcntl

        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise LockError(f"another run holds {self.path}") from None
        self._fd = fd
        return self

    def __exit__(self, *exc):
        if self._fd is not None:
            os.close(self._fd)  # closing releases the flock
            self._fd = None
        return False


_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"             # CSI, e.g. \x1b[31m
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC, BEL or ST terminated
    r"|\x9b[0-?]*[ -/]*[@-~]"              # 8-bit CSI
    r"|\x1b[@-Z\\-_]"                      # other 2-char escapes
)


def _clean(text: str, width: int = 80) -> str:
    """Make header text safe to print: no ANSI/control characters, bounded length."""
    text = _ANSI_RE.sub("", text)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return text if len(text) <= width else text[: width - 1] + "…"


def _sample(service, ids, call=call):
    """Return [(sender, subject)] for `ids` using metadata-only fetches."""
    rows = []
    for mid in ids:
        request = service.users().messages().get(
            userId="me",
            id=mid,
            format="metadata",
            metadataHeaders=["From", "Subject"],
            fields="payload/headers",
        )
        try:
            msg = call(request)
        except HttpError:
            continue  # message may have vanished; sampling is best effort
        headers = {
            h.get("name", "").lower(): h.get("value", "")
            for h in msg.get("payload", {}).get("headers", [])
        }
        rows.append((headers.get("from", ""), headers.get("subject", "")))
    return rows


def dry_run(service, query: str = QUERY, call=call, iter_pages=iter_pages,
            include_spam_trash: bool = False,
            hint: str = "Re-run with --execute to delete these messages.") -> int:
    """Count matches and print a sample. Never deletes (R1.1, R1.2).

    The count uses the same `iter_pages` listing as deletion, so it equals
    what the query returns (R2.3).
    """
    total = 0
    first_page = None
    list_kwargs = {"include_spam_trash": True} if include_spam_trash else {}
    for page in iter_pages(service, query, call=call, **list_kwargs):
        if first_page is None:
            first_page = page
        total += len(page)
    print(f"DRY RUN: {total} messages match.")
    print(f"Query: {query}")
    if first_page:
        print(f"Sample of {min(SAMPLE_SIZE, len(first_page))} (sender | subject):")
        for sender, subject in _sample(service, first_page[:SAMPLE_SIZE], call=call):
            print(f"  {_clean(sender, 50)} | {_clean(subject)}")
    print(f"Nothing was deleted. {hint}")
    return total


def count_matches(service, query: str = QUERY, call=call, iter_pages=iter_pages,
                  include_spam_trash: bool = False) -> int:
    """Count matching IDs with the same listing used for deletion (ETA total)."""
    list_kwargs = {"include_spam_trash": True} if include_spam_trash else {}
    return sum(len(page) for page in iter_pages(service, query, call=call, **list_kwargs))


TOP_QUERY = "in:inbox"
TOP_BATCH_SIZE = 10  # messages.get costs 5 quota units; 250 units/s/user
TOP_MIN_INTERVAL = 1.0  # min seconds per batch -> 50 units/s, safe (30 per batch got 403s)
TOP_MIN_BATCH = 5
TOP_PROGRESS_EVERY = 1000
TOP_MAX_ROUNDS = 8


def _sender_address(value: str) -> str:
    """Lowercased address from a From header ('' if none could be parsed)."""
    from email.utils import parseaddr

    return parseaddr(value or "")[1].strip().lower()


def _fetch_senders(service, ids, counter, batch_size, call=call):
    """Fetch the From header of `ids` in one batch, updating `counter`.

    Returns (retry_ids, hard_failed). `retry_ids` are IDs that hit a retryable
    error (429/5xx) and should be re-tried with a smaller batch. Read-only.
    """
    retry, hard = [], []

    def make_cb(mid):
        def cb(request_id, response, exception):
            if exception is not None:
                if _retryable(exception):
                    retry.append(mid)
                else:
                    hard.append(mid)  # e.g. message vanished (404)
                    status = getattr(getattr(exception, "resp", None), "status", "?")
                    reasons = sorted(r for r in _error_reasons(exception) if r) \
                        if isinstance(exception, HttpError) else []
                    print(f"WARN: message fetch failed (HTTP {status}) {reasons}",
                          file=sys.stderr)
                return
            sender = ""
            for h in (response or {}).get("payload", {}).get("headers", []):
                if h.get("name", "").lower() == "from":
                    sender = h.get("value", "")
                    break
            counter[_sender_address(sender)] += 1

        return cb

    batch = service.new_batch_http_request()
    for mid in ids:
        batch.add(
            service.users().messages().get(
                userId="me",
                id=mid,
                format="metadata",
                metadataHeaders=["From"],
                fields="id,payload/headers",
            ),
            callback=make_cb(mid),
        )
    # BatchHttpRequest.execute() has no num_retries; adapt it for `call`.
    call(types.SimpleNamespace(execute=lambda num_retries=0: batch.execute()))
    return retry, hard


def top_senders(service, query: str = TOP_QUERY, limit=None, call=call,
                iter_pages=iter_pages, batch_size: int = TOP_BATCH_SIZE,
                sleep=time.sleep, stats=None):
    """Count senders over messages matching `query`. Strictly read-only.

    Returns (address_counter, scanned, failed). Only a Counter of address ->
    count is kept. On 429/5xx inside a batch, the affected IDs are retried
    with a halved batch size and a short sleep.
    """
    from collections import Counter

    counter = Counter()
    scanned = failed = 0
    next_report = TOP_PROGRESS_EVERY
    size = batch_size

    def process(ids):
        nonlocal scanned, failed, size, next_report
        pending, rounds = list(ids), 0
        while pending:
            retry_next = []
            for i in range(0, len(pending), size):
                chunk = pending[i:i + size]
                t0 = time.monotonic()
                try:
                    retry, hard = _fetch_senders(service, chunk, counter, size, call=call)
                except HttpError as exc:
                    # Whole-batch failure after retries: keep going, count them.
                    print(f"ERROR: batch of {len(chunk)} failed "
                          f"(HTTP {exc.resp.status})", file=sys.stderr)
                    retry, hard = [], chunk
                pause = TOP_MIN_INTERVAL - (time.monotonic() - t0)
                if pause > 0:
                    sleep(pause)
                failed += len(hard)
                scanned += len(chunk) - len(retry) - len(hard)
                retry_next.extend(retry)
                if retry:
                    size = max(TOP_MIN_BATCH, size // 2)
                    print(f"WARN: {len(retry)} rate-limited fetches, batch size "
                          f"now {size}", file=sys.stderr)
                    sleep(1.0)
                elif size < batch_size:
                    size += 1  # slowly recover after throttling
                if scanned >= next_report:
                    if stats is not None:
                        print(
                            f"Progress: scanned {scanned}, "
                            f"elapsed {_fmt_duration(stats.elapsed())}, "
                            f"ETA {_fmt_duration(_top_eta(stats, scanned))}",
                            file=sys.stderr, flush=True,
                        )
                    while next_report <= scanned:
                        next_report += TOP_PROGRESS_EVERY
            rounds += 1
            if retry_next and rounds >= TOP_MAX_ROUNDS:
                failed += len(retry_next)
                break
            pending = retry_next

    for page in iter_pages(service, query, call=call):
        if stats is not None:
            stats.found += len(page)
        if limit is not None:
            page = page[: max(0, limit - scanned - failed)]
            if not page:
                break
        process(page)
        if limit is not None and scanned + failed >= limit:
            break
    return counter, scanned, failed


def estimate_total(service, query: str, call=call):
    """Rough match count from `resultSizeEstimate` (None if unavailable)."""
    try:
        resp = call(service.users().messages().list(
            userId="me", q=query, maxResults=1, fields="resultSizeEstimate"))
    except HttpError:
        return None
    return resp.get("resultSizeEstimate") or None


def _top_eta(stats, scanned):
    """ETA from the listed-so-far total is unknown; use total if set."""
    if not stats.total or scanned <= 0:
        return None
    return stats.elapsed() / scanned * max(0, stats.total - scanned)


def _print_table(title, counter, top_n, total, width=60):
    print(f"\n{title}")
    print(f"{'#':>3}  {'Count':>8}  {'%':>6}  Sender")
    for rank, (key, n) in enumerate(counter.most_common(top_n), 1):
        pct = 100.0 * n / total if total else 0.0
        print(f"{rank:>3}  {n:>8}  {pct:5.1f}%  {_clean(key or '(unknown)', width)}")


def report_top_senders(counter, scanned, top_n, query, failed=0, elapsed=None):
    """Print the address and domain tables."""
    from collections import Counter

    domains = Counter()
    for addr, n in counter.items():
        domains[addr.rsplit("@", 1)[1] if "@" in addr else ""] += n
    print(f"Query: {_clean(query, 200)}")
    print(f"Scanned {scanned} messages ({failed} failed).")
    _print_table(f"Top {top_n} sender addresses", counter, top_n, scanned)
    _print_table(f"Top {top_n} sender domains", domains, top_n, scanned)
    if elapsed is not None:
        print(f"\nElapsed {_fmt_duration(elapsed)}. Nothing was modified or deleted.")


def main(argv=None, get_service=get_service, run_until_empty=run_until_empty,
         lock_path: Path = LOCK_FILE) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute",
        action="store_true",
        help="permanently delete matching messages (default is a dry run)",
    )
    parser.add_argument(
        "--empty-trash",
        action="store_true",
        help="also empty the Gmail Trash (query in:trash). Without --execute this "
        "only reports the count; with --execute it permanently deletes Trash",
    )
    parser.add_argument(
        "--top-senders",
        action="store_true",
        help="READ-ONLY: report top senders (addresses and domains) of a query",
    )
    parser.add_argument("--top-query", default=TOP_QUERY,
                        help=f"Gmail query for --top-senders (default: {TOP_QUERY})")
    parser.add_argument("--top-n", type=int, default=30,
                        help="rows per table for --top-senders (default 30)")
    parser.add_argument("--top-limit", type=int, default=None,
                        help="max messages to scan for --top-senders (default: no cap)")
    args = parser.parse_args(argv)

    if args.top_senders and (args.execute or args.empty_trash):
        parser.error("--top-senders is read-only and cannot be combined with "
                     "--execute or --empty-trash")
    if not args.top_senders and (args.top_limit is not None
                                 or args.top_query != TOP_QUERY or args.top_n != 30):
        parser.error("--top-query, --top-n and --top-limit require --top-senders")
    if args.top_n < 1 or (args.top_limit is not None and args.top_limit < 1):
        parser.error("--top-n and --top-limit must be positive")

    try:
        with RunLock(lock_path):
            service = get_service()
            if args.top_senders:
                total = estimate_total(service, args.top_query)
                if args.top_limit is not None:
                    total = min(total, args.top_limit) if total else args.top_limit
                if total:
                    print(f"Scanning ~{total} messages (estimate).", file=sys.stderr)
                stats = Stats(total)
                counter, scanned, failed = top_senders(
                    service, args.top_query, limit=args.top_limit, stats=stats
                )
                report_top_senders(counter, scanned, args.top_n, args.top_query,
                                   failed, stats.elapsed())
                return 1 if failed else 0
            if not args.execute:
                dry_run(service)
                if args.empty_trash:
                    print("\n=== Trash step (in:trash) ===")
                    dry_run(
                        service, TRASH_QUERY, include_spam_trash=True,
                        hint="Re-run with --execute --empty-trash to permanently "
                        "delete the Trash.",
                    )
                return 0
            total = count_matches(service)
            print(f"Found {total} matching messages; deleting.", file=sys.stderr)
            stats = Stats(total)
            _f, _d, _x, _passes, _capped = run_until_empty(service, QUERY, stats=stats)
            print(stats.summary_line())
            failed = stats.failed
            if args.empty_trash:
                print("\n=== Trash step (in:trash): permanently deleting ===")
                trash_total = count_matches(service, TRASH_QUERY, include_spam_trash=True)
                print(f"Found {trash_total} messages in Trash; deleting.", file=sys.stderr)
                trash_stats = Stats(trash_total)
                run_until_empty(
                    service, TRASH_QUERY, stats=trash_stats, include_spam_trash=True
                )
                print(f"Trash {trash_stats.summary_line()}")
                failed += trash_stats.failed
            return 1 if failed else 0
    except LockError as exc:
        print(f"ERROR: {exc}; another cleanup is running.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
