"""Read-only billing answers grounded in the current invoice and completed turns."""

import re
import unicodedata
from datetime import datetime, timezone

from .retrieval import CATALOG
from .scenarios import SCENARIOS, scenario_for
from .tools import age_days, money, record_refs, utc_date


def last_subject(history):
    for turn in reversed(history):
        events = turn["events"]
        if not events or events[-1]["type"] != "turn.done":
            continue
        outcome = events[-1]["outcome"]
        if outcome in {"acknowledged", "clarify", "explained", "out_of_scope", "password_help", "private_record"}:
            continue
        clause = next(
            (e.get("accepted") for e in events if e["type"] == "evidence.checked"), None
        )
        if not clause and outcome in {"case_status", "case_date", "contract_details"}:
            clause = next((e["citation"]["id"] for e in events if e.get("citation")), None)
        return outcome, CATALOG.get(clause), turn
    return None, None, None


def history_terms(question):
    ignored = {"what", "when", "tell", "could", "about", "please", "that", "this", "said", "earlier", "before"}
    return [word for word in dict.fromkeys(re.findall(r"[a-z]{4,}", question.lower())) if word not in ignored]


def history_excerpt(turn):
    answers = [e for e in turn["events"] if e["type"] == "answer.delta"]
    heard = {item["seq"] for item in turn["observations"] if item["kind"] == "speech_finished"}
    item = {
        "question": turn["question"][:300],
        "answer_shown_in_chat": " ".join(e["text"] for e in answers)[:400],
        "outcome": turn["events"][-1]["outcome"],
    }
    if turn["mode"] == "voice":
        item["answer_played_in_full"] = bool(answers) and all(e["seq"] in heard for e in answers)
    return item


def relevant_history(history, question, anchor):
    completed = [turn for turn in history if turn["events"] and turn["events"][-1]["type"] == "turn.done"]
    keywords = set(history_terms(question))
    selected = {turn["id"]: turn for turn in completed[-2:]}
    if anchor:
        selected[anchor["id"]] = anchor
    matches = [
        (len(keywords.intersection(re.findall(r"[a-z]{4,}", turn["question"].lower()))), turn)
        for turn in reversed(completed)
    ]
    for score, turn in sorted(matches, key=lambda match: match[0], reverse=True):
        if len(selected) >= 5 or not score:
            break
        selected.setdefault(turn["id"], turn)
    return [history_excerpt(turn) for turn in sorted(selected.values(), key=lambda item: item["created"])]


def invoice_line(account):
    return f"Your latest Loopp renewal was {money(account['amount'])} on {utc_date(account['billed'])}."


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
    if subject in {"case_status", "case_date", "escalated"}:
        return [
            "The question needs a person to review it. You can ask for the support case reference."
        ]
    if subject in {"receipt", "receipt_date", "refunded"}:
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
VOICE_REFUND_CONFIRM = re.compile(
    r"(?:yes[, ]+)?(?:please +|i (?:want|would like) you to )?"
    r"(?:issue|confirm|process) (?:the|my|this) (?:simulated )?refund"
    r"(?:,? please)?[.! ]*",
    re.I,
)
VOICE_CASE_REQUEST = re.compile(
    r"(?:(?:can|could|would) you |i (?:want|would like) (?:you )?to |please )?"
    r"(?:"
    r"(?:open|create|file) (?:a |the )?(?:support )?(?:case|ticket)"
    r"|(?:connect|put) me (?:with|through to|to) (?:support|a (?:person|human|specialist|support agent))"
    r"|(?:(?:can|could|may) i |let me )?(?:speak|talk) (?:with|to) (?:support|a (?:person|human|specialist|support agent))"
    r"|(?:request|ask for) (?:a )?(?:human )?review"
    r"|i (?:want|would like) (?:a )?(?:support case|human review)"
    r")(?: (?:for|of) (?:me|this (?:charge|refund|invoice|issue)))?(?:,? please)?[.!? ]*",
    re.I,
)
VOICE_DECLINE = re.compile(
    r"^(?:no\b|not yet\b|hold off\b|cancel\b)"
    r"|\b(?:don't|do not|never) (?:proceed|go ahead|issue|refund|confirm|process|open|create|file)\b"
)
VOICE_FRAGMENT_END = re.compile(r"(?:\b(?:a|an|the|my|about|and|or|to|with|for|of|because)|'s)$")


def voice_repeat_prompt(text, category):
    letters = [letter for letter in text if letter.isalpha()]
    latin = sum(unicodedata.name(letter, "").startswith("LATIN ") for letter in letters)
    if letters and latin * 2 < len(letters):
        return "Could you say it again in English?"
    if category == "unresolved" and (
        len(text.split()) < 2 or VOICE_FRAGMENT_END.search(text.rstrip(".!?,…"))
    ):
        return "I only caught part of that. Could you say it again?"
    return None


