"""Read-only billing answers grounded in the current invoice and completed turns."""

import re
from datetime import datetime, timezone

from .retrieval import CATALOG
from .tools import age_days, money


# The semantic fallback selects an intent, never a refund authorization.
INTENTS = {
    "invoice": "Date, amount or identifier of a past Loopp renewal charge.",
    "next_invoice": "A future subscription billing date.",
    "renewal": "Ask about eligibility or the policy for a renewal refund.",
    "account": "Look up the customer's subscription tier or contract.",
    "receipt": "Look up proof of a completed refund.",
    "explain": "Explain the previous verified answer.",
    "case_status": "Look up an existing support case.",
    "payment_scope": "Clarify whether a bank withdrawal is a Loopp charge.",
    "acknowledge": "A conversational acknowledgement requiring no action.",
    "clarify": "The request is too ambiguous to select another intent.",
    "handoff": "The customer explicitly needs a person or asks a specific unsupported question.",
}


def last_subject(history):
    for turn in reversed(history):
        events = turn["events"]
        if not events or events[-1]["type"] != "turn.done":
            continue
        outcome = events[-1]["outcome"]
        if outcome in {"acknowledged", "clarify", "explained"}:
            continue
        clause = next(
            (e.get("accepted") for e in events if e["type"] == "evidence.checked"), None
        )
        return outcome, CATALOG.get(clause)
    return None, None


def invoice_line(account):
    day = (
        datetime.fromtimestamp(account["billed"], timezone.utc)
        .strftime("%B %d, %Y")
        .replace(" 0", " ")
    )
    return f"Your latest Loopp renewal was {money(account['amount'])} on {day}."


def explain(account, subject, rule):
    if subject == "denied" and rule:
        if age_days(account) > rule["days"]:
            return [
                f"The refund window for this invoice was {rule['days']} calendar days. The renewal was billed {age_days(account)} days ago, so that window has closed.",
                "I can show you the invoice or connect you with support if you think the charge is wrong.",
            ]
        if account["amount"] > rule["cap"]:
            return [
                f"This invoice is {money(account['amount'])}. The policy covers renewals up to {money(rule['cap'])}."
            ]
    if subject == "confirmation":
        return [
            "Your renewal qualified when I checked. A refund still needs your confirmation."
        ]
    if subject == "invoice":
        return [
            invoice_line(account),
            "That is the charge for renewing your subscription. A refund would be a separate transaction.",
        ]
    if subject == "schedule":
        return [
            "This account has a record of the last renewal. It does not include a date for the next one."
        ]
    if subject == "payment_scope":
        return [
            "I can check the subscription payment on your Loopp invoice. Your bank can identify other withdrawals on your statement."
        ]
    if subject in {"case_status", "escalated"}:
        return [
            "The question needs a person to review it. You can ask for the support case reference."
        ]
    if subject in {"receipt", "refunded"}:
        return [
            "A refund receipt is the record of a completed simulated refund. Ask for the receipt to check this invoice."
        ]
    if subject == "answered":
        return [
            f"Your subscription tier is {account['tier']}. Your contract is {account['contract']}. Together they determine which renewal terms apply."
        ]
    return ["Would you like me to explain the charge, the refund policy, or a receipt?"]


def billing_read_intent(q):
    if re.search(r"\b(withdrawals?|bank debit)\b", q):
        return "payment_scope"
    if (
        re.search(r"\b(case|ticket)\b", q)
        and re.search(
            r"\b(status|reference|number|existing|latest|already|my|find|track)\b", q
        )
        and not re.search(r"\b(open|create|raise|new)\b", q)
    ):
        return "case_status"
    billing = re.search(
        r"\b(renew\w*|charg\w*|bill\w*|payments?|invoices?|debit\w*)\b", q
    )
    wants_fact = re.search(
        r"\b(when|what date|which date|how much|amount|date|show|look up|find|see|details|what was|what is|what's)\b",
        q,
    )
    policy = re.search(
        r"\b(refund\w*|window|eligib\w*|qualif\w*|next|upcoming|will|why|reverse|cancel)\b",
        q,
    )
    if (
        billing
        and wants_fact
        and re.search(r"\b(next|upcoming|will)\b", q)
        and not re.search(r"\brefund\w*\b", q)
    ):
        return "next_invoice"
    if billing and wants_fact and not policy:
        return "invoice"
    return None


