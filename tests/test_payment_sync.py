#!/usr/bin/env python3
"""Tests for payment automation (Worker D, 2026-11-30).

Fixtures are labelled by grounding:
- REAL: text copied verbatim from Wenura's Gmail / phone on 30 Nov 2026.
- SYNTHETIC: invented examples for formats not yet observed (SMS,
  PayPal, Zilch) — they test the code paths, not the real world. A
  synthetic fixture passing does NOT mean the real format parses;
  see docs/payment-automation.md for what is still unverified.

Run:  python -m pytest tests/test_payment_sync.py -q
   or python tests/test_payment_sync.py  (stdlib unittest, no pytest needed)
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

from payment_parsers import (  # noqa: E402
    parse_gmail_message, parse_lloyds_notification, parse_notification,
    parse_sms_payment, same_payment, dedupe_key, normalise_merchant,
)
from gmail_payment_sync import decide_actions, resolve_account_id  # noqa: E402

# ---------------------------------------------------------------- fixtures
# REAL — Uber receipt body, Gmail id 1a22d347843d0dca, 30 Nov 2026
# (booking TJBR7L2C, 5 Dec 2026 travel). Abridged to the parsed lines.
UBER_BODY_REAL = (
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

# REAL — Revolut transfer email, Gmail id 1a22e230353b1f79, 30 Nov 2026.
REVOLUT_BODY_REAL = (
    "Your transfer was successful\n\nHi Wenura,\n\n"
    "You sent £1,995 to Wenura Nilanthige. "
    "You can find the details below:\n"
    "**To**\nWenura Nilanthige\n\n**Sent **\n£1,995\n\n"
    "**Reference**\nSalary\n\n**On **\nMonday, 30 November, 20:26\n"
)

# REAL — Lloyds push notification, notifications.get, 30 Nov 2026 21:18:38.
LLOYDS_NOTIF_REAL = (
    "You sent a payment of £2074.42 to WENURA NILANTHIGE "
    "from your account ending 1360."
)
LLOYDS_BALANCE_REAL = (
    "You've got £0.00 after pending transactions in your account "
    "ending 1360. Any payments taking you into an unarranged "
    "overdraft may be declined. Tap to manage."
)

# SYNTHETIC — no real bank SMS from Wenura has been seen.
SMS_SYNTHETIC = "Lloyds: £12.50 paid to TESCO on 30/11. Balance £100.00."
SMS_NO_AMOUNT_SYNTHETIC = "Your parcel is out for delivery today."


class TestUberReceiptReal(unittest.TestCase):
    def test_zero_total_promo_ticket(self):
        p = parse_gmail_message("noreply@uber.com", "Uber Receipts",
                                "Uber: Your receipt", UBER_BODY_REAL,
                                "2026-11-30", "1a22d347843d0dca")
        self.assertIsNotNone(p)
        self.assertEqual(p["merchant"], "Uber (Merseyrail)")
        self.assertEqual(p["amount"], 0.0)
        self.assertEqual(p["tx_date"], "2026-11-30")
        self.assertEqual(p["category"], "Transport")
        self.assertEqual(p["kind"], "transaction")
        self.assertIn("TJBR7L2C", p["note"])

    def test_zero_promo_gets_promo_discount_method(self):
        # Convention confirmed by Wenura 30 Nov 2026: £0.00 because of
        # a promo/discount -> payment_method "Promo / discount".
        p = parse_gmail_message("noreply@uber.com", "Uber Receipts",
                                "Uber: Your receipt", UBER_BODY_REAL,
                                "2026-11-30", "1a22d347843d0dca")
        self.assertEqual(p["payment_method"], "Promo / discount")
        self.assertIsNone(p["payment_path"])
        self.assertIsNone(p["reward_rate"])

    def test_paid_uber_receipt_has_no_card_guess(self):
        body = UBER_BODY_REAL.replace("£0.00", "£4.20").replace(
            "| Promotion | -£4.20 |", "")
        p = parse_gmail_message("noreply@uber.com", "Uber Receipts",
                                "Uber: Your receipt", body,
                                "2026-11-30", "x1")
        self.assertEqual(p["amount"], 4.20)
        # No promotion visible and no card named: do not invent one.
        self.assertIsNone(p["payment_method"])


class TestRevolutEmailReal(unittest.TestCase):
    def test_self_transfer_never_a_transaction(self):
        p = parse_gmail_message("no-reply@revolut.com", "Revolut",
                                "You sent £1,995 to Wenura Nilanthige 💸",
                                REVOLUT_BODY_REAL, "2026-11-30",
                                "1a22e230353b1f79")
        self.assertIsNotNone(p)
        self.assertEqual(p["kind"], "self_transfer")
        self.assertEqual(p["amount"], 1995.0)
        self.assertEqual(p["account"], "Revolut")
        self.assertIn("Salary", p["note"])

    def test_transfer_to_someone_else_is_a_transaction(self):
        body = REVOLUT_BODY_REAL.replace(
            "Wenura Nilanthige", "YPP Lettings").replace(
            "You sent £1,995 to YPP Lettings", "You sent £929 to YPP Lettings")
        p = parse_gmail_message("no-reply@revolut.com", "Revolut",
                                "You sent £929 to YPP Lettings",
                                body, "2026-12-01", "x2")
        self.assertEqual(p["kind"], "transaction")
        self.assertEqual(p["amount"], 929.0)
        self.assertEqual(p["merchant"], "YPP Lettings")


class TestLloydsNotificationReal(unittest.TestCase):
    def test_payment_to_self_is_self_transfer(self):
        p = parse_lloyds_notification(LLOYDS_NOTIF_REAL,
                                      "2026-11-30T21:18:38",
                                      "0|com.grppl.android.shell.CMBlloydsTSB73|28|null|10850")
        self.assertIsNotNone(p)
        self.assertEqual(p["kind"], "self_transfer")
        self.assertEqual(p["amount"], 2074.42)
        self.assertEqual(p["account"], "Lloyds Bank")
        self.assertEqual(p["tx_date"], "2026-11-30")

    def test_balance_notice_is_ignored(self):
        p = parse_lloyds_notification(LLOYDS_BALANCE_REAL,
                                      "2026-11-30T21:18:38", "k2")
        self.assertEqual(p["kind"], "ignore")

    def test_non_allowlisted_app_is_dropped(self):
        # LinkedIn / YouTube notifications were live on the phone too;
        # only pre-selected bank/payment apps may become transactions.
        p = parse_notification("com.linkedin.android",
                               "5 searches included you.",
                               "2026-11-30T22:00:56", "k3")
        self.assertIsNone(p)

    def test_lloyds_via_allowlist_dispatch(self):
        p = parse_notification(
            "com.grppl.android.shell.CMBlloydsTSB73", LLOYDS_NOTIF_REAL,
            "2026-11-30T21:18:38", "k4")
        self.assertIsNotNone(p)
        self.assertEqual(p["amount"], 2074.42)


class TestDedupe(unittest.TestCase):
    def test_same_payment_twice(self):
        a = {"merchant": "Uber (Merseyrail)", "amount": 0.0,
             "tx_date": "2026-11-30"}
        b = dict(a)
        self.assertTrue(same_payment(a, b))

    def test_same_payment_next_day_still_dup(self):
        # Bank + Google Pay notifications can land a day apart.
        a = {"merchant": "SpiceMarket", "amount": 5.0,
             "tx_date": "2026-11-30"}
        b = {"merchant": "spicemarket", "amount": 5.00,
             "tx_date": "2026-12-01"}
        self.assertTrue(same_payment(a, b))

    def test_different_amount_is_not_a_dup(self):
        a = {"merchant": "SpiceMarket", "amount": 5.0,
             "tx_date": "2026-11-30"}
        b = {"merchant": "SpiceMarket", "amount": 5.5,
             "tx_date": "2026-11-30"}
        self.assertFalse(same_payment(a, b))

    def test_different_merchant_is_not_a_dup(self):
        a = {"merchant": "Tesco", "amount": 5.0, "tx_date": "2026-11-30"}
        b = {"merchant": "Sainsbury's", "amount": 5.0,
             "tx_date": "2026-11-30"}
        self.assertFalse(same_payment(a, b))

    def test_same_merchant_two_days_apart_is_not_a_dup(self):
        # Two £5 shops two days apart are two shops, not one dup.
        a = {"merchant": "SpiceMarket", "amount": 5.0,
             "tx_date": "2026-11-30"}
        b = {"merchant": "SpiceMarket", "amount": 5.0,
             "tx_date": "2026-12-02"}
        self.assertFalse(same_payment(a, b))

    def test_dedupe_key_stable(self):
        self.assertEqual(
            dedupe_key("Uber (Merseyrail)", 0.0, "2026-11-30"),
            dedupe_key("uber merseyrail", 0, "2026-11-30"))
        self.assertEqual(normalise_merchant("  Uber (Merseyrail) "),
                         "uber merseyrail")


class TestDecideActions(unittest.TestCase):
    def _cand(self, merchant="Uber (Merseyrail)", amount=0.0,
              tx_date="2026-11-30", sid="1a22d347843d0dca",
              kind="transaction", confidence="high"):
        return {"merchant": merchant, "amount": amount,
                "tx_date": tx_date, "category": "Transport",
                "source": "gmail", "source_id": sid, "kind": kind,
                "confidence": confidence, "note": "n",
                "account": None, "payment_method": "Promo / discount",
                "payment_path": None, "reward_rate": None}

    def test_new_payment_posts(self):
        out = decide_actions([self._cand()], [], {"processed_ids": []})
        self.assertEqual(len(out["to_post"]), 1)
        self.assertEqual(out["to_post"][0]["payment_method"],
                         "Promo / discount")

    def test_rerun_is_idempotent_via_state(self):
        out = decide_actions([self._cand()], [],
                             {"processed_ids": ["1a22d347843d0dca"]})
        self.assertEqual(out["to_post"], [])
        self.assertEqual(len(out["skipped_state"]), 1)

    def test_rerun_is_idempotent_via_live_db(self):
        # State file lost, but the dashboard already has the ticket.
        existing = [{"merchant": "Uber (Merseyrail)", "amount": 0.0,
                     "tx_date": "2026-11-30"}]
        out = decide_actions([self._cand()], existing,
                             {"processed_ids": []})
        self.assertEqual(out["to_post"], [])
        self.assertEqual(len(out["skipped_seen"]), 1)

    def test_self_transfer_never_posts(self):
        out = decide_actions(
            [self._cand(merchant="Wenura Nilanthige", amount=1995.0,
                        tx_date="2026-11-30", sid="1a22e230353b1f79",
                        kind="self_transfer")],
            [], {"processed_ids": []})
        self.assertEqual(out["to_post"], [])
        self.assertEqual(len(out["self_transfers"]), 1)

    def test_low_confidence_never_posts(self):
        out = decide_actions(
            [self._cand(merchant="Some Shop", amount=9.99, sid="zz",
                        confidence="low")],
            [], {"processed_ids": []})
        self.assertEqual(out["to_post"], [])
        self.assertEqual(len(out["needs_review"]), 1)

    def test_resolve_account_id(self):
        accounts = [{"id": 8, "name": "Lloyds Bank"},
                    {"id": 4, "name": "Revolut Savings"},
                    {"id": 1, "name": "Revolut Main"},
                    {"id": 22, "name": "HSBC Advance"},
                    {"id": 23, "name": "Monzo"},
                    {"id": 10, "name": "PayPal"}]
        self.assertEqual(
            resolve_account_id({"account": "Lloyds Bank"}, accounts), 8)
        # aliases: the source names the app, the dashboard has the pot
        self.assertEqual(
            resolve_account_id({"account": "Revolut"}, accounts), 1)
        self.assertEqual(
            resolve_account_id({"account": "Revolut Metal"}, accounts),
            1)
        self.assertEqual(
            resolve_account_id({"account": "Zilch"}, accounts), 1)
        self.assertEqual(
            resolve_account_id({"account": "HSBC"}, accounts), 22)
        self.assertEqual(
            resolve_account_id({"account": "Monzo"}, accounts), 23)
        self.assertEqual(
            resolve_account_id({"account": "PayPal"}, accounts), 10)
        # ambiguous sources stay unresolved — never guessed
        self.assertIsNone(
            resolve_account_id({"account": "Uber Money"}, accounts))
        self.assertIsNone(
            resolve_account_id({"account": "Curve"}, accounts))
        self.assertIsNone(
            resolve_account_id({"account": "Aqua"}, accounts))
        self.assertIsNone(
            resolve_account_id({"account": "Mystery Bank"}, accounts))
        self.assertIsNone(resolve_account_id({"account": None}, accounts))

    def test_unresolvable_spending_held_for_review(self):
        from gmail_payment_sync import split_postable
        accounts = [{"id": 1, "name": "Revolut Main"},
                    {"id": 8, "name": "Lloyds Bank"}]
        postable, held = split_postable([
            {"merchant": "Revolut Shop", "amount": 10.0,
             "account": "Revolut"},
            {"merchant": "Mystery Shop", "amount": 10.0,
             "account": "Mystery Bank"},
            {"merchant": "Uber (Merseyrail)", "amount": 0.0,
             "account": None},
        ], accounts)
        self.assertEqual(len(postable), 2)  # Revolut + the £0 ticket
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["merchant"], "Mystery Shop")
        self.assertIn("[no account found]", held[0]["note"])

    def test_alias_map_is_the_shared_payment_parsers_map(self):
        # The sync must not carry its own copy: it imports the one
        # map from payment_parsers, so the sync and FRIDAY can never
        # drift apart.
        from payment_parsers import ACCOUNT_ALIASES
        import gmail_payment_sync
        self.assertIs(gmail_payment_sync.ACCOUNT_ALIASES, ACCOUNT_ALIASES)
        self.assertEqual(ACCOUNT_ALIASES["zilch"], "Revolut Main")
        self.assertEqual(ACCOUNT_ALIASES["hsbc"], "HSBC Advance")


class TestShopAndCategoryResolve(unittest.TestCase):
    """Shop + category resolution through the API (audit C2/B20).

    NOTE on scope: the hand-kept map in payment_parsers is
    ACCOUNT_ALIASES — account labels ("zilch") -> dashboard accounts
    ("Revolut Main"). It is NOT a merchant->shop map (no such map
    ever existed in code: shop matching was never code-side), and the
    shop_aliases table does not replace it — there is no API that
    resolves account labels. So ACCOUNT_ALIASES stays, and merchant
    matching resolves through GET /api/shops/resolve instead.
    """

    def test_resolve_category_id_exact_name(self):
        from gmail_payment_sync import resolve_category_id
        cats = [{"id": 4, "name": "Groceries", "kind": "transaction"},
                {"id": 1, "name": "Transport", "kind": "transaction"},
                {"id": 9, "name": "Groceries", "kind": "grocery"}]
        self.assertEqual(
            resolve_category_id({"category": "Transport"}, cats), 1)
        self.assertEqual(
            resolve_category_id({"category": "groceries"}, cats), 4)
        # the grocery-kind row with the same name is not a transaction
        # category — the transaction-kind row wins
        self.assertEqual(
            resolve_category_id({"category": "Groceries"}, cats), 4)

    def test_resolve_category_id_no_match_or_no_list(self):
        from gmail_payment_sync import resolve_category_id
        cats = [{"id": 4, "name": "Groceries", "kind": "transaction"}]
        self.assertIsNone(
            resolve_category_id({"category": "Mystery"}, cats))
        self.assertIsNone(resolve_category_id({"category": "Groceries"},
                                              None))
        self.assertIsNone(resolve_category_id({"category": "Groceries"},
                                              []))
        self.assertIsNone(resolve_category_id({"category": None}, cats))

    def test_resolve_shop_id_match(self):
        from gmail_payment_sync import resolve_shop_id

        class API:
            def resolve_shop(self, merchant):
                return {"shop_id": 1, "match": "alias_exact",
                        "suggestion": None}

        self.assertEqual(resolve_shop_id(API(), "TESCO STORES 1234"),
                         (1, False))

    def test_resolve_shop_id_no_match_is_not_a_failure(self):
        from gmail_payment_sync import resolve_shop_id

        class API:
            def resolve_shop(self, merchant):
                return {"shop_id": None, "match": None,
                        "suggestion": "Tesco"}

        # No match: shop stays NULL, and api_failed is False — the
        # sync posts without shop_id, it does not invent one.
        self.assertEqual(resolve_shop_id(API(), "New Shop"), (None, False))

    def test_resolve_shop_id_api_failure_is_flagged(self):
        from gmail_payment_sync import resolve_shop_id

        class API:
            def resolve_shop(self, merchant):
                return None  # API unreachable

        self.assertEqual(resolve_shop_id(API(), "Tesco"), (None, True))

        class RaisingAPI:
            def resolve_shop(self, merchant):
                raise RuntimeError("ssh to VPS failed")

        self.assertEqual(resolve_shop_id(RaisingAPI(), "Tesco"),
                         (None, True))

    def test_post_transaction_carries_shop_and_category_ids(self):
        import gmail_payment_sync as gsync

        class API(gsync.DashboardAPI):
            def __init__(self):
                self.calls = []

            def call(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                return {"id": 99}

        api = API()
        api.post_transaction(
            {"merchant": "Tesco", "amount": 2.10, "tx_date": "2026-12-01",
             "category": "Groceries", "account": None, "note": "n"},
            account_id=1, shop_id=1, category_id=4)
        method, path, payload = api.calls[0]
        self.assertEqual((method, path), ("POST", "/api/transactions"))
        self.assertEqual(payload["shop_id"], 1)
        self.assertEqual(payload["category_id"], 4)
        self.assertEqual(payload["account_id"], 1)

    def test_post_transaction_omits_unresolved_ids(self):
        import gmail_payment_sync as gsync

        class API(gsync.DashboardAPI):
            def __init__(self):
                self.calls = []

            def call(self, method, path, payload=None):
                self.calls.append((method, path, payload))
                return {"id": 99}

        api = API()
        api.post_transaction(
            {"merchant": "New Shop", "amount": 2.10,
             "tx_date": "2026-12-01", "category": "Groceries",
             "account": None, "note": "n"},
            account_id=1)
        payload = api.calls[0][2]
        self.assertNotIn("shop_id", payload)
        self.assertNotIn("category_id", payload)


class TestSmsSynthetic(unittest.TestCase):
    def test_synthetic_sms_parses_but_low_confidence(self):
        # SYNTHETIC: proves the code path only. No real bank SMS seen.
        p = parse_sms_payment(SMS_SYNTHETIC, "Lloyds", "2026-11-30",
                              "sms1")
        self.assertIsNotNone(p)
        self.assertEqual(p["confidence"], "low")
        self.assertEqual(p["amount"], 12.50)

    def test_sms_without_amount_is_none(self):
        self.assertIsNone(parse_sms_payment(SMS_NO_AMOUNT_SYNTHETIC,
                                            "Unknown", "2026-11-30",
                                            "sms2"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
