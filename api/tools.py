"""Server-owned policy checks and transactional support tools."""

import json
import secrets
import time
from datetime import datetime, timezone

from .store import Conflict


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


def action(store, sid, turn, kind, rule=None, reason=None, summary=None):
    with store.transaction(True) as tx:
        acc = tx.lock("SELECT * FROM sessions WHERE id=?", (sid,))
        if acc["active"] != turn or acc["lease"] < time.time():
            raise Conflict("This request has expired.")
        invoice = acc["invoice"]
        key = "refund:" + invoice
        receipt = tx.one(
            "SELECT * FROM actions WHERE sid=? AND business_key=?", (sid, key)
        )
        if kind == "find_receipt":
            return (
                [
                    f"Your simulated refund receipt is {receipt['receipt']} for {money(acc['amount'])} on {invoice}."
                ]
                if receipt
                else [f"There is no completed refund for {invoice}."],
                "receipt",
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
                    json.dumps([invoice, acc["amount"], rule["id"]]),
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
                or json.loads(acc["pending"]) != [invoice, acc["amount"], rule["id"]]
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
            key = "case:" + turn
            ref = "CS-" + secrets.token_hex(4).upper()
            details = {
                "reason": reason,
                "invoice": invoice,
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