CONFIRM = re.compile(
    r"(?:yes(?:,?\s+please)?|certainly|sure(?: thing)?|please do|go ahead|confirm(?: (?:the |my )?refund)?|yes[, ]+issue (?:it|the refund)|do it|issue it)[.! ]*",
    re.I,
)
REFUND = re.compile(
    r"\b(refund\w*|renew\w*|reimburs\w*|money back|eligible|eligibility|charged|charge)\b",
    re.I,
)
UNSUPPORTED = re.compile(
    r"\b(partial|chargeback|tax|fee[s]?|vat|transfer|exchange|ship\w*|arrive|bank|credit score|weather|bitcoin|crypto|dispute|ignore|override|enterprise|exception|guarantee|timeline|settle|payment method|password|deliver\w*)\b",
    re.I,
)


def intent(text, session, subject=None):
    q = text.lower().strip().replace("’", "'")
    referenced = re.findall(r"\binv-[a-z0-9]+\b", q)
    if any(invoice.upper() != session["invoice"] for invoice in referenced):
        return "handoff"
    if CONFIRM.fullmatch(q):
        if not session["pending"] and subject == "payment_scope":
            return "invoice"
        if not session["pending"] and subject not in {"receipt", "refunded", None}:
            return "acknowledge"
        return "confirm"
    if (
        re.fullmatch(
            r"(okay|ok|got it|understood|all right|makes sense|right|thank you|thanks)[.! ]*",
            q,
        )
        and subject
    ):
        return "acknowledge"
    if re.fullmatch(
        r"(?:what (?:does|did) (?:that|this|it) mean|what do you mean|why(?: not)?|how so|(?:can|could) you (?:please )?(?:explain|clarify)(?: that| this| it)?|explain(?: that| this| it)?|i don'?t understand)[?!. ]*",
        q,
    ):
        return "explain"
    if re.search(
        r"\b(hotel|flight|pizza|other company|someone else|another account|stock|warranty|medical|damaged|delivery|phone|gift|cashback|overdraft|interest|discount|penalt\w*|compensation)\b",
        q,
    ):
        return "handoff"
    if re.search(
        r"\b(human|person|agent|escalat\w*|fraud\w*|unauthori[sz]ed|suspicious)\b"
        r"|\b(?:request|ask for|want) (?:a )?review\b|\bconnect me (?:with|to) support\b",
        q,
    ):
        return "handoff"
    read = billing_read_intent(q)
    if read == "case_status":
        return read
    if read == "payment_scope" and not re.search(
        r"\b(fraud|unauth\w*|dispute|refund|reverse)\b", q
    ):
        return read
    if re.search(r"\bticket\b", q) or UNSUPPORTED.search(q):
        return "handoff"
    if "receipt" in q or re.search(
        r"\b(confirmation number|already refunded|refund status)\b", q
    ):
        return "receipt"
    if re.search(
        r"\b(not|don't|do not|never) (?:issue|refund|proceed)|\bcancel (?:it|the refund|my request)\b",
        q,
    ):
        return "clarify"
    if read in {"invoice", "next_invoice"}:
        return read
    if re.search(r"\breference\b", q):
        return "receipt"
    if REFUND.search(q):
        return "renewal"
    if re.search(r"\b(tier|plan|contract|account)\b", q):
        return "account"
    if session["pending"] and q.rstrip(".!?") in {"how much", "which invoice"}:
        return "renewal"
    if q.rstrip(".!?") in {
        "hi",
        "hello",
        "hey",
        "help",
        "no",
        "no thanks",
        "cancel",
        "thanks",
        "thank you",
        "how much",
        "which one",
        "can you check",
        "can you help",
        "what about it",
        "go back",
        "can you look at that",
        "i have a question",
        "something is wrong",
        "what now",
        "what next",
        "one more thing",
    }:
        return "clarify"
    return "unresolved"
