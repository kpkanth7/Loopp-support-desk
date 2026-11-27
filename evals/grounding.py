"""Check externally observable billing facts against fixture labels and committed records."""

import re
from datetime import datetime, timezone
from decimal import Decimal

from api.retrieval import CATALOG


def audit(events, account, writes, expected_outcome, expected_source):
    source = CATALOG.get(expected_source, {})
    seen = []
    valid_ids = {account["invoice"], *(row["receipt"] for row in writes)}
    allowed_amounts = {account["amount"]}
    if "cap" in source:
        allowed_amounts.add(source["cap"])
    age = (
        datetime.now(timezone.utc).date()
        - datetime.fromtimestamp(account["billed"], timezone.utc).date()
    ).days
    for event in events:
        if event["type"] != "answer.delta":
            continue
        line = event["text"]
        for amount in re.findall(r"\$([\d,]+(?:\.\d+)?)", line):
            seen.append(
                (
                    "amount",
                    int(Decimal(amount.replace(",", "")) * 100) in allowed_amounts,
                )
            )
        for ref in re.findall(r"\b(?:INV|RF|CS)-[A-Z0-9]+\b", line):
            seen.append(("identifier", ref in valid_ids))
        for days in re.findall(r"(\d+) calendar days", line):
            seen.append(("policy window", int(days) == source.get("days")))
        for days in re.findall(r"(\d+) days (?:old|ago)", line):
            seen.append(("invoice age", int(days) == age))
        if "Your latest Loopp renewal was" in line:
            billed = datetime.fromtimestamp(account["billed"], timezone.utc)
            date = f"{billed:%B} {billed.day}, {billed.year}"
            seen.append(("invoice date", f" on {date}." in line))
        if "qualifies for" in line:
            seen.append(("eligibility", expected_outcome == "confirmation"))
        if "falls outside" in line:
            seen.append(("exclusion", expected_outcome == "denied"))
        if "issued a simulated refund" in line:
            seen.append(
                ("refund completed", any(r["kind"] == "issue_refund" for r in writes))
            )
        if "opened support case" in line:
            seen.append(
                ("case opened", any(r["kind"] == "create_ticket" for r in writes))
            )
        if "no completed refund" in line:
            seen.append(
                ("empty ledger", not any(r["kind"] == "issue_refund" for r in writes))
            )
        if "verified workspace has" in line or "Your subscription is on the" in line:
            seen.append(
                ("account", account["tier"] in line and account["contract"] in line)
            )
        citation = event.get("citation")
        if citation:
            seen.append(
                (
                    "citation",
                    citation["id"] == expected_source
                    and citation["text"] == source.get("text"),
                )
            )
    return seen
