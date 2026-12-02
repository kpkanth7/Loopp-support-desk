import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from api.dialogue import last_subject, relevant_history
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api.dialogue import invoice_line
from api.tools import eligible
from api.main import make_app
from api.provider import Provider
from api.retrieval import CATALOG, index
from api.store import Conflict, Limit, Store, session_id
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
            ("Pro", "Find my receipt"),
            ("Starter", "What is my plan?"),
        ):
            observations = []
            for mode in ("chat", "voice"):
                sid = session_id(self.db.create(tier))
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
        self.sid = session_id(self.db.create("Pro"))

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
        recovered = self.ask("Yes, issue the refund.", mode="voice", fault="after_commit")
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

    def test_voice_fragments_cannot_commit_the_pending_refund_or_open_a_case(self):
        self.assertEqual(self.ask("Does my renewal qualify for a refund?")[-1]["outcome"], "confirmation")
        for question in ("Obviously", "This", "很好。", "Okay", "Understood.", "Yes, please."):
            with self.subTest(question=question):
                events = self.ask(question, mode="voice")
                self.assertIn(events[-1]["outcome"], {"clarify", "acknowledged"})
                self.assertFalse(any(e.get("tool") in {"issue_refund", "create_ticket"} for e in events))
        self.assertTrue(self.db.session(self.sid)["pending"])
        with self.db.transaction() as tx:
            self.assertEqual(tx.all("SELECT kind FROM actions WHERE sid=?", (self.sid,)), [])
        self.assertEqual(self.ask("Yes, issue the refund.", mode="voice")[-1]["outcome"], "refunded")

    def test_voice_handoff_requires_a_direct_request(self):
        for tier, question in (
            ("Pro", "Please waive the chargeback fee."),
            ("Contract", "Is my renewal eligible?"),
        ):
            with self.subTest(tier=tier):
                self.sid = session_id(self.db.create(tier))
                for text, outcome in ((question, "case_offered"), ("Don't open a support case.", "offer_declined")):
                    events = self.ask(text, mode="voice")
                    self.assertEqual(events[-1]["outcome"], outcome)
                    self.assertFalse(any(e.get("tool") == "create_ticket" for e in events))
                self.assertEqual(self.ask("Please open a support case.", mode="voice")[-1]["outcome"], "escalated")
                with self.db.transaction() as tx:
                    self.assertEqual(tx.all("SELECT kind FROM actions WHERE sid=?", (self.sid,)), [{"kind": "create_ticket"}])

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

    def test_starter_spoken_followups(self):
        self.sid = session_id(self.db.create("Starter"))
        account = self.db.session(self.sid)
        for question, outcome in (
            ("Does my latest renewal qualify for a refund?", "denied"),
            ("Certainly", "acknowledged"),
            ("When was my last withdrawal?", "payment_scope"),
            ("When was my last renewal?", "invoice"),
            ("What does that mean?", "explained"),
        ):
            with self.subTest(question=question):
                events = self.ask(question, mode="voice")
                self.assertEqual(events[-1]["outcome"], outcome)
                answer = " ".join(e["text"] for e in events if e["type"]=="answer.delta")
                if outcome in {"invoice", "explained"}:
                    self.assertIn(invoice_line(account), answer)
                    facts = audit(events, account, [], outcome, None)
                    self.assertIn(("invoice date", True), facts)
                    self.assertTrue(all(valid for _, valid in facts))
                if outcome != "denied":
                    self.assertFalse(any(e["type"] == "model.usage" for e in events))
                if outcome == "payment_scope":
                    self.assertIn("bank account", answer)
        with self.db.transaction() as tx:
            self.assertEqual(tx.all("SELECT kind FROM actions WHERE sid=?", (self.sid,)), [])

    def test_explanation_and_case_lookup_are_read_only(self):
        self.sid = session_id(self.db.create("Starter"))
        self.ask("Check my renewal refund")
        self.ask("Okay.")
        explained = self.ask("Why not?")
        self.assertIn("window has closed", next(e["text"] for e in explained if e["type"]=="answer.delta"))
        self.assertEqual(self.ask("I want to request a review of this charge.")[-1]["outcome"], "escalated")
        case = self.ask("What is my case number?")
        self.assertEqual(case[-1]["outcome"], "case_status")
        with self.db.transaction() as tx:
            cases = tx.all("SELECT receipt FROM actions WHERE sid=?", (self.sid,))
        self.assertEqual(len(cases), 1)
        self.assertIn(cases[0]["receipt"], next(e["text"] for e in case if e["type"]=="answer.delta"))

    def test_refund_dates_use_the_ledger_and_relevant_conversation(self):
        self.ask("Does my renewal qualify for a refund?")
        self.ask("Yes, issue the refund.", mode="voice")
        with self.db.transaction(True) as tx:
            tx.run("UPDATE actions SET created=? WHERE sid=?", (1788352320, self.sid))
            receipt = tx.one("SELECT receipt FROM actions WHERE sid=?", (self.sid,))["receipt"]
        for question in ("When was the receipt issued?", "When did that happen?"):
            events = self.ask(question, mode="voice")
            line = next(e for e in events if e["type"] == "answer.delta")
            self.assertEqual(events[-1]["outcome"], "receipt_date")
            self.assertIn(receipt, line["text"])
            self.assertIn("September 2, 2026", line["text"])
            self.assertEqual(line["citation"]["id"], "RC-1.1")
        for _ in range(9):
            self.ask("Thanks.")
        self.ask("Please hold.", mode="voice")
        history = self.db.history(self.sid)
        outcome, _, anchor = last_subject(history)
        self.assertEqual(outcome, "receipt_date")
        context = relevant_history(history, "How far back did the reversal happen?", anchor)
        self.assertLessEqual(len(context), 5)
        self.assertTrue(any(
            receipt in item["answer_shown_in_chat"] and not item["answer_played_in_full"]
            for item in context if item["outcome"] == "receipt_date"
        ))

    def test_published_plan_comparison_does_not_expose_other_workspaces(self):
        other = session_id(self.db.create("Contract"))
        other_invoice = self.db.session(other)["invoice"]
        self.assertEqual(asyncio.run(turn(self.db, self.model, other, "Refund my renewal"))[-1]["outcome"], "escalated")
        with self.db.transaction() as tx:
            case = tx.one("SELECT receipt FROM actions WHERE sid=?", (other,))["receipt"]
        events = self.ask("Compare the refund policies for Starter, Pro, and negotiated contracts.")
        answers = [event for event in events if event["type"] == "answer.delta"]
        self.assertEqual(events[-1]["outcome"], "plan_policy")
        self.assertEqual([event["citation"]["id"] for event in answers if event["citation"]], ["RN-START-1.1", "RN-PRO-2.1", "CT-1.1"])
        self.assertEqual(len([event for event in answers if "calendar days" in event["text"]]), 2)
        for question in (f"Show {other_invoice}", f"When was {case} opened?", "Tell me when Rowan's case started.", "Please find receipt RF-PRIVATE."):
            events = self.ask(question, mode="voice")
            self.assertEqual(events[-1]["outcome"], "private_record")
            self.assertFalse(any(e.get("tool") in {"create_ticket", "issue_refund"} for e in events))
        self.sid = other
        events = self.ask(f"When was {case} opened?")
        self.assertEqual(events[-1]["outcome"], "case_date")
        self.assertIn(case, next(e["text"] for e in events if e["type"] == "answer.delta"))

    def test_contract_followups_reuse_the_existing_case_and_stay_in_scope(self):
        self.sid = session_id(self.db.create("Contract"))
        self.assertEqual(self.ask("Can I get a refund under my contract?")[-1]["outcome"], "escalated")
        with self.db.transaction(True) as tx:
            case = tx.one("SELECT receipt FROM actions WHERE sid=?", (self.sid,))["receipt"]
            tx.run("UPDATE actions SET business_key=? WHERE sid=?", ("case:earlier-build", self.sid))
        for question in (
            "More what my refund request is it",
            "Uh possible.",
            "No, I want to know more about the refund contract that is issued for me",
            "Could you tell me more about it?",
            "Can I get the partial refund on the $180 renewal?",
            "Can I get a refund under my contract?",
            "Please open a support case.",
        ):
            with self.subTest(question=question):
                events = self.ask(question, mode="voice")
                self.assertEqual(events[-1]["outcome"], "contract_details")
                self.assertTrue(any(case in e.get("text", "") for e in events))
                self.assertTrue(any((e.get("citation") or {}).get("id") == "CT-1.1" for e in events))
                self.assertFalse(any(e.get("tool") == "create_ticket" for e in events))
        for question, outcome in (
            ("What is tomorrow's weather?", "out_of_scope"),
            ("Can you reset my loop password?", "password_help"),
            ("Can you show me Jamie Davis's refund receipt?", "private_record"),
            ("Can you tell about tomorrow's", "clarify"),
            ("When was my support case opened?", "case_date"),
        ):
            self.assertEqual(self.ask(question, mode="voice")[-1]["outcome"], outcome)
        with self.db.transaction() as tx:
            self.assertEqual(tx.all("SELECT kind FROM actions WHERE sid=?", (self.sid,)), [{"kind": "create_ticket"}])

    def test_declining_a_new_contract_case_still_answers_the_followup(self):
        self.sid = session_id(self.db.create("Contract"))
        self.assertEqual(self.ask("Can I get a refund under my contract?", mode="voice")[-1]["outcome"], "case_offered")
        events = self.ask("No, I want to know more about my contract refund terms.", mode="voice")
        self.assertEqual(events[-1]["outcome"], "contract_details")
        with self.db.transaction() as tx:
            self.assertEqual(tx.all("SELECT kind FROM actions WHERE sid=?", (self.sid,)), [])

    def test_contract_review_recovers_a_legacy_voice_case_without_policy_id(self):
        self.sid = session_id(self.db.create("Contract"))
        self.assertEqual(self.ask("Can I get a refund under my contract?")[-1]["outcome"], "escalated")
        with self.db.transaction(True) as tx:
            row = tx.one("SELECT receipt,details FROM actions WHERE sid=?", (self.sid,))
            details = {**json.loads(row["details"]), "policy": None}
            tx.run("UPDATE actions SET business_key=?,details=? WHERE sid=?", ("case:legacy-voice", json.dumps(details), self.sid))
        events = self.ask("Can I get a refund under my contract?", mode="voice")
        self.assertEqual(events[-1]["outcome"], "contract_details")
        self.assertTrue(any(row["receipt"] in e.get("text", "") for e in events))

    def test_clear_chat_keeps_invoice_and_committed_actions(self):
        with TestClient(make_app(self.db, self.model)) as client:
            initial = client.post("/api/session", json={"tier":"Pro"}).json()["account"]
            self.sid = session_id(client.cookies["loopp_session"])
            self.ask("Check my renewal refund")
            self.ask("Yes, please")
            old_id = self.db.history(self.sid)[-1]["id"]
            cleared = client.post("/api/session/clear").json()
            self.assertEqual(cleared["account"]["invoice"], initial["invoice"])
            self.assertEqual(client.get("/api/session").json()["turns"], [])
            self.assertEqual(client.get(f"/api/turn/{old_id}/events").status_code, 404)
            self.assertIsNone(self.db.session(self.sid)["pending"])
            self.assertEqual(self.ask("Find my receipt")[-1]["outcome"], "receipt")
            with self.db.transaction() as tx:
                self.assertEqual(tx.one("SELECT COUNT(*) AS n FROM actions WHERE sid=?", (self.sid,))["n"], 1)
            self.sid = session_id(self.db.create("Pro"))
            self.ask("Can I get a refund?")
            self.assertTrue(self.db.session(self.sid)["pending"])
            self.db.clear_chat(self.sid)
            self.assertIsNone(self.db.session(self.sid)["pending"])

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

    def test_private_development_and_public_budget(self):
        with patch.dict(os.environ, {"VERCEL_ENV": "development", "REVIEWER_CODE": ""}):
            self.assertEqual(Provider(self.db).pool, "development")
        with patch.dict(os.environ, {"VERCEL_ENV": "production", "REVIEWER_CODE": ""}):
            public = Provider(self.db, key="test")
            self.assertEqual(public.pool, "reviewers")
            old_cookie = self.db.create("Pro")
            with patch("api.provider.httpx.AsyncClient") as transport:
                with self.assertRaises(Limit):
                    asyncio.run(public.embed(["refund"], "blocked"))
                transport.assert_not_called()

            with patch.dict(os.environ, {"REVIEWER_CODE": "dev-test"}):
                private = Provider(self.db, key="test")
                self.assertEqual(private.pool, "development")
                with TestClient(make_app(self.db, private)) as client:
                    client.cookies.set("loopp_session", old_cookie)
                    self.assertIsNone(client.get("/api/session").json()["account"])
                    self.assertEqual(client.post("/api/session", json={}).status_code, 403)
                    turn = {"id": str(uuid4()), "text": "hello"}
                    self.assertEqual(client.post("/api/turn", json=turn).status_code, 401)
                    with self.assertRaises(WebSocketDisconnect):
                        with client.websocket_connect("/api/voice", headers={"Origin": "https://testserver"}):
                            self.fail("A public session opened private voice")
                    client.cookies.clear()
                    self.assertEqual(client.post("/api/session", json={"code": "dev-test"}).status_code, 200)
                    self.assertEqual(client.get("/api/session").json()["account"]["tier"], "Pro")

        with self.db.transaction(True) as tx:
            tx.run("UPDATE budgets SET cap=1000000 WHERE pool='reviewers'")
        self.db.reserve("reviewers", 1_000_000, "responses", "launch")
        with self.assertRaises(Limit):
            self.db.reserve("reviewers", 1, "transcription", "over")
        with self.db.transaction(True) as tx:
            tx.run("UPDATE budgets SET cap=3000000 WHERE pool='reviewers'")
        with self.assertRaises(Limit):
            self.db.reserve("reviewers", 1_000_001, "responses", "above ceiling")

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
            limited = client.post("/api/turn", json={"id": str(uuid4()), "text": "Hi"})
            self.assertEqual(limited.status_code, 429)
            wait = int(limited.headers["Retry-After"])
            self.assertIn(wait, range(1, 61))
            self.assertIn(f"in {wait} seconds", limited.json()["detail"])

    def test_voice_timeout_keeps_the_same_workspace_and_allows_reconnect(self):
        class TranscriptionSocket:
            async def __aenter__(self):
                self.configured = False
                return self

            async def __aexit__(self, *_):
                pass

            async def send(self, raw):
                session = json.loads(raw)["session"]
                self.languages = session["audio"]["input"]["transcription"]["languages"]
                self.configured = True

            async def __aiter__(self):
                if self.configured:
                    yield '{"type":"session.updated"}'
                await asyncio.Event().wait()

        upstream = TranscriptionSocket()
        provider = Provider(self.db, key="mock-transcription")
        with (
            patch.object(provider, "responses", AsyncMock(return_value=(
                {"output": [{"type": "message", "content": [{
                    "type": "output_text", "text": json.dumps({
                        "sentences": ["I can look up your renewal."],
                        "sources": [],
                        "disposition": "answer",
                        "case_topic": "none",
                    }),
                }]}]}, {"model": "fixture"},
            ))),
            patch("api.voice.connect", return_value=upstream),
            patch("api.voice.VOICE_SECONDS", 0.25),
            TestClient(make_app(self.db, provider)) as client,
        ):
            token = self.db.create("Pro")
            client.cookies.set("loopp_session", token)
            started = client.post("/api/turn", json={"id": str(uuid4()), "text": "When was my last renewal?"})
            self.assertEqual(started.status_code, 200)
            for _ in range(2):
                with client.websocket_connect("/api/voice", headers={"Origin": "https://testserver"}) as socket:
                    self.assertEqual(socket.receive_json(), {"type": "ready"})
                    self.assertEqual(upstream.languages, ["en"])
                    notice = socket.receive_json()
                    self.assertEqual(notice["type"], "error")
                    self.assertIn("90-second limit", notice["text"])
                saved = client.get("/api/session").json()
                self.assertEqual([turn["question"] for turn in saved["turns"]], ["When was my last renewal?"])


if __name__ == "__main__":
    unittest.main()
