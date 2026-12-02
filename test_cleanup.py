"""Unit tests with mocked Gmail service. No network, no real sleeping."""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httplib2
from googleapiclient.errors import HttpError

import cleanup


def http_error(status, reason=None):
    body = {"error": {"errors": [{"reason": reason}] if reason else []}}
    return HttpError(httplib2.Response({"status": status}), json.dumps(body).encode())


class FakeRequest:
    """Request whose execute() yields queued results (exceptions are raised)."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    def execute(self, num_retries=0):
        self.calls += 1
        r = self.results.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def quiet():
    return contextlib.redirect_stderr(io.StringIO())


class RetryClassificationTests(unittest.TestCase):
    def test_retryable_statuses(self):
        for status in (429, 500, 503, 599):
            self.assertTrue(cleanup._retryable(http_error(status)), status)

    def test_403_only_for_rate_limit_reasons(self):
        self.assertTrue(cleanup._retryable(http_error(403, "rateLimitExceeded")))
        self.assertTrue(cleanup._retryable(http_error(403, "userRateLimitExceeded")))
        self.assertFalse(cleanup._retryable(http_error(403, "forbidden")))
        self.assertFalse(cleanup._retryable(http_error(403)))

    def test_non_retryable(self):
        for status in (400, 401, 404):
            self.assertFalse(cleanup._retryable(http_error(status)), status)
        self.assertFalse(cleanup._retryable(ValueError("x")))

    def test_malformed_body_is_not_rate_limit(self):
        exc = HttpError(httplib2.Response({"status": 403}), b"not json")
        self.assertFalse(cleanup._retryable(exc))


class CallBackoffTests(unittest.TestCase):
    def test_success_no_sleep(self):
        sleeps = []
        self.assertEqual(cleanup.call(FakeRequest([{"ok": 1}]), sleep=sleeps.append), {"ok": 1})
        self.assertEqual(sleeps, [])

    def test_retries_then_succeeds(self):
        req = FakeRequest([http_error(429), http_error(503), {"ok": 1}])
        sleeps = []
        with quiet():
            self.assertEqual(cleanup.call(req, sleep=sleeps.append), {"ok": 1})
        self.assertEqual(req.calls, 3)
        self.assertEqual(len(sleeps), 2)

    def test_backoff_bounds_grow_exponentially_and_cap(self):
        n = 10
        req = FakeRequest([http_error(500)] * n + [{}])
        sleeps = []
        # Max jitter: uniform returns its upper bound.
        with quiet(), mock.patch("cleanup.random.uniform", side_effect=lambda a, b: b):
            cleanup.call(req, retries=n, sleep=sleeps.append)
        expected = [min(cleanup.BACKOFF_CAP, cleanup.BACKOFF_BASE * 2**i) for i in range(n)]
        self.assertEqual(sleeps, expected)
        self.assertEqual(max(sleeps), cleanup.BACKOFF_CAP)

    def test_jitter_within_bounds(self):
        req = FakeRequest([http_error(500)] * 3 + [{}])
        sleeps = []
        with quiet():
            cleanup.call(req, sleep=sleeps.append)
        for i, s in enumerate(sleeps):
            self.assertTrue(0 <= s <= cleanup.BACKOFF_BASE * 2**i)

    def test_gives_up_after_retries(self):
        req = FakeRequest([http_error(500)] * 4)
        sleeps = []
        with quiet(), self.assertRaises(HttpError):
            cleanup.call(req, retries=3, sleep=sleeps.append)
        self.assertEqual(req.calls, 4)
        self.assertEqual(len(sleeps), 3)

    def test_non_retryable_raises_immediately(self):
        req = FakeRequest([http_error(404)])
        sleeps = []
        with self.assertRaises(HttpError):
            cleanup.call(req, sleep=sleeps.append)
        self.assertEqual(req.calls, 1)
        self.assertEqual(sleeps, [])


class FakeService:
    """Records batchDelete calls; list pages are provided via a fake iter_pages."""

    def __init__(self, fail=False):
        self.batches = []
        self.fail = fail

    def users(self):
        return self

    def messages(self):
        return self

    def batchDelete(self, userId, body):
        self.batches.append(list(body["ids"]))
        return FakeRequest([http_error(400)] if self.fail else [{}])


def pages_of(*sizes):
    def fake(service, query, call=cleanup.call):
        n = 0
        for size in sizes:
            yield [f"id{n + i}" for i in range(size)]
            n += size

    return fake


class BatchingTests(unittest.TestCase):
    def run_pass(self, *sizes, service=None):
        service = service or FakeService()
        with quiet():
            result = cleanup.run_pass(service, "q", iter_pages=pages_of(*sizes))
        return service, result

    def test_batch_size_constant(self):
        self.assertEqual(cleanup.BATCH_SIZE, 1000)

    def test_splits_at_1000_and_flushes_remainder(self):
        service, result = self.run_pass(500, 500, 500, 500, 300)  # 2300 ids
        self.assertEqual([len(b) for b in service.batches], [1000, 1000, 300])
        self.assertEqual(result, (2300, 2300, 0))

    def test_exactly_1000_is_one_batch(self):
        service, result = self.run_pass(500, 500)
        self.assertEqual([len(b) for b in service.batches], [1000])
        self.assertEqual(result, (1000, 1000, 0))

    def test_999_flushed_as_single_batch(self):
        service, _ = self.run_pass(999)
        self.assertEqual([len(b) for b in service.batches], [999])

    def test_ids_preserved_in_order_without_duplicates(self):
        service, _ = self.run_pass(500, 500, 250)
        flat = [i for b in service.batches for i in b]
        self.assertEqual(flat, [f"id{i}" for i in range(1250)])

    def test_no_ids_no_calls(self):
        service, result = self.run_pass()
        self.assertEqual(service.batches, [])
        self.assertEqual(result, (0, 0, 0))

    def test_failed_batch_counted_not_raised(self):
        service, result = self.run_pass(300, service=FakeService(fail=True))
        self.assertEqual(result, (300, 0, 300))


class TerminationTests(unittest.TestCase):
    def run_loop(self, deletions, max_passes=20):
        seq = iter(deletions)
        calls = []

        def fake_pass(service, query):
            d = next(seq)
            calls.append(d)
            return d, d, 0

        with quiet():
            result = cleanup.run_until_empty(None, "q", max_passes=max_passes, run_pass=fake_pass)
        return result, calls

    def test_stops_when_pass_deletes_zero(self):
        (found, deleted, failed, passes, capped), calls = self.run_loop([5, 3, 0, 9])
        self.assertEqual((deleted, passes, capped), (8, 3, False))
        self.assertEqual(calls, [5, 3, 0])

    def test_first_pass_empty_stops_immediately(self):
        (_, deleted, _, passes, capped), _ = self.run_loop([0])
        self.assertEqual((deleted, passes, capped), (0, 1, False))

    def test_all_batches_failing_terminates(self):
        def failing_pass(service, query):
            return 10, 0, 10

        with quiet():
            _, deleted, failed, passes, capped = cleanup.run_until_empty(
                None, "q", run_pass=failing_pass
            )
        self.assertEqual((deleted, failed, passes, capped), (0, 10, 1, False))

    def test_max_passes_cap(self):
        (_, deleted, _, passes, capped), _ = self.run_loop([1] * 5, max_passes=3)
        self.assertEqual((deleted, passes, capped), (3, 3, True))


class ListService:
    """Records messages.list kwargs and batchDelete calls. No network."""

    def __init__(self, n=3):
        self.list_calls = []
        self.batch_calls = []
        self.n = n

    def users(self):
        return self

    def messages(self):
        return self

    def list(self, **kwargs):
        self.list_calls.append(kwargs)
        return FakeRequest([{"messages": [{"id": f"m{i}"} for i in range(self.n)]}])

    def get(self, **kwargs):
        return FakeRequest([{"payload": {"headers": [
            {"name": "From", "value": "a@example.com"},
            {"name": "Subject", "value": "hi"}]}}])

    def batchDelete(self, userId, body):
        self.batch_calls.append(list(body["ids"]))
        return FakeRequest([{}])


class EmptyTrashTests(unittest.TestCase):
    def run_main(self, argv, service=None, run_until_empty=None):
        service = service or ListService()
        out = io.StringIO()
        kwargs = {"run_until_empty": run_until_empty} if run_until_empty else {}
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(out), quiet():
            rc = cleanup.main(argv, get_service=lambda: service,
                              lock_path=Path(d) / "lock", **kwargs)
        return rc, service, out.getvalue()

    def test_iter_pages_default_omits_include_spam_trash(self):
        service = ListService()
        list(cleanup.iter_pages(service, cleanup.QUERY))
        self.assertNotIn("includeSpamTrash", service.list_calls[0])

    def test_iter_pages_passes_include_spam_trash_when_asked(self):
        service = ListService()
        list(cleanup.iter_pages(service, "in:trash", include_spam_trash=True))
        self.assertIs(service.list_calls[0]["includeSpamTrash"], True)

    def test_run_until_empty_forwards_flag_only_when_set(self):
        seen = []

        def fake_pass(service, query, **kw):
            seen.append(kw)
            return 0, 0, 0

        with quiet():
            cleanup.run_until_empty(None, "q", run_pass=fake_pass)
            cleanup.run_until_empty(None, "q", run_pass=fake_pass, include_spam_trash=True)
        self.assertEqual(seen, [{}, {"include_spam_trash": True}])

    def test_flag_off_by_default_dry_run_unchanged(self):
        rc, service, out = self.run_main([])
        self.assertEqual(rc, 0)
        self.assertEqual([c["q"] for c in service.list_calls], [cleanup.QUERY])
        self.assertTrue(all("includeSpamTrash" not in c for c in service.list_calls))
        self.assertNotIn("Trash", out)

    def test_flag_off_by_default_execute_never_lists_trash(self):
        calls = []

        def fake_run(service, query, **kw):
            calls.append((query, kw))
            return 0, 0, 0, 1, False

        rc, service, _ = self.run_main(["--execute"], ListService(0), fake_run)
        self.assertEqual(rc, 0)
        self.assertEqual([c[0] for c in calls], [cleanup.QUERY])
        self.assertTrue(all("includeSpamTrash" not in c for c in service.list_calls))

    def test_dry_run_with_empty_trash_never_deletes(self):
        rc, service, out = self.run_main(["--empty-trash"])
        self.assertEqual(rc, 0)
        self.assertEqual(service.batch_calls, [])
        by_query = {c["q"]: c for c in service.list_calls}
        self.assertNotIn("includeSpamTrash", by_query[cleanup.QUERY])
        self.assertIs(by_query["in:trash"]["includeSpamTrash"], True)
        self.assertIn("Trash step", out)

    def test_execute_empty_trash_flag_only_on_trash_step(self):
        calls = []

        def fake_run(service, query, **kw):
            calls.append((query, kw))
            return 0, 0, 0, 1, False

        rc, service, out = self.run_main(["--execute", "--empty-trash"], ListService(0), fake_run)
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], cleanup.QUERY)
        self.assertNotIn("include_spam_trash", calls[0][1])
        self.assertEqual(calls[1][0], "in:trash")
        self.assertIs(calls[1][1]["include_spam_trash"], True)
        self.assertIn("Trash Summary:", out)
        for c in service.list_calls:
            self.assertEqual(c.get("includeSpamTrash"), True if c["q"] == "in:trash" else None)

    def test_trash_failures_give_nonzero_exit(self):
        def fake_run(service, query, stats=None, **kw):
            if query == "in:trash":
                stats.failed += 1
            return 0, 0, 0, 1, False

        rc, _, _ = self.run_main(["--execute", "--empty-trash"], ListService(0), fake_run)
        self.assertEqual(rc, 1)


class FakeBatch:
    def __init__(self, service):
        self.service, self.items = service, []

    def add(self, request, callback=None):
        self.items.append((request, callback))

    def execute(self, http=None):  # same signature as BatchHttpRequest
        self.service.batch_sizes.append(len(self.items))
        for request, cb in self.items:
            mid = request.mid
            self.service.attempts[mid] = self.service.attempts.get(mid, 0) + 1
            if self.service.fail_once.pop(mid, None):
                cb(mid, None, http_error(429, "rateLimitExceeded"))
            elif mid in self.service.missing:
                cb(mid, None, http_error(404))
            else:
                cb(mid, {"id": mid, "payload": {"headers": [
                    {"name": "From", "value": self.service.froms[mid]}]}}, None)


class TopService:
    """Fake Gmail service for --top-senders; records every call."""

    def __init__(self, froms, fail_once=(), missing=()):
        self.froms, self.fail_once = froms, {m: True for m in fail_once}
        self.missing = set(missing)
        self.batch_sizes, self.attempts, self.calls = [], {}, []

    def new_batch_http_request(self):
        return FakeBatch(self)

    def users(self):
        return self

    def messages(self):
        return self

    def get(self, **kw):
        self.calls.append(("get", kw))
        return mock.Mock(mid=kw["id"])

    def list(self, **kw):  # read-only: used for the resultSizeEstimate
        return mock.Mock(execute=lambda num_retries=0: {"resultSizeEstimate": 5})

    def __getattr__(self, name):  # any other call (delete/trash/modify) is recorded
        if name.startswith("_"):
            raise AttributeError(name)
        self.calls.append((name, None))
        raise AssertionError(f"unexpected write call {name}")


def fake_pages(ids, size=7):
    def fake(service, query, call=cleanup.call):
        for i in range(0, len(ids), size):
            yield ids[i:i + size]
    return fake


class TopSendersTests(unittest.TestCase):
    FROMS = {
        "1": "Alice <A@Example.com>",
        "2": "a@example.com",
        "3": '"Bob" <bob@news.example.com>',
        "4": "",
        "5": "Carol <carol@other.org>",
    }

    def run_top(self, service, limit=None, ids=None):
        ids = ids or list(service.froms)
        with quiet():
            return cleanup.top_senders(
                service, limit=limit, iter_pages=fake_pages(ids),
                sleep=lambda s: None,
            )

    def test_address_parsing(self):
        self.assertEqual(cleanup._sender_address("Alice <A@Example.com>"), "a@example.com")
        self.assertEqual(cleanup._sender_address("x@y.org"), "x@y.org")
        self.assertEqual(cleanup._sender_address(""), "")

    def test_counting_and_only_from_metadata_requested(self):
        svc = TopService(self.FROMS)
        counter, scanned, failed = self.run_top(svc)
        self.assertEqual(counter["a@example.com"], 2)
        self.assertEqual(counter["bob@news.example.com"], 1)
        self.assertEqual(counter[""], 1)
        self.assertEqual((scanned, failed), (5, 0))
        for name, kw in svc.calls:
            self.assertEqual(name, "get")
            self.assertEqual(kw["format"], "metadata")
            self.assertEqual(kw["metadataHeaders"], ["From"])
            self.assertEqual(kw["fields"], "id,payload/headers")

    def test_limit_caps_scanned(self):
        froms = {str(i): f"u{i}@x.com" for i in range(30)}
        counter, scanned, _ = self.run_top(TopService(froms), limit=10)
        self.assertEqual(scanned, 10)
        self.assertEqual(sum(counter.values()), 10)

    def test_429_retried_with_smaller_batch(self):
        svc = TopService(self.FROMS, fail_once=["2"])
        counter, scanned, failed = self.run_top(svc)
        self.assertEqual((scanned, failed), (5, 0))
        self.assertEqual(svc.attempts["2"], 2)
        self.assertEqual(counter["a@example.com"], 2)
        self.assertLess(svc.batch_sizes[-1], 5)

    def test_missing_message_counted_as_failed(self):
        svc = TopService(self.FROMS, missing=["5"])
        _c, scanned, failed = self.run_top(svc)
        self.assertEqual((scanned, failed), (4, 1))

    def test_never_calls_delete_or_write(self):
        svc = TopService(self.FROMS)
        self.run_top(svc)
        self.assertTrue(all(name == "get" for name, _ in svc.calls))

    def test_report_tables(self):
        from collections import Counter
        c = Counter({"a@x.com": 3, "b@x.com": 1, "c@y.org": 1})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cleanup.report_top_senders(c, 5, 2, "in:inbox")
        text = out.getvalue()
        self.assertIn("a@x.com", text)
        self.assertIn("x.com", text)
        self.assertIn("80.0%", text)  # x.com domain: 4 of 5


class TopSendersCliTests(unittest.TestCase):
    def run_main(self, argv):
        service = TopService({"1": "a@b.com"})
        calls = []

        def get_service():
            calls.append(1)
            return service

        with tempfile.TemporaryDirectory() as d, quiet(), \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(cleanup, "iter_pages", fake_pages(["1"])), \
                mock.patch.object(cleanup, "top_senders", wraps=cleanup.top_senders):
            rc = cleanup.main(argv, get_service=get_service,
                              lock_path=Path(d) / "lock")
        return rc, out.getvalue(), calls, service

    def test_rejects_execute_and_empty_trash(self):
        for extra in ("--execute", "--empty-trash"):
            with self.assertRaises(SystemExit) as cm, quiet():
                cleanup.main(["--top-senders", extra],
                             get_service=lambda: self.fail("service built"))
            self.assertEqual(cm.exception.code, 2)

    def test_top_options_require_top_senders(self):
        with self.assertRaises(SystemExit) as cm, quiet():
            cleanup.main(["--top-limit", "5"], get_service=lambda: None)
        self.assertEqual(cm.exception.code, 2)

    def test_runs_read_only(self):
        with mock.patch.object(cleanup, "top_senders",
                               return_value=(__import__("collections").Counter({"a@b.com": 1}), 1, 0)):
            rc, out, calls, _svc = self.run_main(["--top-senders", "--top-n", "3"])
        self.assertEqual(rc, 0)
        self.assertIn("a@b.com", out)


class QueryTests(unittest.TestCase):
    Q = cleanup.QUERY

    def test_every_domain_exactly_once(self):
        self.assertEqual(len(cleanup.SENDER_DOMAINS), 25)
        for d in cleanup.SENDER_DOMAINS:
            self.assertEqual(self.Q.count(d), 1, d)

    def test_domain_order_kept(self):
        pos = [self.Q.index(d) for d in cleanup.SENDER_DOMAINS]
        self.assertEqual(pos, sorted(pos))

    def test_parentheses_balanced(self):
        depth = 0
        for ch in self.Q:
            depth += (ch == "(") - (ch == ")")
            self.assertGreaterEqual(depth, 0)
        self.assertEqual(depth, 0)

    def test_category_exclusions_only_on_category_branch(self):
        head, sender = self.Q.split(" OR from:(", 1)
        self.assertEqual(head.count("-category:primary"), 1)
        self.assertEqual(head.count("-category:forums"), 1)
        self.assertEqual(self.Q.count("-category:primary"), 1)
        self.assertEqual(self.Q.count("-category:forums"), 1)
        sender_clause = sender.split(")", 1)[0]
        self.assertNotIn("category:", sender_clause)

    def test_whole_query_constraints(self):
        tail = self.Q.rsplit(")", 1)[1]
        for tok in ("older_than:30d", "-is:starred", "-is:important",
                    "-in:sent", "-in:drafts"):
            self.assertEqual(self.Q.count(tok), 1, tok)
            self.assertIn(tok, tail)


if __name__ == "__main__":
    unittest.main()
