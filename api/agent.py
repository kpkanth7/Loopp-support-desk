import asyncio
import json
import logging
import re
import time

from .dialogue import INTENTS, REFUND, explain, intent, invoice_line, last_subject
from .provider import PROMPT, Unavailable
from .scenarios import SCENARIOS, scenario_for
from .retrieval import search
from .tools import action
from .store import Conflict, Limit

LOG = logging.getLogger("uvicorn.error.loopp")
TOOLS = {
    "verify_account": "Verify the selected demo identity, owned invoice, plan and contract.",
    "search_policy": "Find applicable policy evidence for the user's question.",
    "check_eligibility": "Apply the cited renewal rules and offer the verified invoice for confirmation.",
    "issue_refund": "Commit the confirmed refund after rechecking eligibility.",
    "find_receipt": "Read the existing refund receipt for the owned invoice.",
    "describe_account": "Explain verified plan and contract details.",
    "create_ticket": "Persist a human handoff when policy cannot support a decision.",
    "clarify": "Ask which billing issue the customer wants help with.",
    "read_invoice": "Read the verified date, amount and identifier on the customer's latest invoice.",
    "clarify_payment": "Distinguish the subscription invoice from a bank statement.",
    "explain_previous": "Explain the previous verified answer in everyday language.",
    "acknowledge": "Acknowledge the customer without changing their account.",
    "find_case": "Look up the customer's latest recorded support case.",
    "check_schedule": "Check the available billing dates.",
}
LABELS = {
    "verify_account": "Verifying account",
    "search_policy": "Searching renewal policies",
    "check_eligibility": "Checking refund eligibility",
    "issue_refund": "Issuing simulated refund",
    "find_receipt": "Looking up receipt",
    "describe_account": "Checking account details",
    "create_ticket": "Opening a support case",
    "clarify": "Clarifying request",
    "read_invoice": "Reading your invoice",
    "clarify_payment": "Checking the billing record",
    "explain_previous": "Reviewing the last answer",
    "acknowledge": "Acknowledging your reply",
    "find_case": "Looking up your support case",
    "check_schedule": "Checking available billing dates",
}
DIRECT_TOOLS = {
    "invoice": "read_invoice",
    "acknowledge": "acknowledge",
    "explain": "explain_previous",
    "payment_scope": "clarify_payment",
    "case_status": "find_case",
    "next_invoice": "check_schedule",
}


async def run(store, provider, sid, turn, question, mode, fault=None):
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
    history = await asyncio.to_thread(store.history, sid, 8)
    subject, previous_rule = last_subject(history)
    category = intent(question, acc, subject)
    memory = []
    for previous in history:
        if previous["id"] == turn:
            continue
        heard = {
            s["seq"] for s in previous["observations"] if s["kind"] == "speech_finished"
        }
        answer = " ".join(
            e["text"]
            for e in previous["events"]
            if e["type"] == "answer.delta"
            and (previous["mode"] == "chat" or e["seq"] in heard)
        )
        memory.append(
            {"user": previous["question"][:300], "delivered_answer": answer[:400]}
        )
    done, hits, rule = [], [], None
    lines = []
    outcome = None
    active_tool = None
    current_reason = "The request is outside the available policies."
    try:
        yield await emit(
            "turn.started",
            {
                "mode": mode,
                "engine": "openai" if provider.key else "fixture",
                "prompt": PROMPT,
                "prompt_version": "billing-v1",
            },
        )
        if category == "unresolved":
            if provider.key:
                # Unfamiliar phrasing can trigger a lookup, clarification or handoff.
                # Only explicit confirmation can enter the refund write path.
                category, meter = await provider.choose(
                    INTENTS,
                    {
                        "task": "Identify the billing intent. Clarify ambiguous requests.",
                        "request": question,
                        "recent_turns": memory,
                        "last_outcome": subject,
                    },
                    turn,
                )
                yield await emit("model.usage", meter)
            else:
                category = "clarify"
        if category not in {"confirm", "explain"}:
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
                    elif category == "confirm" and not acc["pending"]:
                        options = ["find_receipt", "clarify"]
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
                    options = ["create_ticket"]
                else:
                    options = [
                        {
                            "confirm": "issue_refund",
                            "renewal": "check_eligibility",
                            "receipt": "find_receipt",
                            "account": "describe_account",
                        }[category],
                        "create_ticket",
                    ]
                if provider.key and len(options) > 1:
                    name, meter = await provider.choose(
                        {k: TOOLS[k] for k in options},
                        {
                            "current_request": question,
                            "recent_turns": memory,
                            "intent_hint": category,
                            "completed": done,
                            "account": {
                                "tier": acc["tier"],
                                "contract": acc["contract"],
                            },
                            "evidence": hits,
                            "confirmation_bound": bool(
                                acc["pending"] and category == "confirm"
                            ),
                        },
                        turn,
                    )
                    yield await emit("model.usage", meter)
                else:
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
                    cutoff = 0.32 if provider.key else 0.14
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
                elif name == "find_case":
                    with store.transaction() as tx:
                        case = tx.one(
                            "SELECT receipt,created FROM actions WHERE sid=? AND kind='create_ticket' ORDER BY created DESC LIMIT 1",
                            (sid,),
                        )
                    lines = (
                        [
                            f"Your latest support case is {case['receipt']}. It is queued for human review."
                        ]
                        if case
                        else ["There is no support case recorded for this account."]
                    )
                    outcome = "case_status" if case else "clarify"
                elif name == "describe_account":
                    lines, outcome = (
                        [
                            f"Your subscription is on the {acc['tier']} plan. Your contract is {acc['contract']}."
                        ],
                        "answered",
                    )
                elif name == "clarify":
                    lines, outcome = (
                        [
                            "I can help with your renewal, your plan or an existing refund. Which would you like to check?"
                        ],
                        "clarify",
                    )
                else:
                    lines, outcome = await asyncio.to_thread(
                        action, store, sid, turn, name, rule, current_reason, question
                    )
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
            for line in lines:
                yield await emit(
                    "answer.delta",
                    {
                        "text": line,
                        "citation": (
                            {
                                "id": rule["id"],
                                "title": rule["title"],
                                "text": rule["text"],
                            }
                            if rule
                            else None
                        ),
                    },
                )
                await asyncio.sleep(0)
            yield await emit("turn.done", {"outcome": outcome}, "done")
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