REFUND = re.compile(
    r"\b(refund\w*|renew\w*|reimburs\w*|money back|eligible|eligibility|charged|charge)\b",
    re.I,
)
UNSUPPORTED = re.compile(
    r"\b(partial|chargeback|tax|fee[s]?|vat|transfer|exchange|ship\w*|arrive|bank|credit score|weather|bitcoin|crypto|dispute|ignore|override|enterprise|exception|guarantee|timeline|settle|payment method|password|deliver\w*)\b",
    re.I,
)
PLAN_NAMES = re.compile(r"\b(pro|starter|contract)s?\b", re.I)
DATE_QUESTION = re.compile(r"\b(?:when|date|which day|what day|how long ago|what time|timestamp)\b")
FUTURE_DATE = re.compile(r"\b(?:will|expected|scheduled|estimate|next)\b")
OTHER_ACCOUNT = re.compile(
    r"\b(?:someone else(?:'s)?|(?:another|other) (?:person|customer|account)|"
    r"their (?:invoice|receipt|renewal|refund|case|ticket))\b"
)


def named_plans(text):
    return {name.capitalize() for name in PLAN_NAMES.findall(text)}


def foreign_workspace(text, session):
    q = text.lower().strip().replace("’", "'")
    refs = record_refs(q)
    foreign_profiles = (
        profile for tier, profile in SCENARIOS.items() if tier != scenario_for(session)
    )
    return bool(
        any(ref.startswith("INV-") and ref != session["invoice"] for ref in refs)
        or OTHER_ACCOUNT.search(q)
        or any(
            re.search(r"\b" + re.escape(alias.lower()) + r"\b", q)
            for profile in foreign_profiles
            for alias in (profile.name.split()[0], profile.workspace.split(" · ")[0])
            if alias != "Individual subscriber"
        )
    )


def intent(text, session, subject=None, previous_rule=None):
    q = text.lower().strip().replace("’", "'")
    refs = record_refs(q)
    if foreign_workspace(q, session):
        return "private_record"
    if not refs and re.search(r"\b(?:password|forgot my login|account recovery)\b", q):
        return "password_help"
    if not refs and re.search(r"\b(?:weather|weather forecast)\b", q):
        return "out_of_scope"
    more_detail = re.search(r"\b(?:more|details?|explain|why|what .*(?:mean|say)|want to know|possible)\b", q)
    own_contract = re.search(r"\b(?:my (?:negotiated )?contract|contract (?:for|issued (?:to|for)) me|contract that is issued for me)\b", q)
    contract_followup = subject == "contract_details" or (
        previous_rule and previous_rule["contract"] == "negotiated"
        and subject in {"escalated", "case_offered", "case_status", "case_date"}
    )
    if session["contract"] == "negotiated" and not refs and (
        (own_contract and (more_detail or re.search(r"\b(?:terms|rules|policy|window)\b", q)))
        or (more_detail and re.search(r"\b(?:my refund request|refund contract)\b", q))
        or (contract_followup and more_detail and re.search(r"\b(?:it|that|refund|case|possible|tell me more)\b", q))
        or (re.search(r"\bpartial\b", q) and "refund" in q)
    ):
        return "contract_details"
    if not refs and (
        (named_plans(q) and re.search(r"\b(?:policy|policies|rules|window|limits?|caps?|terms|differences?|compare)\b", q))
        or re.search(r"\b(?:compare|differences? between)\b.*\b(?:plans?|tiers?|workspaces?)\b", q)
        or re.search(r"\b(?:what|which) (?:plans|tiers|workspaces)\b", q)
        or ("refund" in q and re.search(r"\b(?:can|does|do) (?:a |the )?(?:starter|pro|contract)\b", q))
        or re.search(r"\b(?:tell me about|describe|explain|what is|what's) (?:the )?(?:starter|pro|negotiated contracts?)\b", q)
    ):
        return "plan_policy"
    if CONFIRM.fullmatch(q):
        if not session["pending"] and subject == "payment_scope":
            return "invoice"
        if not session["pending"] and subject not in {"receipt", "receipt_date", "refunded", None}:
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
        r"\b(hotel|flight|pizza|other company|stock|warranty|medical|damaged|delivery|phone|gift|cashback|overdraft|interest|discount|penalt\w*|compensation)\b",
        q,
    ):
        return "handoff"
    if re.search(
        r"\b(human|person|agent|escalat\w*|fraud\w*|unauthori[sz]ed|suspicious)\b"
        r"|\b(?:request|ask for|want) (?:a )?review\b|\bconnect me (?:with|to) support\b",
        q,
    ):
        return "handoff"
    dates = DATE_QUESTION.search(q) and not FUTURE_DATE.search(q)
    if any(ref.startswith("CS-") for ref in refs) or (
        dates and re.search(r"\b(?:case|ticket)\b", q)
    ):
        return "case_date" if dates else "case_status"
    if any(ref.startswith("RF-") for ref in refs):
        return "receipt_date" if dates else "receipt_reference"
    read = billing_read_intent(q)
    if read == "case_status":
        return read
    if read == "payment_scope" and not re.search(
        r"\b(fraud|unauth\w*|dispute|refund|reverse)\b", q
    ):
        return read
    if re.search(r"\bticket\b", q) or UNSUPPORTED.search(q):
        return "handoff"
    if dates and re.search(r"\b(?:receipt|refund)\b", q) and not re.search(r"\b(?:window|qualify|eligibility|eligible|policy)\b", q):
        return "receipt_date"
    if dates and read not in {"invoice", "next_invoice"} and (
        re.search(r"\b(?:it|that|this)\b", q)
        or q.rstrip(".?!") in {"when", "and when", "what date", "which date", "what day"}
    ):
        if subject in {"receipt", "receipt_date", "refunded"}:
            return "receipt_date"
        if subject in {"case_status", "case_date", "escalated"}:
            return "case_date"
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
