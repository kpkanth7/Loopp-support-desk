"""Server-owned policy checks and transactional support tools."""

import json
import re
import secrets
import time
from datetime import datetime, timezone

from .store import Conflict


RECORD_REFERENCE = re.compile(r"\b(?:INV|RF|CS)-[A-Z0-9]+\b", re.I)
PRIVATE_RECORD = "Billing records are available only in their own workspace. I can explain general refund rules for any plan."
QUEUED_CASE = "queued_for_human_review"
CASE_STATUS_LABELS = {
    QUEUED_CASE: "queued for human review",
    "in_review": "in review",
    "resolved": "resolved",
    "closed": "closed",
}


def case_status(details):
    status = details.get("status", QUEUED_CASE)
    return status if status in CASE_STATUS_LABELS else "status_unavailable"


def record_refs(text, prefix=""):
    return {ref.upper() for ref in RECORD_REFERENCE.findall(text) if ref.upper().startswith(prefix)}


def utc_date(timestamp, *, with_time=False):
    day = datetime.fromtimestamp(timestamp, timezone.utc)
    date = f"{day:%B} {day.day}, {day.year}"
    return f"{date} at {day:%H:%M} UTC" if with_time else date


def age_days(account):
    today = datetime.now(timezone.utc).date()
    return (today - datetime.fromtimestamp(account["billed"], timezone.utc).date()).days


def eligible(account, rule):
    effective = (
        datetime.fromtimestamp(account["billed"], timezone.utc).date().isoformat()
    )
    return (
        rule.get("topic") == "renewal"
        and rule.get("tier") == account["tier"]
        and account["contract"] == rule.get("contract") == "active"
        and rule["start"] <= effective < rule["end"]
        and 0 <= age_days(account) <= rule["days"]
        and 0 < account["amount"] <= rule["cap"]
    )


def money(cents):
    return f"\u0024{cents / 100:.2f}"


def renewal_review(tx, sid, invoice, policy_id):
    reviews = tx.all(
        "SELECT business_key,receipt,details FROM actions WHERE sid=? AND kind='create_ticket' ORDER BY created DESC",
        (sid,),
    )
    for review in reviews:
        details = json.loads(review["details"])
        if review["business_key"] == "renewal-review:" + invoice or (
            details.get("invoice") == invoice and (
                details.get("policy") == policy_id
                or (not details.get("policy") and details.get("reason") == "Verified policy requires human review.")
            )
        ):
            return review
    return None


def action(store, sid, turn, kind, rule=None, reason=None, summary=None, *, offer_id=None):
    with store.transaction(True) as tx:
        acc = tx.lock("SELECT * FROM sessions WHERE id=?", (sid,))
        if acc["active"] != turn or acc["lease"] < time.time():
            raise Conflict("This request has expired.")
        invoice = acc["invoice"]
        key = "refund:" + invoice
        receipt = tx.one(
            "SELECT * FROM actions WHERE sid=? AND business_key=?", (sid, key)
        )
        if kind in {"find_receipt", "find_receipt_date"}:
            refs = record_refs(summary or "", "RF-")
            if refs and (not receipt or refs != {receipt["receipt"]}):
                return [PRIVATE_RECORD], "private_record"
            if receipt and kind == "find_receipt_date":
                issued = utc_date(receipt["created"], with_time=True)
                return [f"I issued your simulated refund receipt {receipt['receipt']} on {issued}."], "receipt_date"
            return (
                [
                    f"Your simulated refund receipt is {receipt['receipt']} for {money(acc['amount'])} on {invoice}."
                ]
                if receipt
                else [f"There is no completed refund for {invoice}."],
                "receipt_date" if kind == "find_receipt_date" else "receipt",
            )
        if kind == "check_eligibility":
            if receipt:
                return [
                    f"This renewal has already been refunded. Your receipt is {receipt['receipt']}."
                ], "receipt"
            if not eligible(acc, rule):
                return [
                    f"This {money(acc['amount'])} renewal falls outside your {acc['tier']} refund policy.",
                    f"The limit is {rule['days']} calendar days and {money(rule['cap'])}. Your invoice is {age_days(acc)} days old.",
                ], "denied"
            tx.run(
                "UPDATE sessions SET pending=?, expires=? WHERE id=?",
                (
                    json.dumps([invoice, acc["amount"], rule["id"], turn]),
                    time.time() + 600,
                    sid,
                ),
            )
            return [
                f"Yes, your {money(acc['amount'])} renewal qualifies for a simulated refund.",
                f"Would you like me to issue it for invoice {invoice}?",
            ], "confirmation"
        if kind == "issue_refund":
            if receipt:
                return [
                    f"Your simulated refund was already issued. Your receipt is {receipt['receipt']}."
                ], "receipt"
            if (
                not acc["pending"]
                or acc["expires"] < time.time()
                or not rule
                or not eligible(acc, rule)
                or json.loads(acc["pending"])[:3] != [invoice, acc["amount"], rule["id"]]
            ):
                return [
                    "Please check your renewal eligibility again so I can confirm the current invoice and amount."
                ], "clarify"
            ref = "RF-" + secrets.token_hex(4).upper()
            details = {
                "invoice": invoice,
                "minor_units": acc["amount"],
                "currency": "USD",
                "policy": rule["id"],
            }
            lines = [
                f"I issued a simulated refund of {money(acc['amount'])} for {invoice}.",
                f"Your receipt is {ref}.",
            ]
            outcome = "refunded"
        else:
            key = "case-offer:" + offer_id if offer_id else "case:" + turn
            if rule and rule["topic"] == "renewal" and rule["contract"] == acc["contract"] == "negotiated":
                existing = renewal_review(tx, sid, invoice, rule["id"])
                if existing:
                    status = case_status(json.loads(existing["details"]))
                    label = CASE_STATUS_LABELS.get(status)
                    line = (
                        f"Support case {existing['receipt']} is already {label}."
                        if label else f"I found the existing support case {existing['receipt']}."
                    )
                    return [line], "contract_details"
                key = "renewal-review:" + invoice
            existing = tx.one("SELECT receipt FROM actions WHERE sid=? AND business_key=?", (sid, key))
            if existing:
                return [f"I found the support case already recorded for this request. Your case is {existing['receipt']}."], "case_status"
            ref = "CS-" + secrets.token_hex(4).upper()
            details = {
                "reason": reason,
                "invoice": invoice,
                "contract_status": acc["contract"],
                "status": QUEUED_CASE,
                "policy": rule["id"] if rule else None,
                "trace": turn,
                "summary": (summary or "")[:240],
            }
            lines = [
                "This needs a human review.",
                f"I opened support case {ref} with the details of your request.",
            ]
            outcome = "escalated"
        tx.run(
            "INSERT INTO actions VALUES(?,?,?,?,?,?)",
            (sid, key, ref, kind, json.dumps(details), time.time()),
        )
        tx.run("UPDATE sessions SET pending=NULL,expires=0 WHERE id=?", (sid,))
        return lines, outcome
