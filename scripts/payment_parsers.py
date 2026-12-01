#!/usr/bin/env python3
"""Shared pure parsers for payment-tracking automation.

Everything in here is a pure function: text in, a payment dict (or None)
out. No network, no disk, no dashboard calls — so the whole module is
unit-testable with fixtures (see tests/test_payment_sync.py).

Grounding — what each parser is built from:
- Uber receipt + Revolut transfer email: real bodies read from
  wenuradsilva@gmail.com on 2026-11-30 (see docs/payment-automation.md).
- Lloyds push notification: real body returned by `notifications.get`
  on Wenura's S25 Ultra on 2026-11-30.
- PayPal / Zilch / Deliveroo email formats and ALL SMS formats:
  NOT observed. Those parsers are best-guess patterns, clearly marked
  UNVERIFIED below, and must not auto-post until one real example has
  been seen and the fixture updated.

A parsed payment is a dict:
    merchant, amount (float), tx_date ("YYYY-MM-DD"), category,
    account (text label, e.g. "Lloyds Bank" — the funding account the
    source actually names; None when the source does not say),
    payment_method / payment_path / reward_rate (None unless the source
    states them — never guessed; the Zilch 2% vs 0.5% rate is NOT in
    any email/notification, so it stays NULL for auto-logged rows),
    note (human-readable, incl. booking refs and the source id),
    source ("gmail" | "sms" | "notification"),
    source_id (Gmail message id / SMS thread+timestamp / notification key),
    kind ("transaction" | "self_transfer" | "ignore"),
    confidence ("high" | "low").

Conventions:
- £0.00 because of a promo/discount (not a card payment) gets
  payment_method "Promo / discount" — confirmed by Wenura 30 Nov 2026
  for the 10 free Uber train tickets (also Popeyes / Joe & The Juice
  £0.00 items). A £0.00 total with no promo/discount visible gets no
  payment_method rather than a guessed card.
- The Zilch cashback rate (2% vs 0.5%) is never in any email or
  notification, so reward_rate stays NULL on auto-logged rows.

kind == "self_transfer" means the money went to Wenura himself
(Revolut "You sent £X to Wenura Nilanthige", Lloyds "payment of £X
to WENURA NILANTHIGE"). Those must NEVER be posted as transactions —
that would wrongly deduct the amount from an account balance. They are
internal moves and belong on POST /api/transfers, recorded by hand
until the from/to accounts can be derived reliably.
kind == "ignore" means the message is not a payment at all (balance
notices, marketing) — drop it silently.
"""
import re
from datetime import datetime, timedelta

USER_FIRST_NAMES = ("wenura",)

# Dashboard categories (app.py TX_CATEGORIES).
TX_CATEGORIES = ["Transport", "Groceries", "Eating out", "Takeaway",
                 "Work food", "Bills", "Shopping", "Other"]

# Merchant -> category. Only entries grounded in Wenura's real spending.
CATEGORY_BY_MERCHANT = {
    "uber (merseyrail)": "Transport",
    "uber": "Transport",
    "spicemarket": "Groceries",
}

# Account labels a source can name -> the dashboard account the money
# actually leaves. THE shared home for this map: the Gmail sync and
# FRIDAY's client both import it from here, so a label resolves the
# same way everywhere and the two can never drift apart.
# ("Revolut" the app vs "Revolut Main" the pot), so resolve through
# aliases. Only unambiguous mappings live here: the money for a
# Revolut or Zilch payment ultimately leaves Revolut Main (Zilch
# charges PayPal+, which he tops up from Main), HSBC/Monzo/PayPal
# are his only accounts of that name. Anything ambiguous — Uber
# Money, Curve, Aqua — stays unresolved and is held for review
# rather than guessed.
ACCOUNT_ALIASES = {
    "revolut": "Revolut Main",
    "revolut metal": "Revolut Main",
    "zilch": "Revolut Main",
    "hsbc": "HSBC Advance",
    "monzo": "Monzo",
    "paypal": "PayPal",
}

AMOUNT_RE = re.compile(r"£\s?([\d,]+(?:\.\d{2})?)")


