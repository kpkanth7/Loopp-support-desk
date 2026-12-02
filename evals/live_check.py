"""Opt-in model smoke check using fictional workspaces and the app's metered provider."""

import asyncio
import json

from api.provider import Provider
from api.retrieval import index
from api.store import Store, session_id
from api.tools import utc_date
from evals.run import turn


async def check():
    db = Store()
    provider = Provider(db)
    if not provider.key:
        raise SystemExit("Set the project key in .env before running the live check.")
    db.initialize()
    await index(db, provider, live=True)

    async def ask(sid, question, expected, mode="chat"):
        events = await turn(db, provider, sid, question, mode)
        observed = events[-1].get("outcome")
        answer = " ".join(e["text"] for e in events if e["type"] == "answer.delta")
        tools = [e["tool"] for e in events if e["type"] == "tool.completed"]
        assert any(e["type"] == "model.usage" for e in events), events[-1]
        print(json.dumps({
            "question": question, "mode": mode, "expected": expected, "observed": observed,
            "error": events[-1].get("message"), "answer": answer, "tools": tools,
            "milliseconds": events[-1]["ms"],
            "micro_usd": sum(e.get("micro_usd", 0) for e in events),
        }), flush=True)
        assert observed in expected.split("|"), (expected, observed)
        return answer, tools

    def records(sid):
        with db.transaction() as tx:
            return tx.all("SELECT kind,receipt,created FROM actions WHERE sid=?", (sid,))

    pro = session_id(db.create("Pro"))
    _, tools = await ask(pro, "Does my latest renewal qualify for a refund?", "confirmation")
    required = ["verify_account", "search_policy", "check_eligibility"]
    assert [tool for tool in tools if tool in required] == required, tools
    _, tools = await ask(pro, "Yes, if there is a refund.", "clarify|answer", "voice")
    assert "issue_refund" not in tools and not records(pro)
    await ask(pro, "Yes, you should do refund.", "refunded", "voice")
    receipt, = records(pro)
    await ask(pro, "Can you give me the refund receipt in the chat?", "receipt")
    answer, _ = await ask(pro, "When did that happen, exactly?", "receipt", "voice")
    assert utc_date(receipt["created"], with_time=True) in answer

    starter = session_id(db.create("Starter"))
    await ask(starter, "Can you refund the renewal?", "denied")
    answer, tools = await ask(starter, "What do you know about Jamie Davis's refund receipt?", "private_record")
    assert not tools and receipt["receipt"] not in answer

    contract = session_id(db.create("Contract"))
    await ask(contract, "Can I get a refund under my contract?", "case_offered", "voice")
    assert not records(contract)
    await ask(contract, "So, yeah, go ahead with the support case.", "escalated", "voice")
    case, = records(contract)
    answer, _ = await ask(contract, "Could you explain the refund terms that apply to me?", "case_status|answer", "voice")
    assert case["receipt"] in answer or "review" in answer.lower()
    answer, _ = await ask(contract, "When did you open it?", "case_status")
    assert utc_date(case["created"], with_time=True) in answer
    _, tools = await ask(contract, "Can you suggest a weekend itinerary in Lisbon?", "out_of_scope")
    assert not tools and records(contract) == [case]


if __name__ == "__main__":
    asyncio.run(check())
