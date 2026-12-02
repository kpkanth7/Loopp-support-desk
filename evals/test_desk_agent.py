"""Exercise the live tool loop with recorded-shaped model responses and a real ledger."""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from api.desk_agent import CASE_CONFIRMATION_TEXT, REFUND_CONFIRMATION_TEXT
from api.provider import Provider, Unavailable
from api.retrieval import CATALOG
from api.store import Store, session_id
from api.tools import utc_date
from evals.run import turn


def call(name, **args):
    return {
        "type": "function_call",
        "name": name,
        "call_id": "call_" + name,
        "arguments": json.dumps(args),
    }


def answer(*sentences, sources=(), disposition="answer", topic="none"):
    return {
        "type": "message",
        "content": [{"type": "output_text", "text": json.dumps({
            "sentences": sentences,
            "sources": sources,
            "disposition": disposition,
            "case_topic": topic,
        })}],
    }


class TestDeskAgent(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Store(Path(directory.name) / "desk.db", dsn="")
        self.db.initialize()
        self.model = Provider(self.db, key="fixture")
        self.sid = session_id(self.db.create("Pro"))

    def ask(self, question, *outputs, mode="chat", fault=None, rule="RN-PRO-2.1", confirmation=None):
        responses = AsyncMock(side_effect=[
            ({"output": [output]}, {"model": "fixture", "micro_usd": 0}) for output in outputs
        ])
        with (
            patch.object(self.model, "responses", responses),
            patch("api.desk_agent.search", new_callable=AsyncMock, return_value=(
                [{**CATALOG[rule], "score": 0.72}], None,
            )),
        ):
            events = asyncio.run(turn(self.db, self.model, self.sid, question, mode, fault, confirmation=confirmation))
        self.assertEqual(responses.await_count, len(outputs))
        payloads = [item.args[0] for item in responses.await_args_list]
        if payloads:
            self.assertEqual(payloads[0]["input"][1]["content"], question)
        return events, payloads

    def records(self):
        with self.db.transaction() as tx:
            return tx.all("SELECT * FROM actions WHERE sid=?", (self.sid,))

    def offer_refund(self):
        events, payloads = self.ask(
            "Could I recover this month's renewal?",
            call("verify_account"),
            call("search_policy", topic="renewal"),
            call("check_eligibility"),
            answer("You qualify for a simulated refund of [[amount]] on [[invoice]].", "Would you like me to issue it?"),
        )
        self.assertEqual(events[-1]["outcome"], "confirmation")
        self.assertEqual(payloads[0]["tool_choice"], "auto")
        self.assertNotIn("check_eligibility", {item["name"] for item in payloads[0]["tools"]})
        self.assertIn("check_eligibility", {item["name"] for item in payloads[2]["tools"]})
        return events[-1]["confirmation"]["offer"]

    def test_voice_conditional_and_cross_channel_refund(self):
        self.offer_refund()
        for question in ("Yes, if there is a refund.", "Yes, issue the $35 refund.", "Could you tell me about my…", "बहुत करीब रीफंड"):
            events, payloads = self.ask(
                question, answer("Can you confirm you want the simulated refund for this invoice?", disposition="clarify"),
                mode="voice",
            )
            self.assertEqual(events[-1]["outcome"], "clarify")
            self.assertNotIn("issue_refund", {item["name"] for item in payloads[0].get("tools", [])})
        self.assertEqual(self.records(), [])
        self.assertTrue(self.db.session(self.sid)["pending"])
        events, payloads = self.ask(
            "Yes, you should do refund.",
            call("issue_refund"),
            answer("I issued a simulated refund of [[refund_amount]].", "Your receipt is [[receipt]]."),
            mode="voice", fault="after_commit",
        )
        self.assertIn("issue_refund", {item["name"] for item in payloads[0]["tools"]})
        self.assertTrue(any(e.get("simulated") for e in events if e["type"] == "tool.failed"))
        self.assertEqual(events[-1]["outcome"], "refunded")
        receipt, = self.records()
        events, payloads = self.ask(
            "When was that issued?", call("find_receipt"),
            answer("Your simulated refund was issued on [[receipt_date]].", sources=["RC-1.1"]),
        )
        self.assertTrue(any(utc_date(receipt["created"], with_time=True) in e.get("text", "") for e in events))
        context = json.loads(payloads[0]["input"][0]["content"])
        self.assertTrue(any(item.get("answer_played_in_full") is False for item in context["recent_conversation"]))
        self.assertEqual(self.records(), [receipt])

    def test_model_writes_off_topic_and_scoped_answers(self):
        events, _ = self.ask(
            "Which mountain has the highest summit?",
            answer("I can help with your Loopp account, subscription, or billing.", disposition="out_of_scope"),
        )
        self.assertEqual(events[-1]["outcome"], "out_of_scope")
        self.assertTrue(any(e["type"] == "model.usage" for e in events))
        self.assertFalse(any(e["type"].startswith("tool.") for e in events))
        self.assertEqual(self.records(), [])
        events, payloads = self.ask(
            "Can I see Rowan Brooks’s support case?",
            answer("Case details are private to the workspace that owns them."),
        )
        self.assertEqual(events[-1]["outcome"], "private_record")
        public_tool, = payloads[0]["tools"]
        self.assertEqual(public_tool["parameters"]["properties"]["topic"]["enum"], ["published_renewal"])
        developer_context = json.loads(payloads[0]["input"][0]["content"])
        self.assertNotIn("customer", developer_context["workspace"])
        self.assertEqual(developer_context["recent_conversation"], [])
        self.assertNotIn(self.db.session(self.sid)["invoice"], payloads[0]["input"][0]["content"])

    def test_demo_names_do_not_block_published_policy_comparison(self):
        events, requests = self.ask(
            "Compare Jamie's and Mina's published renewal refund policies.",
            call("search_policy", topic="published_renewal"),
            answer("Pro has a longer refund window than Starter.", sources=["RN-PRO-2.1", "RN-START-1.1"]),
        )
        self.assertEqual(events[-1]["outcome"], "answer")
        self.assertEqual([tool["name"] for tool in requests[0]["tools"]], ["search_policy"])
        self.assertEqual(self.records(), [])

    def test_confirmation_requires_the_exact_open_offer(self):
        offer = self.offer_refund()
        events, _ = self.ask(REFUND_CONFIRMATION_TEXT, confirmation=str(uuid4()))
        self.assertFalse(events[-1]["retryable"])
        self.assertEqual(self.records(), [])
        events, requests = self.ask(
            REFUND_CONFIRMATION_TEXT, call("issue_refund"),
            answer("Your simulated refund receipt is [[receipt]]."), confirmation=offer,
        )
        self.assertEqual(requests[0]["tool_choice"], {"type": "function", "name": "issue_refund"})
        self.assertEqual(events[-1]["outcome"], "refunded")
        events, _ = self.ask(REFUND_CONFIRMATION_TEXT, confirmation=offer)
        self.assertFalse(events[-1]["retryable"])
        self.assertEqual(len(self.records()), 1)

    def test_case_confirmation_reuses_the_record_for_the_same_offer(self):
        events, _ = self.ask(
            "I'd like someone to review how my renewal was billed.",
            answer("Would you like me to open a case for this billing question?", disposition="case_offer", topic="account"),
        )
        offer = events[-1]["confirmation"]["offer"]
        for expected in ("escalated", "case_status"):
            events, _ = self.ask(
                CASE_CONFIRMATION_TEXT,
                call("create_ticket", topic="account"), answer("Your case is [[case]]."),
                confirmation=offer,
            )
            self.assertEqual(events[-1]["outcome"], expected)
        record, = self.records()
        self.assertEqual(json.loads(record["details"])["status"], "queued_for_human_review")

    def test_case_list_filters_by_status_and_workspace(self):
        self.sid = session_id(self.db.create("Contract"))
        other = session_id(self.db.create("Starter"))
        with self.db.transaction(True) as tx:
            for sid, ref, state, created in (
                (self.sid, "CS-OLDER", {}, 1),
                (self.sid, "CS-ACTIVE", {"status": "in_review"}, 2),
                (self.sid, "CS-CLOSED", {"status": "resolved"}, 3),
                (other, "CS-OTHER", {"status": "in_review"}, 4),
            ):
                tx.run("INSERT INTO actions VALUES(?,?,?,?,?,?)", (
                    sid, "case:" + ref, ref, "create_ticket", json.dumps(state), created,
                ))
        events, _ = self.ask(
            "Which of my cases are active?", call("find_case", scope="active_cases"),
            answer("[[case_list_summary]]"),
            answer("[[case_list_summary]]", "[[case_1_status]]", "[[case_2_status]]"),
        )
        self.assertEqual(events[-1]["outcome"], "case_list")
        lines = " ".join(event["text"] for event in events if event["type"] == "answer.delta")
        self.assertIn("2 active cases", lines)
        self.assertIn("CS-ACTIVE is in review", lines)
        self.assertIn("CS-OLDER is queued for human review", lines)
        self.assertNotIn("CS-CLOSED", lines)
        self.assertNotIn("CS-OTHER", lines)

    def test_older_chat_search_respects_session_and_clear_chat(self):
        old_id = str(uuid4())
        old_question = "My renewal concern was about accessibility."
        self.db.begin(self.sid, old_id, old_question, "chat")
        self.db.event(self.sid, old_id, {"type": "turn.done", "outcome": "answer", "ms": 1}, "done")
        for index in range(24):
            turn_id = str(uuid4())
            self.db.begin(self.sid, turn_id, f"Intervening message {index}", "chat")
            self.db.event(self.sid, turn_id, {"type": "turn.done", "outcome": "answer", "ms": 1}, "done")
        other = session_id(self.db.create("Starter"))
        foreign_id = str(uuid4())
        self.db.begin(other, foreign_id, "A separate accessibility concern.", "chat")
        self.db.event(other, foreign_id, {"type": "turn.done", "outcome": "answer", "ms": 1}, "done")
        events, requests = self.ask(
            "What did I say about accessibility earlier?",
            call("search_conversation", query="accessibility"),
            answer("You mentioned accessibility as a concern about your renewal."),
        )
        self.assertNotIn(old_question, requests[0]["input"][0]["content"])
        result = next(event["result"] for event in events if event["type"] == "tool.completed")
        self.assertEqual([item["question"] for item in result["earlier_messages"]], [old_question])
        self.db.clear_chat(self.sid)
        self.assertEqual(self.db.search_history(self.sid, ["accessibility"]), [])

    def test_open_ended_policy_query_uses_model_phrase(self):
        query = "what counts as proof when a reversal is complete"
        responses = AsyncMock(side_effect=[
            ({"output": [call("search_related_policy", topic="receipt", query=query)]}, {}),
            ({"output": [answer("A completed refund has a receipt linked to its invoice.", sources=["RC-1.1"])]}, {}),
        ])
        with (
            patch.object(self.model, "responses", responses),
            patch("api.desk_agent.search", new_callable=AsyncMock, return_value=(
                [{**CATALOG["RC-1.1"], "score": 0.72}], None,
            )) as search,
        ):
            events = asyncio.run(turn(self.db, self.model, self.sid, "What is acceptable as proof of reimbursement?"))
        self.assertEqual(search.await_args.args[3], query)
        self.assertEqual(events[-1]["outcome"], "answer")
        self.assertTrue(any(event.get("accepted") == "RC-1.1" for event in events))

    def test_contract_case_is_optional_then_reuses_the_ledger(self):
        self.sid = session_id(self.db.create("Contract"))
        original = "Can I request a refund under my agreement?"
        events, payloads = self.ask(
            original,
            call("verify_account"), call("search_policy", topic="renewal"), call("find_case", scope="renewal_review"),
            answer("Your agreement requires a specialist to review the refund.", "Would you like me to open a case?", sources=["CT-1.1"], disposition="case_offer", topic="renewal"),
            rule="CT-1.1",
        )
        self.assertEqual(events[-1]["outcome"], "case_offered")
        for payload in payloads:
            self.assertTrue({"issue_refund", "check_eligibility", "create_ticket"}.isdisjoint(
                item["name"] for item in payload.get("tools", [])
            ))
        self.assertEqual(self.records(), [])
        for expected in ("escalated", "contract_details"):
            events, _ = self.ask(
                "So, yeah, go ahead with the support case.",
                call("create_ticket", topic="renewal") if expected == "escalated" else call("verify_account"),
                *([call("create_ticket", topic="renewal")] if expected == "contract_details" else []),
                answer("Case [[case]] is queued for review."),
                mode="voice", rule="CT-1.1",
            )
            self.assertEqual(events[-1]["outcome"], expected)
        case, = self.records()
        self.assertEqual(json.loads(case["details"])["summary"], original)
        events, _ = self.ask(
            "No, I want to know when it was opened.",
            call("find_case", scope="case"),
            answer("We opened [[case]] on [[case_date]]."),
            rule="CT-1.1",
        )
        self.assertIn(utc_date(case["created"], with_time=True), events[-2]["text"])
        self.assertEqual(self.records(), [case])

    def test_invalid_facts_are_rejected_before_rendering(self):
        events, _ = self.ask(
            "When was my renewal?",
            call("verify_account"),
            answer("It was for $71.", sources=["RN-PRO-2.1"]),
            answer("Your [[amount]] renewal was billed on [[billed_date]]."),
        )
        lines = [e["text"] for e in events if e["type"] == "answer.delta"]
        self.assertEqual(len(lines), 1)
        self.assertIn("$24.00", lines[0])
        self.assertNotIn("$71", lines[0])

    def test_record_status_needs_a_verified_lookup(self):
        events, _ = self.ask(
            "Has my refund been issued?",
            answer("Your refund has already been issued."),
            call("find_receipt"),
            answer("[[refund_status]]", sources=["RC-1.1"]),
        )
        self.assertEqual(self.records(), [])
        self.assertEqual(
            [event["text"] for event in events if event["type"] == "answer.delta"],
            ["There is no completed simulated refund recorded for this renewal."],
        )

    def test_insufficient_evidence_requires_a_review_offer(self):
        responses = AsyncMock(side_effect=[
            ({"output": [call("verify_account")]}, {}),
            ({"output": [call("search_policy", topic="renewal")]}, {}),
        ])
        with (
            patch.object(self.model, "responses", responses),
            patch("api.desk_agent.search", new_callable=AsyncMock, return_value=(
                [{**CATALOG["RN-PRO-2.1"], "score": 0.22}], None,
            )),
        ):
            events = asyncio.run(turn(self.db, self.model, self.sid, "Would this renewal qualify?"))
        self.assertEqual(responses.await_count, 2)
        self.assertEqual(events[-1]["outcome"], "case_offered")
        self.assertEqual(events[-1]["case_topic"], "renewal")
        self.assertTrue(any(event["type"] == "decision.checked" for event in events))
        self.assertFalse(self.db.session(self.sid)["pending"])
        self.assertEqual(self.records(), [])

    def test_written_refund_is_recovered_after_model_failure(self):
        self.offer_refund()
        responses = AsyncMock(side_effect=[
            ({"output": [call("issue_refund")]}, {}),
            Unavailable("The model is temporarily unavailable."),
        ])
        with patch.object(self.model, "responses", responses):
            events = asyncio.run(turn(self.db, self.model, self.sid, "Yes, issue the refund."))
        record, = self.records()
        self.assertEqual(events[-1]["outcome"], "refunded")
        self.assertTrue(any(record["receipt"] in event.get("text", "") for event in events))
        self.assertTrue(any(event["type"] == "decision.checked" for event in events))


if __name__ == "__main__":
    unittest.main()
