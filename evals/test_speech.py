"""Speech quotas and the verified-reply audio route."""

import asyncio
import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from api.main import make_app
from api.provider import Provider, Unavailable
from api.speech import AzureSpeech
from api.store import Limit, Store, session_id


class SpeechTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Store(Path(directory.name) / "speech.sqlite3", dsn="")
        self.db.initialize()

    def test_public_limits_all_apply_and_month_resets(self):
        start = datetime(2026, 11, 1, 12, tzinfo=timezone.utc).timestamp()
        reserve = self.db.reserve_speech
        with self.assertRaises(Limit):
            reserve("reviewers", 1, "unlaunched")
        with self.db.transaction(True) as tx:
            tx.run("UPDATE budgets SET cap=1000000 WHERE pool='reviewers'")
        with patch("api.store.time.time") as now:
            for day, amount in [(0, 20000), (1, 20000), (2, 20000), (3, 10000)]:
                now.return_value = start + day * 86400
                reserve("reviewers", amount, f"day-{day}")
                if day == 0:
                    with self.assertRaises(Limit):
                        reserve("reviewers", 1, "daily-over")
            now.return_value = start + 4 * 86400
            with self.assertRaises(Limit):
                reserve("reviewers", 1, "weekly-over")
            for day, amount in [(8, 20000), (9, 10000)]:
                now.return_value = start + day * 86400
                reserve("reviewers", amount, f"day-{day}")
            now.return_value = start + 10 * 86400
            with self.assertRaises(Limit):
                reserve("reviewers", 1, "monthly-over")
            reserve("development", 1, "separate-pool")
            now.return_value = datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp()
            reserve("reviewers", 1, "new-month")

    def test_concurrent_requests_and_settlement(self):
        def claim(index):
            try:
                return self.db.reserve_speech("development", 1500, str(index))
            except Limit:
                return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            keys = [key for key in pool.map(claim, range(6)) if key]
        self.assertEqual(len(keys), 3)
        self.db.settle_speech(keys[0], False)
        self.db.settle_speech(keys[1], True)
        self.db.settle_speech(keys[1], False)
        with self.db.transaction() as tx:
            window = self.db.speech_windows(tx, "development", True, time.time())[0]
        self.assertEqual((window["used"], window["reserved"], window["remaining"]), (1500, 1500, 2000))

    def test_only_owned_verified_text_is_rendered_and_metered_once(self):
        requests = []
        reply = "I found the invoice & receipt <details>."

        def render(request):
            requests.append(request)
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "fixture-access-token"})
            return httpx.Response(200, headers={"Content-Type": "audio/mpeg"}, content=b"mock mp3")

        async_client = httpx.AsyncClient
        tenant = str(uuid4())
        application = str(uuid4())
        speech = AzureSpeech(key="", tenant_id=tenant, client_id=application, resource="loopp-speech")
        llm = Provider(self.db, key="")
        llm.pool = "development"
        token = self.db.create("Pro")
        sid = session_id(token)
        turn = str(uuid4())
        self.db.begin(sid, turn, "Question", "voice")
        self.db.event(sid, turn, {"type": "answer.delta", "text": reply, "ms": 1})
        route = f"/api/turn/{turn}/speech"

        with (
            patch("api.speech.httpx.AsyncClient", side_effect=lambda **options: async_client(
                transport=httpx.MockTransport(render), **options)),
            patch.dict(os.environ, {"OPERATOR_TOKEN": "fixture-operator"}),
            TestClient(make_app(self.db, llm, speech)) as client,
        ):
            self.assertEqual(client.post(route, json={"voice": "ryan"}).status_code, 401)
            client.cookies.set("loopp_session", self.db.create("Starter"))
            self.assertEqual(client.post(route, json={"voice": "ryan"}).status_code, 404)
            client.cookies.set("loopp_session", token)
            self.assertEqual(client.post(route, json={"voice": "ryan"}).status_code, 404)
            self.db.event(sid, turn, {"type": "turn.done", "ms": 2}, "done")
            self.assertEqual(client.post(route, json={"voice": "arbitrary"}).status_code, 422)
            self.assertEqual(client.post(route, json={"voice": "ryan"}).status_code, 503)
            self.assertEqual(requests, [])
            auth = {"x-vercel-oidc-token": "fixture-workload-token"}
            response = client.post(route, json={"voice": "ryan"}, headers=auth)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.content, b"mock mp3")
            self.assertEqual(client.post(route, json={"voice": "ryan"}, headers=auth).status_code, 409)
            self.assertEqual(len(requests), 3)
            exchange, synthesis, _ = requests
            self.assertEqual(str(exchange.url), f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token")
            self.assertEqual(parse_qs(exchange.content.decode()), {
                "client_id": [application],
                "scope": ["https://cognitiveservices.azure.com/.default"],
                "grant_type": ["client_credentials"],
                "client_assertion_type": ["urn:ietf:params:oauth:client-assertion-type:jwt-bearer"],
                "client_assertion": ["fixture-workload-token"],
            })
            self.assertEqual(str(synthesis.url), "https://loopp-speech.cognitiveservices.azure.com/tts/cognitiveservices/v1")
            self.assertEqual(synthesis.headers["authorization"], "Bearer fixture-access-token")
            self.assertNotIn("Ocp-Apim-Subscription-Key", synthesis.headers)
            self.assertIn(b'<voice name="en-GB-RyanNeural">I found the invoice &amp; receipt &lt;details&gt;.', synthesis.content)
            operations = client.get("/api/operations", headers={"Authorization": "Bearer fixture-operator"})
            self.assertEqual(operations.status_code, 200)
            windows = operations.json()["speech_budgets"]
            day = next(w for w in windows if w["pool"] == "development" and w["window"] == "day")
            self.assertGreater(day["used"], len(reply))
            self.assertEqual(day["reserved"], 0)

    def test_uncertain_provider_charge_stays_reserved(self):
        def render(request):
            if len(attempts) == 0:
                attempts.append(request)
                return httpx.Response(429)
            raise httpx.ReadTimeout("The response timed out.", request=request)

        attempts = []
        async_client = httpx.AsyncClient
        speech = AzureSpeech(key="fixture-key", region="eastus")
        with patch("api.speech.httpx.AsyncClient", side_effect=lambda **options: async_client(
            transport=httpx.MockTransport(render), **options,
        )):
            for trace in ("rate-limit", "read-timeout"):
                with self.assertRaises(Unavailable):
                    asyncio.run(speech.render(self.db, "development", trace, "jenny", "Hello"))
        with self.db.transaction() as tx:
            window = self.db.speech_windows(tx, "development", True, time.time())[0]
        self.assertEqual((window["used"], window["reserved"]), (0, 5))


if __name__ == "__main__":
    unittest.main()
