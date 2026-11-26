import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from api.tools import eligible
from api.main import make_app
from api.provider import Provider
from api.retrieval import CATALOG, index
from api.store import Conflict, Limit, Store, digest
from evals.run import turn
from evals.grounding import audit


class SupportTests(unittest.TestCase):
    def test_fact_checker_rejects_invented_amount_and_receipt(self):
        facts = audit(
            [
                {
                    "type": "answer.delta",
                    "text": "I issued a simulated refund of $90.00. Your receipt is RF-1234.",
                }
            ],
            self.db.session(self.sid),
            [],
            "confirmation",
            "RN-PRO-2.1",
        )
        self.assertEqual(
            {k for k, v in facts if not v}, {"amount", "identifier", "refund completed"}
        )

    def test_channel_parity(self):
        for tier, query in (
            ("Pro", "Refund my renewal"),
            ("Starter", "Refund my renewal"),
            ("Contract", "Is my renewal eligible?"),
            ("Pro", "Find my receipt"),
            ("Starter", "What is my plan?"),
            ("Starter", "Please waive the chargeback fee."),
        ):
            observations = []
            for mode in ("chat", "voice"):
                sid = digest(self.db.create(tier))
                events = asyncio.run(turn(self.db, self.model, sid, query, mode))
                observations.append(
                    (
                        events[-1].get("outcome"),
                        [
                            e["accepted"]
                            for e in events
                            if e["type"] == "evidence.checked"
                        ],
                    )
                )
            self.assertEqual(*observations)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Store(Path(self.temp.name) / "test.db", dsn="")
        self.db.initialize()
        self.model = Provider(self.db, key="")
        asyncio.run(index(self.db, self.model))
        self.sid = digest(self.db.create("Pro"))

    def ask(self, text, mode="chat", fault=None):
        return asyncio.run(turn(self.db, self.model, self.sid, text, mode, fault))

    def test_policy_change_only_flips_older_invoice(self):
        rule = CATALOG["RN-PRO-2.1"]
        altered = {**rule, "days": 3}
        for days, expected in (
            (2, (True, True)),
            (5, (True, False)),
            (7, (True, False)),
            (8, (False, False)),
        ):
            acc = {
                **self.db.session(self.sid),
                "billed": int(time.time()) - days * 86400,
            }
            self.assertEqual((eligible(acc, rule), eligible(acc, altered)), expected)

    def test_cross_mode_and_timeout_after_commit(self):
        self.ask("Refund my last renewal")
        recovered = self.ask("Yes, please.", mode="voice", fault="after_commit")
        self.assertIn("tool.failed", [e["type"] for e in recovered])
        receipt = self.ask("Find my refund receipt")
        repeated = self.ask("Yes")
        with self.db.transaction() as tx:
            rows = tx.all(
                "SELECT * FROM actions WHERE sid=? AND kind='issue_refund'", (self.sid,)
            )
        self.assertEqual(len(rows), 1)
        for events in (recovered, receipt, repeated):
            self.assertIn(
                rows[0]["receipt"], " ".join(e.get("text", "") for e in events)
            )

    def test_missing_confirmation_and_unsupported_topic(self):
        self.ask("Go ahead")
        self.ask("Please refund my flight")
        with self.db.transaction() as tx:
            rows = tx.all("SELECT kind FROM actions WHERE sid=?", (self.sid,))
        self.assertEqual(rows, [{"kind": "create_ticket"}])

    def test_stale_proposal(self):
        self.ask("Refund my renewal")
        with self.db.transaction(True) as tx:
            tx.run("UPDATE sessions SET expires=0 WHERE id=?", (self.sid,))
        self.assertEqual(self.ask("Yes")[-1]["outcome"], "clarify")

    def test_failed_lookup_recoverable(self):
        self.assertEqual(
            self.ask("Refund my renewal", fault="search_timeout")[-1]["type"],
            "turn.failed",
        )
        self.assertEqual(self.ask("Refund my renewal")[-1]["outcome"], "confirmation")

    def test_concurrent_budget_reservations(self):
        def reserve(_):
            try:
                return self.db.reserve("development", 600000, "responses", "test")
            except Limit:
                return None

        with ThreadPoolExecutor(2) as workers:
            keys = [k for k in workers.map(reserve, range(2)) if k]
        self.assertEqual(len(keys), 1)
        self.db.settle(keys[0], 50000)
        self.db.settle(keys[0], 0)
        with self.db.transaction() as tx:
            self.assertEqual(
                tx.one("SELECT used FROM budgets WHERE pool='development'")["used"],
                50000,
            )

    def test_one_active_turn_and_replay(self):
        uid = str(uuid4())
        self.db.begin(self.sid, uid, "One", "chat")
        with self.assertRaises(Conflict):
            self.db.begin(self.sid, str(uuid4()), "Two", "chat")
        self.db.cancel(self.sid, uid)
        self.assertEqual(
            self.db.begin(self.sid, uid, "One", "chat")["status"], "interrupted"
        )
        with self.assertRaises(Conflict):
            self.db.begin(self.sid, uid, "Another request", "chat")

    def test_http_session_isolation_and_rate_limit(self):
        with TestClient(make_app(self.db, self.model)) as client:
            self.assertEqual(
                client.post(
                    "/api/turn", json={"id": str(uuid4()), "text": "Hi"}
                ).status_code,
                401,
            )
            client.post("/api/session", json={"tier": "Pro"})
            uid = str(uuid4())
            res = client.post(
                "/api/turn", json={"id": uid, "text": "Refund my renewal"}
            )
            frames = [
                json.loads(line[6:])
                for line in res.text.splitlines()
                if line.startswith("data: ")
            ]
            self.assertEqual(frames[0]["type"], "turn.started")
            self.assertEqual(frames[-1]["type"], "turn.done")
            after = client.get(f"/api/turn/{uid}/events?after=3").json()
            self.assertEqual(after["events"], frames[3:])
            client.post("/api/session", json={"tier": "Starter"})
            self.assertEqual(client.get(f"/api/turn/{uid}/events").status_code, 404)
            self.assertEqual(client.get("/api/operations").status_code, 403)
            for _ in range(5):
                self.assertEqual(
                    client.post(
                        "/api/turn", json={"id": str(uuid4()), "text": "Hi"}
                    ).status_code,
                    200,
                )
            self.assertEqual(
                client.post(
                    "/api/turn", json={"id": str(uuid4()), "text": "Hi"}
                ).status_code,
                429,
            )


if __name__ == "__main__":
    unittest.main()
