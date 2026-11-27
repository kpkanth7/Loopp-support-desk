"""Opt-in: a small paid smoke check using the application's meter and actual configured store."""

import asyncio
import json

from api.provider import Provider
from api.retrieval import index
from api.store import Store, session_id
from evals.run import turn


async def check():
    db = Store()
    provider = Provider(db)
    if not provider.key:
        raise SystemExit("Set the project key in .env before running the live check.")
    db.initialize()
    await index(db, provider, live=True)
    passed = True
    for tier, question, expected in (
        ("Pro", "Does my latest renewal qualify for a refund?", "confirmation"),
        ("Starter", "Can you refund the renewal?", "denied"),
        ("Pro", "Can you waive this international chargeback fee?", "escalated"),
    ):
        sid = session_id(db.create(tier))
        events = await turn(db, provider, sid, question)
        print(
            json.dumps(
                {
                    "tier": tier,
                    "expected": expected,
                    "observed": events[-1].get("outcome"),
                    "error": events[-1].get("message"),
                    "trace": db.history(sid, 1)[0]["id"],
                    "answers": [
                        e["text"] for e in events if e["type"] == "answer.delta"
                    ],
                    "usage_micro_usd": sum(e.get("micro_usd", 0) for e in events),
                }
            ),
            flush=True,
        )
        if events[-1].get("outcome") != expected:
            passed = False
        if events[-1]["type"] == "turn.failed":
            break
    return passed


if __name__ == "__main__":
    raise SystemExit(0 if asyncio.run(check()) else 1)
