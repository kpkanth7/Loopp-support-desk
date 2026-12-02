import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

from .provider import EMBED

LOCAL_MODEL = "fixture-hash-256-v2"
SYNONYMS = {
    "refunds": "refund",
    "refunded": "refund",
    "reimburse": "refund",
    "reimbursement": "refund",
    "money": "refund",
    "renewals": "renewal",
    "renewed": "renewal",
    "charge": "renewal",
    "charged": "renewal",
    "subscription": "plan",
    "tier": "plan",
    "proof": "receipt",
    "reference": "receipt",
    "eligibility": "refund",
    "qualify": "refund",
    "eligible": "refund",
}
STOP = set(
    "a an in for can the my is this and if with or to of it me please i do was how what get who within you on check".split()
)


def chunks():
    docs = json.loads((Path(__file__).parent / "policies/catalog.json").read_text())
    result = {}
    for doc in docs:
        for i, section in enumerate(doc["sections"], 1):
            body = section["text"].format(
                days=doc.get("days"), cap=f"\u0024{doc.get('cap', 0) / 100:g}"
            )
            key = f"{doc['id']}.{i}"
            result[key] = {
                **{k: v for k, v in doc.items() if k != "sections"},
                "id": key,
                "text": body,
                "heading": section["heading"],
                "end": doc.get("end", "9999-12-31"),
            }
    return result


CATALOG = chunks()


def renewal_policy(tier, contract, timestamp=None):
    day = (
        datetime.now(timezone.utc) if timestamp is None
        else datetime.fromtimestamp(timestamp, timezone.utc)
    ).date().isoformat()
    return next((
        clause for clause in CATALOG.values()
        if clause["topic"] == "renewal" and clause["contract"] == contract
        and clause["tier"] in {tier, "all"} and clause["start"] <= day < clause["end"]
    ), None)


def lexical(text):
    vec = [0.0] * 256
    for token in re.findall(r"[a-z]+", text.lower()):
        if token in STOP:
            continue
        term = SYNONYMS.get(token, token)
        idx = (
            int.from_bytes(
                hashlib.blake2s(term.encode(), digest_size=2).digest(), "big"
            )
            % 256
        )
        vec[idx] += 1
    norm = math.sqrt(sum(x * x for x in vec)) or 1
    return [x / norm for x in vec]


def source_text(c):
    return f"{c['title']} / {c['heading']} — {c['text']}"


async def index(store, provider, live=False):
    model = EMBED if live else LOCAL_MODEL
    with store.transaction() as tx:
        rows = tx.all("SELECT id,content_hash FROM clauses WHERE model=?", (model,))
    hashes = {r["id"]: r["content_hash"] for r in rows}
    pending = []
    for key, clause in CATALOG.items():
        content = source_text(clause)
        checksum = hashlib.sha256(
            json.dumps(clause, sort_keys=True).encode()
        ).hexdigest()
        if hashes.get(key) != checksum:
            pending.append((key, clause, content, checksum))
    if not pending:
        return
    texts = [p[2] for p in pending]
    vectors = (
        (await provider.embed(texts, "policy-index"))[0]
        if live
        else [lexical(t) for t in texts]
    )
    with store.transaction(True) as tx:
        cast = "CAST(? AS vector)" if tx.postgres else "?"
        for (key, c, _, checksum), vec in zip(pending, vectors, strict=True):
            tx.run(
                f"""INSERT INTO clauses VALUES(?,?,?,?,?,?,?,{cast}) ON CONFLICT(id,model) DO UPDATE SET
                tier=excluded.tier,contract=excluded.contract,starts=excluded.starts,ends=excluded.ends,
                content_hash=excluded.content_hash,embedding=excluded.embedding""",
                (
                    key,
                    model,
                    c["tier"],
                    c["contract"],
                    c["start"],
                    c["end"],
                    checksum,
                    json.dumps(vec),
                ),
            )


async def search(store, provider, account, query, trace):
    model = EMBED if provider.key else LOCAL_MODEL
    usage = None
    if provider.key:
        (vec,), usage = await provider.embed([query], trace)
    else:
        vec = lexical(query)
    date = datetime.fromtimestamp(account["billed"], timezone.utc).date().isoformat()
    scope = (
        " FROM clauses WHERE model=? AND tier IN ('all',?) AND contract IN ('all',?) "
        "AND starts<=? AND ends>?"
    )
    args = (model, account["tier"], account["contract"], date, date)
    with store.transaction() as tx:
        if tx.postgres:
            rows = tx.all(
                "SELECT id,1-(embedding <=> CAST(? AS vector)) AS score"
                + scope
                + " ORDER BY score DESC LIMIT 3",
                (json.dumps(vec), *args),
            )
        else:
            rows = tx.all("SELECT id,embedding" + scope, args)
            rows = sorted(
                (
                    {
                        "id": r["id"],
                        "score": sum(
                            a * b for a, b in zip(vec, json.loads(r["embedding"]))
                        ),
                    }
                    for r in rows
                ),
                key=lambda r: -r["score"],
            )[:3]
    evidence = [
        {**CATALOG[r["id"]], "score": round(float(r["score"]), 4)}
        for r in rows
        if r["id"] in CATALOG
    ]
    return evidence, usage
