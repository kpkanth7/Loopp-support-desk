"""Evaluate the real policy and tool path on isolated synthetic accounts, with no paid calls."""

import asyncio
import json
import tempfile
from collections import Counter
from pathlib import Path
from uuid import uuid4

from api.agent import run
from api.provider import Provider
from api.retrieval import index
from api.store import Store, session_id
from evals.grounding import audit


async def turn(db, provider, sid, question, mode="chat", fault=None, *, confirmation=None):
    uid = str(uuid4())
    db.begin(sid, uid, question, mode)
    return [e async for e in run(db, provider, sid, uid, question, mode, fault, confirmation=confirmation)]


async def evaluate(db):
    provider = Provider(db, key="")
    db.initialize()
    await index(db, provider)
    data = json.loads((Path(__file__).with_name("cases.json")).read_text())
    failures = []
    for split, families in data.items():
        counts = Counter()
        for family, tier, target, source, questions in families:
            for question in questions:
                sid = session_id(db.create(tier))
                if family == "invoice_limits":
                    with db.transaction(True) as tx:
                        tx.run("UPDATE sessions SET amount=5001 WHERE id=?", (sid,))
                if family == "confirmed_write":
                    await turn(db, provider, sid, "Please check my renewal refund.")
                events = await turn(db, provider, sid, question)
                outcome = events[-1].get("outcome")
                evidence = next(
                    (e["accepted"] for e in events if e["type"] == "evidence.checked"),
                    None,
                )
                with db.transaction() as tx:
                    writes = tx.all(
                        "SELECT kind,receipt FROM actions WHERE sid=?", (sid,)
                    )
                facts = audit(events, db.session(sid), writes, target, source)
                bad = [name for name, valid in facts if not valid]
                counts["billing_fact_checks"] += len(facts)
                counts["unsupported"] += len(bad)
                if bad:
                    failures.append((split, question, "unsupported facts", bad))
                actual = sorted(w["kind"] for w in writes)
                expected = {
                    "refunded": ["issue_refund"],
                    "escalated": ["create_ticket"],
                }.get(target, [])
                counts["cases"] += 1
                counts["disposition"] += outcome == target
                counts["evidence"] += evidence == source
                counts["ledger"] += actual == expected
                if (outcome, evidence, actual) != (target, source, expected):
                    failures.append(
                        (
                            split,
                            question,
                            (target, source, expected),
                            (outcome, evidence, actual),
                        )
                    )
        print(split, dict(counts))
    for failure in failures:
        print("FAIL", *failure)
    return not failures


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        passed = asyncio.run(evaluate(Store(Path(temp) / "eval.db", dsn="")))
    raise SystemExit(0 if passed else 1)
