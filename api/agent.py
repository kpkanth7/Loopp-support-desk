import asyncio
import json
import logging
import re
import time

from .desk_agent import run_live
from .dialogue import (
    CONFIRM,
    REFUND,
    VOICE_CASE_REQUEST,
    VOICE_DECLINE,
    VOICE_REFUND_CONFIRM,
    explain,
    intent,
    invoice_line,
    last_subject,
    named_plans,
    voice_repeat_prompt,
)
from .provider import Unavailable
from .scenarios import SCENARIOS, scenario_for
from .retrieval import CATALOG, renewal_policy, search
from .tools import PRIVATE_RECORD, action, money, record_refs, renewal_review, utc_date
from .store import Conflict, Limit

LOG = logging.getLogger("uvicorn.error.loopp")
LABELS = {
    "verify_account": "Verifying account",
    "search_policy": "Searching renewal policies",
    "check_eligibility": "Checking refund eligibility",
    "issue_refund": "Issuing simulated refund",
    "find_receipt": "Looking up receipt",
    "find_receipt_date": "Reading the receipt issue date",
    "compare_plans": "Reading plan refund policies",
    "protect_record": "Checking record access",
    "describe_account": "Checking account details",
    "describe_contract_review": "Reading your contract refund review",
    "guide_password_recovery": "Checking account recovery options",
    "explain_scope": "Checking support scope",
    "create_ticket": "Opening a support case",
    "clarify": "Clarifying request",
    "read_invoice": "Reading your invoice",
    "clarify_payment": "Checking the billing record",
    "explain_previous": "Reviewing the last answer",
    "acknowledge": "Acknowledging your reply",
    "find_case": "Looking up your support case",
    "find_case_date": "Reading the case opening date",
    "check_schedule": "Checking available billing dates",
}
DIRECT_TOOLS = {
    "invoice": "read_invoice",
    "acknowledge": "acknowledge",
    "explain": "explain_previous",
    "payment_scope": "clarify_payment",
    "case_status": "find_case",
    "case_date": "find_case_date",
    "receipt_date": "find_receipt_date",
    "receipt_reference": "find_receipt",
    "plan_policy": "compare_plans",
    "private_record": "protect_record",
    "contract_details": "describe_contract_review",
    "password_help": "guide_password_recovery",
    "out_of_scope": "explain_scope",
    "next_invoice": "check_schedule",
}


async def run(store, provider, sid, turn, question, mode, fault=None, *, confirmation=None):
    engine = (
        run_live(store, provider, sid, turn, question, mode, fault, confirmation=confirmation)
        if provider.key else run_fixture(store, provider, sid, turn, question, mode, fault)
    )
    async for event in engine:
        yield event