def parse_amount(text):
    """First £ amount in text, as a float, or None."""
    if not text:
        return None
    m = AMOUNT_RE.search(text)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def normalise_merchant(name):
    """Lower-cased, whitespace/punctuation-collapsed merchant name."""
    if not name:
        return ""
    name = re.sub(r"[^a-z0-9&+ ]", " ", name.lower())
    return re.sub(r"\s+", " ", name).strip()


def is_self(name):
    """True when a recipient name is Wenura himself."""
    if not name:
        return False
    first = normalise_merchant(name).split(" ")[0] if normalise_merchant(name) else ""
    return first in USER_FIRST_NAMES


def dedupe_key(merchant, amount, tx_date):
    """Stable key for one payment: normalised merchant + amount + date."""
    return (normalise_merchant(merchant), round(float(amount), 2), tx_date)


def same_payment(a, b, window_days=1):
    """Dedupe rule: same merchant (normalised), same amount to the penny,
    dates within `window_days` of each other. The same payment often
    arrives as 2-3 notifications (bank + Google Pay + a different card),
    possibly dated a day apart — those collapse to ONE transaction.
    A different amount, a different merchant, or a date outside the
    window is a different payment and must NOT be deduped away."""
    if normalise_merchant(a.get("merchant")) != normalise_merchant(b.get("merchant")):
        return False
    if round(float(a.get("amount")), 2) != round(float(b.get("amount")), 2):
        return False
    try:
        da = datetime.strptime(a.get("tx_date"), "%Y-%m-%d").date()
        db = datetime.strptime(b.get("tx_date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return False
    return abs((da - db).days) <= window_days


def category_for(merchant):
    return CATEGORY_BY_MERCHANT.get(normalise_merchant(merchant), "Other")


def _base(merchant, amount, tx_date, category, source, source_id, note,
          account=None, kind="transaction", confidence="high",
          payment_method=None, payment_path=None, reward_rate=None):
    return {
        "merchant": merchant, "amount": amount, "tx_date": tx_date,
        "category": category, "account": account,
        "payment_method": payment_method, "payment_path": payment_path,
        "reward_rate": reward_rate, "note": note, "source": source,
        "source_id": source_id, "kind": kind, "confidence": confidence,
    }


# ---------------------------------------------------------------- Gmail

def parse_uber_receipt(body, email_date, gmail_id):
    """Uber (Merseyrail) train-ticket receipt. Grounded in the real
    30 Nov 2026 receipt for booking TJBR7L2C (Total £0.00, Fare £4.20,
    Promotion -£4.20). The receipt total is what was actually paid —
    £0.00 tickets are real transactions and are logged as £0.00, the
    same as the ones already in the dashboard."""
    if not body or "Thanks for your ticket purchase" not in body:
        return None
    total = None
    m = re.search(r"\|\s*Total\s*\|\s*£\s?([\d,]+(?:\.\d{2})?)", body)
    if m:
        total = float(m.group(1).replace(",", ""))
    if total is None:
        total = parse_amount(body)
    if total is None:
        return None
    ref = None
    m = re.search(r"Booking number\s*\|\s*([A-Z0-9]+)", body)
    if m:
        ref = m.group(1)
    travel = None
    m = re.search(r"(Outbound,\s*\d{1,2}\s+\w+\s+\d{4})", body)
    if m:
        travel = m.group(1)
    note = "Uber train ticket receipt (Gmail %s)." % gmail_id
    if ref:
        note += " Booking %s." % ref
    if travel:
        note += " Travel: %s." % travel
    # Convention (confirmed by Wenura 30 Nov 2026): a £0.00 receipt
    # caused by a promo/discount gets payment_method "Promo / discount",
    # not a card name — nothing was charged to any card. The Uber
    # receipts show Fare £4.20 / Promotion -£4.20, i.e. fully discounted.
    method = None
    if total == 0.0 and re.search(r"promotion|discount", body,
                                  re.IGNORECASE):
        method = "Promo / discount"
        note += " Fully covered by promotion/discount."
    return _base("Uber (Merseyrail)", total, email_date, "Transport",
                 "gmail", gmail_id, note, payment_method=method)


def parse_revolut_email(body, subject, email_date, gmail_id):
    """Revolut transfer email. Grounded in the real 30 Nov 2026 mail
    'You sent £1,995 to Wenura Nilanthige' (Reference: Salary).
    A transfer to Wenura himself is a self-transfer, never a
    transaction. A transfer to anyone else is a transaction (money
    out) with merchant = the recipient."""
    if not body:
        return None
    m = re.search(r"You sent £\s?([\d,]+(?:\.\d{2})?) to ([^\.\n]+)",
                  body)
    if not m:
        # Inbound: "You received £X from NAME" — money IN, not a
        # transaction (the dashboard only tracks money out).
        if re.search(r"You received £", body):
            return _base("Revolut", 0.0, email_date, "Other", "gmail",
                         gmail_id, "Inbound Revolut receipt — not a "
                         "spend, ignored.", kind="ignore",
                         confidence="high")
        return None
    amount = float(m.group(1).replace(",", ""))
    recipient = m.group(2).strip()
    ref = None
    m2 = re.search(r"Reference\*+\s*\n\s*([^\n]+)", body)
    if m2:
        ref = m2.group(1).strip()
    note = "Revolut transfer (Gmail %s)." % gmail_id
    if ref:
        note += " Reference: %s." % ref
    if is_self(recipient):
        return _base(recipient, amount, email_date, "Other", "gmail",
                     gmail_id, note + " Self-transfer — log via "
                     "POST /api/transfers, not as a transaction.",
                     account="Revolut", kind="self_transfer")
    return _base(recipient, amount, email_date, "Other", "gmail",
                 gmail_id, note, account="Revolut")


def parse_generic_receipt(body, sender_name, subject, email_date, gmail_id):
    """Fallback for any other receipt email: takes the 'Total £X' line
    when one exists, merchant = the sender. Low confidence — the sync
    script reports these for review and only auto-posts them when the
    sender is on the verified-sender list (see gmail_payment_sync.py).
    UNVERIFIED as a general pattern: only the Uber + Revolut shapes
    above have been seen in real mail."""
    if not body:
        return None
    m = re.search(r"Total\s*[:|]?\s*£\s?([\d,]+(?:\.\d{2})?)", body,
                  re.IGNORECASE)
    if not m:
        return None
    amount = float(m.group(1).replace(",", ""))
    merchant = (sender_name or "").strip() or "Unknown"
    method = None
    if amount == 0.0 and re.search(r"promotion|discount|free",
                                   body, re.IGNORECASE):
        # Same convention as Uber: £0.00 because of a promo/discount.
        method = "Promo / discount"
    return _base(merchant, amount, email_date, category_for(merchant),
                 "gmail", gmail_id,
                 "Receipt email from %s (Gmail %s); subject: %s."
                 % (sender_name, gmail_id, subject),
                 payment_method=method, confidence="low")


def parse_gmail_message(sender_email, sender_name, subject, body,
                        email_date, gmail_id):
    """Dispatch one Gmail message to the right parser. Returns a payment
    dict, or None when the mail is not a payment receipt/transfer."""
    sender_email = (sender_email or "").lower()
    subject = subject or ""
    if "uber.com" in sender_email and "receipt" in subject.lower():
        return parse_uber_receipt(body, email_date, gmail_id)
    if "revolut.com" in sender_email:
        parsed = parse_revolut_email(body, subject, email_date, gmail_id)
        if parsed is not None:
            return parsed
    if "receipt" in subject.lower() or "payment confirmation" in subject.lower():
        return parse_generic_receipt(body, sender_name, subject,
                                     email_date, gmail_id)
    return None


# ---------------------------------------------------------------- SMS (UNVERIFIED — see module docstring)

def parse_sms_payment(body, sender, sms_date, sms_id):
    """Best-guess parser for a UK bank SMS. NO real bank SMS from
    Wenura has been seen: message.search for 'Revolut' (29–30 Nov) and
    'Lloyds' (1–30 Nov) both returned zero messages — his banks alert
    him by push notification, not SMS. So every pattern here is
    UNVERIFIED and returns confidence 'low'. The SMS flow must treat
    these as review-only until one real text per sender has been
    captured and added as a fixture in tests/test_payment_sync.py.
    Only the strict shape below is parsed: '£AMOUNT ... paid/sent to
    MERCHANT' with a recognisable sender. Anything else -> None."""
    if not body or not sender:
        return None
    amount = parse_amount(body)
    if amount is None:
        return None
    m = re.search(r"(?:paid|sent)\s+(?:£[\d,\.]+)?\s*(?:to|at)\s+([A-Za-z0-9 '&\.\-]{2,40})",
                  body, re.IGNORECASE)
    if not m:
        return None
    merchant = m.group(1).strip().rstrip(".")
    return _base(merchant, amount, sms_date, category_for(merchant),
                 "sms", sms_id,
                 "SMS from %s (id %s). UNVERIFIED format — review before "
                 "posting." % (sender, sms_id),
                 confidence="low")


# ---------------------------------------------------------------- Push notifications

# Android package names for the bank/payment apps, and whether the
# package has actually been SEEN on Wenura's phone (notifications.get,
# 30 Nov 2026). Only Lloyds is verified; the rest are the usual
# Play Store packages and must be confirmed from a real notification
# before they are trusted in the allowlist.
NOTIFICATION_ALLOWLIST = {
    # package: (display name, verified?)
    "com.grppl.android.shell.CMBlloydsTSB73": ("Lloyds", True),
    "com.revolut.revolut": ("Revolut", False),
    "com.zilch": ("Zilch", False),
    "com.paypal.android.p2pmobile": ("PayPal", False),
    "co.uk.getmondo": ("Monzo", False),  # real package confirmed live 1 Dec 2026 (was com.monzo, wrong)
    "com.hsbc.hsbcuk": ("HSBC UK", False),
    "com.aqua": ("Aqua", False),
    "com.curve": ("Curve", False),
    "com.google.android.apps.walletnfcrel": ("Google Pay", False),
}


def parse_lloyds_notification(body, timestamp_local, notif_key):
    """Lloyds push notification. Grounded in the real 30 Nov 2026
    notification: 'You sent a payment of £2074.42 to WENURA NILANTHIGE
    from your account ending 1360.' (21:18:38). The matching balance
    notice ('You've got £0.00 after pending transactions...') is NOT a
    payment and returns kind 'ignore'."""
    if not body:
        return None
    tx_date = (timestamp_local or "")[:10] or None
    if "after pending transactions" in body:
        return _base("Lloyds", 0.0, tx_date, "Other", "notification",
                     notif_key, "Lloyds balance notice — not a payment.",
                     account="Lloyds Bank", kind="ignore")
    m = re.search(
        r"You sent a payment of £\s?([\d,]+(?:\.\d{2})?) to "
        r"([A-Z0-9 '\-]+?) from your account ending (\d{4})",
        body)
    if not m:
        return None
    amount = float(m.group(1).replace(",", ""))
    recipient = m.group(2).strip().title()
    last4 = m.group(3)
    note = ("Lloyds notification %s; account ending %s."
            % (notif_key, last4))
    if is_self(recipient):
        return _base(recipient, amount, tx_date, "Other", "notification",
                     notif_key, note + " Self-transfer — log via "
                     "POST /api/transfers, not as a transaction.",
                     account="Lloyds Bank", kind="self_transfer")
    return _base(recipient, amount, tx_date, "Other", "notification",
                 notif_key, note, account="Lloyds Bank")


def parse_notification(app_package, body, timestamp_local, notif_key):
    """Dispatch one push notification by its app package. Only Lloyds
    has a verified parser; any other allowlisted app returns a generic
    low-confidence candidate (amount + body) for review, and any app
    NOT on the allowlist returns None — the allowlist is the whole
    point: only pre-selected bank/payment apps may become transactions."""
    if app_package not in NOTIFICATION_ALLOWLIST:
        return None
    name, verified = NOTIFICATION_ALLOWLIST[app_package]
    if app_package == "com.grppl.android.shell.CMBlloydsTSB73":
        return parse_lloyds_notification(body, timestamp_local, notif_key)
    amount = parse_amount(body)
    if amount is None:
        return None
    tx_date = (timestamp_local or "")[:10] or None
    return _base(name, amount, tx_date, "Other", "notification",
                 notif_key,
                 "%s notification (unverified parser): %s"
                 % (name, (body or "")[:160]),
                 confidence="low")
