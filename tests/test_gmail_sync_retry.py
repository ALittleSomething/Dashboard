#!/usr/bin/env python3
"""Tests for Gmail sync retry/backoff + last_successful_run + alerts
(roadmap item 5, 1 Dec 2026).

The real Gmail connector is NEVER called here: subprocess.run is
mocked, and main() is driven with mocked search/read + a fake
DashboardAPI. All state files are temp files — never the real
scripts/.gmail_payment_sync_state.json.

Run:  python -m pytest tests/test_gmail_sync_retry.py -q
   or python tests/test_gmail_sync_retry.py  (stdlib unittest)
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

import gmail_payment_sync as gsync  # noqa: E402
from gmail_payment_sync import (  # noqa: E402
    GmailSyncError, get_last_successful_run, load_state, main,
    read_gmail, run_gmail, search_gmail, search_window)

# Minimal REAL-shape Uber receipt (same body as test_payment_sync.py).
UBER_BODY = (
    "30 Nov 2026\n\n16:04\n\n30 Nov 2026 , 16:04\n\n"
    "| Thanks for your ticket purchase, Ton"
    "We hope you enjoy your trip. | |\n\n"
    "| Total | £0.00 |\n\n"
    "| Fare | £4.20 |\n\n| Promotion | -£4.20 |\n\n"
    "Trip details\n| Outbound, 5 Dec 2026 |\n"
    "| 08:24 - Liverpool James Street |\n"
    "| 08:36 - Birkenhead Central |\n"
    "| Return, 5 Dec 2026 |\n\n"
    "| Booking number | TJBR7L2C |\n"
)


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=["gmail"], returncode=returncode,
                                      stdout=stdout, stderr=stderr)


def _ok_result(messages):
    return _completed(stdout=json.dumps({"messages": messages}))


class FakeSleep:
    """Records backoff delays instead of waiting."""

    def __init__(self):
        self.delays = []

    def __call__(self, seconds):
        self.delays.append(seconds)


class FakeAPI:
    """Stand-in for DashboardAPI: no network, no SSH."""

    def __init__(self, *args, **kwargs):
        self.posted = []
        self.months_asked = []

    def list_transactions(self, month):
        self.months_asked.append(month)
        return []

    def list_accounts(self):
        return [{"id": 1, "name": "Revolut Main"}]

    def list_categories(self, kind="transaction"):
        return [{"id": 1, "name": "Transport", "kind": "transaction"},
                {"id": 4, "name": "Groceries", "kind": "transaction"}]

    def resolve_shop(self, merchant):
        return {"shop_id": None, "match": None, "suggestion": None}

    def post_transaction(self, payment, account_id=None, shop_id=None,
                         category_id=None):
        self.posted.append((payment, account_id, shop_id, category_id))
        return {"id": 99}


def _uber_triage_and_body(mid="msg-uber-1"):
    triage = {mid: {"id": mid}}
    body = {mid: {"id": mid,
                  "from": {"email": "noreply@uber.com",
                           "name": "Uber Receipts"},
                  "subject": "Uber: Your receipt",
                  "body_text": UBER_BODY,
                  "message_sent_at": {"user_local": "2026-11-30 16:04:00"}}}
    return triage, body


class TestRetryHelper(unittest.TestCase):
    def test_succeeds_after_two_transient_failures(self):
        sleep = FakeSleep()
        calls = {"n": 0}

        def fake_run(*a, **k):
            calls["n"] += 1
            if calls["n"] < 3:
                return _completed(returncode=1,
                                  stderr="429 Too Many Requests")
            return _ok_result([{"id": "m1"}])

        with mock.patch.object(gsync.subprocess, "run", fake_run):
            data = run_gmail(["+triage"], sleep=sleep)
        self.assertEqual(data, {"messages": [{"id": "m1"}]})
        self.assertEqual(calls["n"], 3)
        # Exponential backoff: 30s, then 60s.
        self.assertEqual(sleep.delays, [30, 60])

    def test_gives_up_after_three_transient_failures(self):
        sleep = FakeSleep()

        def fake_run(*a, **k):
            return _completed(returncode=1,
                              stderr="connector_rate_limited")

        with mock.patch.object(gsync.subprocess, "run", fake_run):
            with self.assertRaises(GmailSyncError) as ctx:
                run_gmail(["+triage"], sleep=sleep)
        self.assertTrue(ctx.exception.transient)
        # 3 attempts, 2 sleeps — never retries forever.
        self.assertEqual(sleep.delays, [30, 60])

    def test_timeout_is_transient_and_retried(self):
        sleep = FakeSleep()
        calls = {"n": 0}

        def fake_run(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise subprocess.TimeoutExpired(cmd="gmail", timeout=60)
            return _ok_result([])

        with mock.patch.object(gsync.subprocess, "run", fake_run):
            self.assertEqual(run_gmail(["+triage"], sleep=sleep),
                             {"messages": []})
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sleep.delays, [30])

    def test_non_transient_error_is_not_retried(self):
        sleep = FakeSleep()
        calls = {"n": 0}

        def fake_run(*a, **k):
            calls["n"] += 1
            return _completed(returncode=1,
                              stderr="permission denied: bad credentials")

        with mock.patch.object(gsync.subprocess, "run", fake_run):
            with self.assertRaises(GmailSyncError) as ctx:
                run_gmail(["+triage"], sleep=sleep)
        self.assertFalse(ctx.exception.transient)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(sleep.delays, [])

    def test_non_json_output_is_transient(self):
        sleep = FakeSleep()
        calls = {"n": 0}

        def fake_run(*a, **k):
            calls["n"] += 1
            if calls["n"] < 2:
                return _completed(stdout="<html>not json</html>")
            return _ok_result([])

        with mock.patch.object(gsync.subprocess, "run", fake_run):
            self.assertEqual(run_gmail(["+triage"], sleep=sleep),
                             {"messages": []})
        self.assertEqual(calls["n"], 2)


class TestSearchAndReadPropagateFailures(unittest.TestCase):
    def test_search_gmail_raises_when_a_query_fails(self):
        # First query ok, second fails after retries: no partial result.
        def fake_run_gmail(args, sleep=None):
            if "from:uber.com" in " ".join(args):
                return {"messages": [{"id": "m1"}]}
            raise GmailSyncError("429 Too Many Requests", transient=True)

        with mock.patch.object(gsync, "run_gmail", fake_run_gmail):
            with self.assertRaises(GmailSyncError):
                search_gmail("2026/11/28", 20)

    def test_read_gmail_raises_on_failure(self):
        def fake_run_gmail(args, sleep=None):
            raise GmailSyncError("Gmail CLI error: 503", transient=True)

        with mock.patch.object(gsync, "run_gmail", fake_run_gmail):
            with self.assertRaises(GmailSyncError):
                read_gmail(["m1"])

    def test_read_gmail_empty_ids_never_calls_cli(self):
        with mock.patch.object(gsync, "run_gmail") as m:
            self.assertEqual(read_gmail([]), {})
            m.assert_not_called()


class TestSearchWindow(unittest.TestCase):
    def test_first_run_falls_back_to_since_days(self):
        today = date.today()
        after, start, capped = search_window({"processed_ids": []}, 3,
                                             today=today)
        self.assertEqual(start, today - timedelta(days=3))
        self.assertEqual(after, start.strftime("%Y/%m/%d"))
        self.assertFalse(capped)

    def test_old_last_successful_run_widens_window(self):
        today = date.today()
        old = (today - timedelta(days=10)).isoformat()
        state = {"last_successful_run": old + "T10:00:00"}
        after, start, capped = search_window(state, 3, today=today)
        self.assertEqual(start, today - timedelta(days=10))
        self.assertFalse(capped)

    def test_recent_last_successful_run_never_narrows_below_backstop(self):
        today = date.today()
        recent = (today - timedelta(days=1)).isoformat()
        state = {"last_successful_run": recent + "T10:00:00"}
        after, start, capped = search_window(state, 3, today=today)
        # Backstop (3 days) still wins: re-scanning is cheap, dedupe
        # makes it safe, and same-day late arrivals stay covered.
        self.assertEqual(start, today - timedelta(days=3))
        self.assertFalse(capped)

    def test_lookback_capped_at_30_days(self):
        today = date.today()
        old = (today - timedelta(days=60)).isoformat()
        state = {"last_successful_run": old + "T10:00:00"}
        after, start, capped = search_window(state, 3, today=today)
        self.assertTrue(capped)
        self.assertEqual(start, today - timedelta(days=30))

    def test_legacy_last_run_key_anchors_window(self):
        today = date.today()
        old = (today - timedelta(days=8)).isoformat()
        # Pre-item-5 state files only have last_run.
        state = {"last_run": old + "T02:04:12"}
        self.assertIsNotNone(get_last_successful_run(state))
        _, start, _ = search_window(state, 3, today=today)
        self.assertEqual(start, today - timedelta(days=8))

    def test_unparseable_last_successful_run_falls_back(self):
        today = date.today()
        state = {"last_successful_run": "not-a-date"}
        _, start, capped = search_window(state, 3, today=today)
        self.assertEqual(start, today - timedelta(days=3))
        self.assertFalse(capped)


class TestMainLastSuccessfulRun(unittest.TestCase):
    def _tmp_state(self, initial=None):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(initial or {"processed_ids": []}, f)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def _run_post(self, state_path, triage_body=None):
        triage, body = triage_body or _uber_triage_and_body()
        out, err = io.StringIO(), io.StringIO()
        api_holder = {}

        class RecordingAPI(FakeAPI):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                api_holder["api"] = self

        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", RecordingAPI), \
                mock.patch.object(gsync, "search_gmail",
                                  return_value=triage), \
                mock.patch.object(gsync, "read_gmail", return_value=body):
            rc = main(["--post", "--state", state_path, "--since-days",
                       "3"])
        return rc, out.getvalue(), err.getvalue(), api_holder.get("api")

    def test_successful_post_advances_last_successful_run(self):
        path = self._tmp_state()
        rc, out, err, api = self._run_post(path)
        self.assertEqual(rc, 0)
        self.assertEqual(len(api.posted), 1)
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        self.assertIn("last_successful_run", state)
        self.assertIsNotNone(state["last_successful_run"])
        # Legacy key kept alongside for back-compat.
        self.assertEqual(state["last_run"],
                         state["last_successful_run"])
        self.assertIn("msg-uber-1", state["processed_ids"])

    def test_failed_run_does_not_advance_last_successful_run(self):
        old = "2026-11-28T10:00:00"
        path = self._tmp_state({"processed_ids": [],
                                "last_successful_run": old,
                                "last_run": old})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", FakeAPI), \
                mock.patch.object(
                    gsync, "search_gmail",
                    side_effect=GmailSyncError("429 Too Many Requests",
                                               transient=True)):
            rc = main(["--post", "--state", path, "--since-days", "3"])
        self.assertNotEqual(rc, 0)
        self.assertIn("ALERT", err.getvalue())
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        self.assertEqual(state["last_successful_run"], old)
        self.assertEqual(state["last_run"], old)

    def test_failed_run_alert_names_uncovered_window(self):
        old = "2026-11-28T10:00:00"
        path = self._tmp_state({"processed_ids": [],
                                "last_successful_run": old})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", FakeAPI), \
                mock.patch.object(
                    gsync, "search_gmail",
                    side_effect=GmailSyncError(
                        "Gmail CLI error: connector_rate_limited",
                        transient=True)):
            rc = main(["--post", "--state", path, "--since-days", "3"])
        self.assertNotEqual(rc, 0)
        alert = err.getvalue()
        self.assertIn("ALERT: Gmail sync FAILED", alert)
        self.assertIn("2026/11/28", alert)  # uncovered window start
        self.assertIn("last_successful_run", alert)

    def test_empty_successful_run_exits_zero_silently(self):
        path = self._tmp_state()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", FakeAPI), \
                mock.patch.object(gsync, "search_gmail",
                                  return_value={}), \
                mock.patch.object(gsync, "read_gmail", return_value={}):
            rc = main(["--post", "--state", path, "--since-days", "3"])
        self.assertEqual(rc, 0)
        self.assertNotIn("ALERT", out.getvalue() + err.getvalue())
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        self.assertIsNotNone(state["last_successful_run"])

    def test_dry_run_leaves_state_untouched(self):
        path = self._tmp_state()
        triage, body = _uber_triage_and_body()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", FakeAPI), \
                mock.patch.object(gsync, "search_gmail",
                                  return_value=triage), \
                mock.patch.object(gsync, "read_gmail", return_value=body):
            rc = main(["--state", path, "--since-days", "3"])
        self.assertEqual(rc, 0)
        self.assertNotIn("ALERT", out.getvalue() + err.getvalue())
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        self.assertIsNone(state.get("last_successful_run"))
        self.assertEqual(state["processed_ids"], [])

    def test_old_last_successful_run_widens_search_in_main(self):
        today = date.today()
        old_date = today - timedelta(days=10)
        path = self._tmp_state(
            {"processed_ids": [],
             "last_successful_run": old_date.isoformat() + "T10:00:00"})
        seen = {}

        def fake_search(after, max_results):
            seen["after"] = after
            return {}

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", FakeAPI), \
                mock.patch.object(gsync, "search_gmail", fake_search), \
                mock.patch.object(gsync, "read_gmail", return_value={}):
            rc = main(["--post", "--state", path, "--since-days", "3"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["after"], old_date.strftime("%Y/%m/%d"))

    def test_cap_hit_is_reported_in_main(self):
        today = date.today()
        old_date = today - timedelta(days=60)
        path = self._tmp_state(
            {"processed_ids": [],
             "last_successful_run": old_date.isoformat() + "T10:00:00"})
        seen = {}

        def fake_search(after, max_results):
            seen["after"] = after
            return {}

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", FakeAPI), \
                mock.patch.object(gsync, "search_gmail", fake_search), \
                mock.patch.object(gsync, "read_gmail", return_value={}):
            rc = main(["--post", "--state", path, "--since-days", "3"])
        self.assertEqual(rc, 0)
        self.assertEqual(seen["after"],
                         (today - timedelta(days=30)).strftime("%Y/%m/%d"))
        self.assertIn("capped at 30 days", err.getvalue())

    def test_widened_window_fetches_all_months_it_touches(self):
        # A 10-day-old last success spanning a month boundary must
        # dedupe against every month in the window, not just the
        # --since-days months.
        today = date.today()
        old_date = today - timedelta(days=10)
        path = self._tmp_state(
            {"processed_ids": [],
             "last_successful_run": old_date.isoformat() + "T10:00:00"})
        api_holder = {}
        out, err = io.StringIO(), io.StringIO()

        class RecordingAPI(FakeAPI):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                api_holder["api"] = self

        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", RecordingAPI), \
                mock.patch.object(gsync, "search_gmail",
                                  return_value={}), \
                mock.patch.object(gsync, "read_gmail", return_value={}):
            rc = main(["--post", "--state", path, "--since-days", "3"])
        self.assertEqual(rc, 0)
        months = api_holder["api"].months_asked
        self.assertIn(old_date.strftime("%Y-%m"), months)
        self.assertIn(today.strftime("%Y-%m"), months)


class TestMainShopCategoryResolve(unittest.TestCase):
    """main() resolves shop_id + category_id through the API when
    posting (audit C2/B20) — and never invents a shop."""

    def _tmp_state(self, initial=None):
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(initial or {"processed_ids": []}, f)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def _run_post(self, state_path, api_cls):
        triage, body = _uber_triage_and_body()
        out, err = io.StringIO(), io.StringIO()
        api_holder = {}

        class RecordingAPI(api_cls):
            def __init__(self, *a, **k):
                super().__init__(*a, **k)
                api_holder["api"] = self

        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err), \
                mock.patch.object(gsync, "DashboardAPI", RecordingAPI), \
                mock.patch.object(gsync, "search_gmail",
                                  return_value=triage), \
                mock.patch.object(gsync, "read_gmail", return_value=body):
            rc = main(["--post", "--state", state_path, "--since-days",
                       "3"])
        return rc, out.getvalue(), err.getvalue(), api_holder.get("api")

    def test_post_carries_resolved_category_id_no_shop(self):
        # Uber (Merseyrail) matches no shop; Transport resolves to id 1.
        path = self._tmp_state()
        rc, out, err, api = self._run_post(path, FakeAPI)
        self.assertEqual(rc, 0)
        self.assertEqual(len(api.posted), 1)
        payment, account_id, shop_id, category_id = api.posted[0]
        self.assertEqual(payment["merchant"], "Uber (Merseyrail)")
        self.assertIsNone(shop_id)
        self.assertEqual(category_id, 1)
        self.assertIn("category_id=1", out)
        self.assertIn("shop_id=None", out)

    def test_post_carries_resolved_shop_id(self):
        class ShopAPI(FakeAPI):
            def resolve_shop(self, merchant):
                return {"shop_id": 7, "match": "alias_exact",
                        "suggestion": None}

        path = self._tmp_state()
        rc, out, err, api = self._run_post(path, ShopAPI)
        self.assertEqual(rc, 0)
        _payment, _aid, shop_id, category_id = api.posted[0]
        self.assertEqual(shop_id, 7)
        self.assertEqual(category_id, 1)

    def test_unreachable_shop_api_posts_without_shop_and_notes_it(self):
        class DownAPI(FakeAPI):
            def resolve_shop(self, merchant):
                return None  # API unreachable

        path = self._tmp_state()
        rc, out, err, api = self._run_post(path, DownAPI)
        self.assertEqual(rc, 0)
        payment, _aid, shop_id, _cat = api.posted[0]
        self.assertIsNone(shop_id)
        self.assertIn("[shop unresolved", payment["note"])
        self.assertIn("WARN", err)
        self.assertIn("shop resolve failed", err)


class TestLoadState(unittest.TestCase):
    def test_defaults_include_last_successful_run(self):
        with tempfile.TemporaryDirectory() as d:
            state = load_state(os.path.join(d, "missing.json"))
        self.assertIsNone(state["last_successful_run"])
        self.assertEqual(state["processed_ids"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