async def run_fixture(store, provider, sid, turn, question, mode, fault=None):
    start = time.monotonic()

    async def emit(name, data, terminal=None):
        event = {"type": name, "ms": round((time.monotonic() - start) * 1000), **data}
        await asyncio.to_thread(store.event, sid, turn, event, terminal)
        if not name.startswith("answer."):
            LOG.info(
                json.dumps(
                    {
                        "trace": turn,
                        "event": name,
                        "tool": data.get("tool"),
                        "ms": event["ms"],
                    }
                )
            )
        return event

    acc = await asyncio.to_thread(store.session, sid)
    history = await asyncio.to_thread(store.history, sid)
    subject, previous_rule, prior = last_subject(history)
    category = intent(question, acc, subject, previous_rule)
    clarification = "I can help with your renewal, your plan or an existing refund. Which would you like to check?"
    clarify_outcome = "clarify"
    requested_case = False
    keep_pending = False
    declined_pending = False
    case_offer = None
    if mode == "voice":
        spoken = " ".join(question.lower().replace("’", "'").split())
        if subject == "case_offered" and prior["created"] + 600 > time.time():
            case_offer = prior
        refund_pending = acc["pending"] and acc["expires"] > time.time()
        offer = "case" if case_offer else "refund" if refund_pending else None
        requested_case = bool(VOICE_CASE_REQUEST.fullmatch(spoken))
        repeat_prompt = voice_repeat_prompt(spoken, category)
        if category == "private_record":
            keep_pending = True
        elif repeat_prompt:
            category = "clarify"
            keep_pending = True
            clarification = repeat_prompt
        elif requested_case:
            category = "handoff"
        elif VOICE_REFUND_CONFIRM.fullmatch(spoken):
            category = "confirm"
        elif offer and VOICE_DECLINE.search(spoken):
            declined_pending = True
            if category not in DIRECT_TOOLS:
                category = "clarify"
                clarify_outcome = "offer_declined"
                clarification = "Understood. You can ask again if you change your mind."
        elif (
            (category == "confirm" and acc["pending"])
            or (case_offer and CONFIRM.fullmatch(spoken))
        ):
            category = "clarify"
            keep_pending = True
            clarification = (
                "Please say if you want me to open a support case."
                if case_offer
                else "Please confirm explicitly that you want the refund issued."
            )
        elif category == "acknowledge":
            keep_pending = True
    done, hits, rule = [], [], None
    lines = []
    citations = []
    outcome = None
    active_tool = None
    current_reason = "The request is outside the available policies."
    try:
        yield await emit(
            "turn.started",
            {
                "mode": mode,
                "engine": "fixture",
                "prompt_version": "billing-fixture",
            },
        )
        if category == "unresolved":
            category = "clarify"
        contract_rule, prior_review = None, None
        follows_contract_review = (
            requested_case and previous_rule and previous_rule["contract"] == "negotiated"
            and subject in {"contract_details", "escalated", "case_status", "case_date"}
        )
        if acc["contract"] == "negotiated" and (
            category in {"contract_details", "renewal", "confirm"} or follows_contract_review
        ):
            contract_rule = renewal_policy(acc["tier"], acc["contract"], acc["billed"])
            if contract_rule:
                with store.transaction() as tx:
                    prior_review = renewal_review(tx, sid, acc["invoice"], contract_rule["id"])
                if prior_review:
                    category = "contract_details"
        if declined_pending or (category != "confirm" and category not in DIRECT_TOOLS and not keep_pending):
            with store.transaction(True) as tx:
                row = tx.lock("SELECT active FROM sessions WHERE id=?", (sid,))
                if row["active"] != turn:
                    raise Conflict("Turn interrupted.")
                tx.run("UPDATE sessions SET pending=NULL,expires=0 WHERE id=?", (sid,))
        async with asyncio.timeout(20):
            for _ in range(6):
                if not done:
                    options = ["verify_account"]
                elif done[-1] == "verify_account":
                    if category in DIRECT_TOOLS:
                        options = [DIRECT_TOOLS[category]]
                    elif requested_case and case_offer:
                        options = ["create_ticket"]
                    elif category == "confirm" and not acc["pending"]:
                        options = ["find_receipt"]
                    elif category == "clarify":
                        options = ["clarify"]
                    else:
                        options = ["search_policy"]
                elif (
                    rule is None
                    or category == "handoff"
                    or (
                        rule["contract"] == "negotiated"
                        and category in ("confirm", "renewal")
                    )
                ):
                    if mode == "voice" and not requested_case:
                        options = ["clarify"]
                        clarify_outcome = "case_offered"
                        clarification = "A support specialist can review this. Tell me explicitly if you want a support case."
                    else:
                        options = ["create_ticket"]
                else:
                    options = [
                        {
                            "confirm": "issue_refund",
                            "renewal": "check_eligibility",
                            "receipt": "find_receipt",
                            "account": "describe_account",
                        }[category]
                    ]
                name = options[0]
                active_tool = name
                yield await emit("tool.started", {"tool": name, "label": LABELS[name]})
                detail = {}
                if name == "verify_account":
                    detail = {
                        "identity": SCENARIOS[scenario_for(acc)].name,
                        "tier": acc["tier"],
                        "contract": acc["contract"],
                        "invoice": acc["invoice"],
                    }
                elif name == "search_policy":
                    if fault == "search_timeout":
                        raise Unavailable(
                            "Policy lookup timed out. Your account is safe. Please try again."
                        )
                    q = question
                    if category == "confirm" or (
                        category == "renewal" and not REFUND.search(q)
                    ):
                        q = "renewal refund eligibility"
                    hits, meter = await search(store, provider, acc, q, turn)
                    if meter:
                        yield await emit("model.usage", meter)
                    topic = {"confirm": "renewal", "handoff": None}.get(
                        category, category
                    )
                    cutoff = 0.14
                    rule = next(
                        (
                            h
                            for h in hits
                            if h["topic"] == topic and h["score"] >= cutoff
                        ),
                        None,
                    )
                    current_reason = (
                        "Verified policy requires human review."
                        if rule
                        else "Insufficient applicable evidence."
                    )
                    yield await emit(
                        "evidence.checked",
                        {
                            "threshold": cutoff,
                            "accepted": rule["id"] if rule else None,
                            "reason": current_reason
                            if not rule or rule["contract"] == "negotiated"
                            else "Applicable tier, date and subject matched.",
                            "candidates": [
                                {
                                    "id": h["id"],
                                    "title": h["title"],
                                    "score": h["score"],
                                }
                                for h in hits
                            ],
                        },
                    )
                elif name == "read_invoice":
                    lines, outcome = [invoice_line(acc)], "invoice"
                    if re.search(r"\b(invoice|number|reference)\b", question, re.I):
                        lines.append(f"Your invoice number is {acc['invoice']}.")
                    detail = {
                        "invoice": acc["invoice"],
                        "billed": acc["billed"],
                        "amount": acc["amount"],
                    }
                elif name == "check_schedule":
                    lines, outcome = (
                        [
                            "I don’t have a scheduled next billing date for this account.",
                            invoice_line(acc),
                        ],
                        "schedule",
                    )
                elif name == "clarify_payment":
                    lines, outcome = (
                        [
                            "Do you mean your Loopp subscription charge? I can look up that payment. I can’t see withdrawals from your bank account."
                        ],
                        "payment_scope",
                    )
                elif name == "acknowledge":
                    lines = (
                        [
                            "Okay. You can ask for the renewal date or request a review of this charge."
                        ]
                        if subject == "denied"
                        else [
                            "Understood. Let me know if you need anything else on this invoice."
                        ]
                    )
                    outcome = "acknowledged"
                elif name == "explain_previous":
                    rule = previous_rule
                    lines, outcome = explain(acc, subject, rule), "explained"
                elif name in {"find_case", "find_case_date"}:
                    refs = record_refs(question, "CS-")
                    query = "SELECT receipt,created,details FROM actions WHERE sid=? AND kind='create_ticket'"
                    params = (sid,)
                    if len(refs) == 1:
                        query += " AND receipt=?"
                        params += (next(iter(refs)),)
                    with store.transaction() as tx:
                        case = tx.one(query + " ORDER BY created DESC LIMIT 1", params)
                    if refs and (not case or refs != {case["receipt"]}):
                        lines, outcome = [PRIVATE_RECORD], "private_record"
                    elif not case:
                        lines, outcome = ["There is no support case recorded for this account."], "clarify"
                    elif re.search(r"\b(?:resolv\w*|closed|resolution)\b", question, re.I):
                        lines = [f"Support case {case['receipt']} is queued for human review. A resolution date is unavailable."]
                        outcome = "case_status"
                    elif name == "find_case_date":
                        opened = utc_date(case["created"], with_time=True)
                        lines = [f"Support case {case['receipt']} was opened on {opened}."]
                        outcome = "case_date"
                    else:
                        lines = [f"Support case {case['receipt']} is queued for human review."]
                        outcome = "case_status"
                    if case and outcome in {"case_status", "case_date"}:
                        rule = CATALOG.get(json.loads(case["details"]).get("policy"))
                elif name == "protect_record":
                    lines, outcome = [PRIVATE_RECORD], "private_record"
                elif name == "guide_password_recovery":
                    lines = ["Use the account recovery option where you sign in to reset your password. This desk helps with billing questions."]
                    outcome = "password_help"
                elif name == "explain_scope":
                    lines = ["This desk helps with Loopp billing, including renewal charges, refunds and support cases."]
                    outcome = "out_of_scope"
                elif name == "describe_contract_review":
                    if not contract_rule:
                        lines, outcome = ["I can look up the renewal policy for your current plan or help with an invoice."], "clarify"
                    else:
                        rule = contract_rule
                        if re.search(r"\bpartial\b", question, re.I):
                            lines = ["A specialist needs to assess whether a partial refund is available under your negotiated terms."]
                        else:
                            lines = [f"Your {money(acc['amount'])} renewal is on negotiated terms, so a specialist needs to review the refund. The desk has your invoice and contract status. The specific contract terms aren’t recorded here."]
                        if prior_review:
                            lines.append(f"Case {prior_review['receipt']} is already queued for human review.")
                        outcome = "contract_details"
                elif name == "compare_plans":
                    requested = named_plans(question) or set(SCENARIOS)
                    for plan in ("Starter", "Pro", "Contract"):
                        if plan not in requested:
                            continue
                        public_rule = renewal_policy(
                            "Pro" if plan == "Contract" else plan,
                            "negotiated" if plan == "Contract" else "active",
                        )
                        if not public_rule:
                            continue
                        if plan == "Contract":
                            lines.append("Negotiated contracts go to human review for renewal refunds.")
                        else:
                            lines.append(
                                f"{plan} allows a full refund within {public_rule['days']} calendar days on paid renewals up to {money(public_rule['cap'])}."
                            )
                        citations.append(public_rule)
                    if len(citations) > 1:
                        lines.append("All three workspaces offer chat and voice. Billing records stay in their own workspace.")
                        citations.append(None)
                    elif not lines:
                        lines = ["I don’t have current published refund terms for that plan."]
                    outcome = "plan_policy"
                elif name == "describe_account":
                    lines, outcome = (
                        [
                            f"Your subscription is on the {acc['tier']} plan. Your contract is {acc['contract']}."
                        ],
                        "answered",
                    )
                elif name == "clarify":
                    lines, outcome = [clarification], clarify_outcome
                else:
                    reason, summary = current_reason, question
                    if name == "create_ticket" and case_offer:
                        reason = case_offer["events"][-1]["offer_reason"]
                        summary = case_offer["question"]
                        if previous_rule and previous_rule["contract"] == "negotiated":
                            rule = previous_rule
                    lines, outcome = await asyncio.to_thread(
                        action, store, sid, turn, name, rule, reason, summary
                    )
                    if name in {"find_receipt", "find_receipt_date"} and not rule and outcome != "private_record":
                        rule = CATALOG["RC-1.1"]
                    if fault == "after_commit" and outcome == "refunded":
                        yield await emit(
                            "tool.failed",
                            {
                                "tool": name,
                                "label": "Response lost after commit",
                                "simulated": True,
                            },
                        )
                        yield await emit(
                            "tool.started",
                            {"tool": "find_receipt", "label": "Reconciling the refund"},
                        )
                        lines, outcome = await asyncio.to_thread(
                            action, store, sid, turn, "find_receipt"
                        )
                        name = "find_receipt"
                yield await emit(
                    "tool.completed",
                    {
                        "tool": name,
                        "label": LABELS[name],
                        "result": detail or {"outcome": outcome or "retrieved"},
                    },
                )
                active_tool = None
                done.append(name)
                if lines:
                    break
            if not lines:
                raise Unavailable(
                    "The support workflow could not finish. Please retry."
                )
            for i, line in enumerate(lines):
                source = citations[i] if citations else rule
                yield await emit(
                    "answer.delta",
                    {
                        "text": line,
                        "citation": (
                            {
                                "id": source["id"],
                                "title": source["title"],
                                "text": source["text"],
                            }
                            if source
                            else None
                        ),
                    },
                )
                await asyncio.sleep(0)
            result = {"outcome": outcome}
            if outcome == "case_offered":
                result["offer_reason"] = current_reason
            yield await emit("turn.done", result, "done")
    except (Unavailable, Limit, TimeoutError) as exc:
        if active_tool:
            yield await emit(
                "tool.failed", {"tool": active_tool, "label": LABELS[active_tool]}
            )
        yield await emit(
            "turn.failed",
            {
                "message": str(exc) or "The request timed out. Please retry.",
                "retryable": True,
            },
            "failed",
        )
    except Conflict:
        return
    finally:
        await asyncio.to_thread(store.cancel, sid, turn)
