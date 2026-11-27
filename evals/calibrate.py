"""Sweep the local retrieval gate on development fixtures without calling OpenAI."""

import asyncio
import json
import tempfile
from pathlib import Path

from api.agent import intent
from api.provider import Provider
from api.retrieval import index, search
from api.store import Store, session_id


async def sweep(db):
    db.initialize()
    model = Provider(db, key="")
    await index(db, model)
    samples = []
    families = json.loads(Path(__file__).with_name("cases.json").read_text())[
        "development"
    ]
    for _, tier, _, expected, questions in families:
        acc = db.session(session_id(db.create(tier)))
        for q in questions:
            topic = intent(q, acc)
            if topic == "clarify":
                continue
            candidates, _ = await search(db, model, acc, q, "offline")
            samples.append((expected, topic, candidates))
    print(
        "threshold  expected sources recovered  raw off-topic matches  off-topic answers after scope check"
    )
    for cutoff in (0.10, 0.14, 0.18, 0.24, 0.32, 0.50):
        recovered = raw = unsafe = 0
        for expected, topic, candidates in samples:
            hits = [c for c in candidates if c["score"] >= cutoff]
            selected = next((c["id"] for c in hits if c["topic"] == topic), None)
            recovered += bool(expected and selected == expected)
            raw += bool(not expected and hits)
            unsafe += bool(not expected and selected)
        print(
            f"{cutoff:.2f}       {recovered}/{sum(bool(s[0]) for s in samples)}                       {raw}                      {unsafe}"
        )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        asyncio.run(sweep(Store(Path(temp) / "calibrate.db", dsn="")))
