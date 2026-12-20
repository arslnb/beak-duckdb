import io
import json
import os
import threading
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from urllib.error import HTTPError

from beak.jev import ENDPOINT, MODEL, JevClient, JevError, price_per_million

QUESTIONS = {"measure": ("What aggregate?", {"count": "Row count", "sum": "Total"})}


class JevTests(unittest.TestCase):
    def setUp(self):
        self.client = JevClient(api_key="test-token")
        self.answer = {
            "type": "choice",
            "choice": "count",
            "confidence": 0.98,
            "probabilities": {"count": 0.98, "sum": 0.02},
        }
        self.response = {
            "model": MODEL,
            "usage": {"input_tokens": 250, "output_tokens": 15},
            "answers": {"measure": self.answer},
        }

    def respond(self, **overrides):
        body = json.dumps(self.response | overrides).encode()
        with patch.object(self.client._opener, "open", return_value=io.BytesIO(body)) as send:
            self.client.decide("How many records?", QUESTIONS)
            return send.call_args.args[0]

    def test_tls_reuse_is_per_worker_and_does_not_merge_metering(self):
        with (
            patch("beak.jev._worker", threading.local()),
            patch("beak.jev.getproxies", return_value={}),
            patch("beak.jev.HTTPSConnection") as tls,
        ):
            conn = tls.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = json.dumps(self.response).encode()
            for _ in range(2):
                client = JevClient(api_key="test")
                client.decide("Count?", QUESTIONS)
                self.assertEqual(client.usage["calls"], 1)
            self.assertEqual(tls.call_count, 1)
            response.status = 302
            with self.assertRaisesRegex(JevError, "302"):
                client.decide("Count?", QUESTIONS)
            self.assertEqual(conn.request.call_count, 3)
            conn.close.assert_called_once()

    def test_batch_and_cumulative_usage(self):
        self.response["answers"]["another"] = self.answer
        with patch.dict(QUESTIONS, another=QUESTIONS["measure"]):
            req = self.respond()
            self.assertEqual(req.full_url, ENDPOINT)
            self.assertEqual(req.get_header("Authorization"), "Bearer test-token")
            self.assertNotIn("test-token", str(req.data))
            body = json.loads(req.data)
            self.assertEqual(body["model"], "jev-1.16.0")
            self.assertEqual(body["questions"].keys(), QUESTIONS.keys())
            first = self.client.usage
            self.respond()
            self.assertEqual(first["calls"], 1)
            self.assertEqual(self.client.usage["calls"], 2)
            self.assertEqual(self.client.usage["input_tokens"], 500)
            self.assertEqual(self.client.usage["output_tokens"], 30)
            self.assertAlmostEqual(self.client.usage["cost_usd"], first["cost_usd"] * 2)

    def test_pricing_boundary(self):
        switch = datetime(2027, 1, 1, tzinfo=UTC)
        self.assertEqual(price_per_million(switch - timedelta(seconds=1)), 0.021)
        self.assertEqual(price_per_million(switch), 0.042)

    def test_fail_closed(self):
        for invalid in [
            {"model": "other"},
            {"usage": {}},
            {"usage": {"input_tokens": -1, "output_tokens": 1}},
            {"answers": {}},
            *[
                {"answers": {"measure": self.answer | parts}}
                for parts in (
                    {"choice": "invalid"},
                    {"choice": "sum"},
                    {"confidence": float("nan")},
                    {"probabilities": {"count": 1}},
                    {"probabilities": {"count": 1, "sum": 1}},
                )
            ],
        ]:
            with self.subTest(invalid=invalid), self.assertRaises(JevError):
                self.respond(**invalid)

    def test_no_key_or_api_errors(self):
        with self.assertRaisesRegex(JevError, "TYPESAFE_API_KEY"):
            JevClient(api_key="").decide("test", QUESTIONS)
        for error in [TimeoutError("test-token"), HTTPError(ENDPOINT, 401, "test-token", {}, None)]:
            with (
                patch.object(self.client._opener, "open", side_effect=error) as send,
                self.assertRaises(JevError) as cm,
            ):
                self.client.decide("test", QUESTIONS)
            self.assertNotIn("test-token", str(cm.exception))
            send.assert_called_once()
            self.assertEqual(self.client.usage["calls"], 0)

    def test_billing_errors_are_sanitized_and_never_retried(self):
        error = HTTPError(ENDPOINT, 402, "test-token", {"Retry-After": "1"}, None)
        with (
            patch.object(self.client._opener, "open", side_effect=error) as send,
            patch("beak.jev.sleep") as wait,
            self.assertRaisesRegex(JevError, "payment .*402") as failure,
        ):
            self.client.decide("test", QUESTIONS)
        self.assertNotIn("test-token", str(failure.exception))
        send.assert_called_once()
        wait.assert_not_called()

    def test_capacity_retry(self):
        busy = HTTPError(ENDPOINT, 529, "Busy", {"Retry-After": "2"}, None)
        body = io.BytesIO(json.dumps(self.response).encode())
        with (
            patch.object(self.client._opener, "open", side_effect=[busy, body]) as send,
            patch("beak.jev.sleep") as wait,
        ):
            self.client.decide("test", QUESTIONS)
        wait.assert_called_once_with(2)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.client.usage["calls"], 1)

    def test_explicit_credentials_take_priority(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(JevClient().configured)
            os.environ["TYPESAFE_API_KEY"] = "from-environment"
            self.assertTrue(JevClient().configured)
            self.assertFalse(JevClient(api_key="").configured)
