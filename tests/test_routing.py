import json
import os
import unittest
from unittest.mock import patch

import httpx

from agentos.model_providers import MOCK_MODELS, Model, ProviderError, estimate_cost, get_models, invoke
from agentos.routing import choose_model, task_features, task_reward


class RoutingTests(unittest.TestCase):
    def test_static_and_rule_policies(self):
        small, large = MOCK_MODELS
        simple = task_features("short")
        complex_task = task_features("short", complexity=0.9)
        self.assertEqual(choose_model(MOCK_MODELS, "cheapest", complex_task, []), small)
        self.assertEqual(choose_model(MOCK_MODELS, "strongest", simple, []), large)
        self.assertEqual(choose_model(MOCK_MODELS, "rules", simple, []), small)
        self.assertEqual(choose_model(MOCK_MODELS, "rules", complex_task, []), large)
        self.assertEqual(choose_model([small], "rules", complex_task, []), small)

    def test_adaptive_uses_context_and_observed_reward(self):
        small, large = MOCK_MODELS
        simple = [1.0, -1.0]
        complex_task = [1.0, 1.0]
        history = [
            {"model_id": model.id, "features": context, "reward": score}
            for _ in range(15)
            for model, context, score in [
                (small, simple, 1.0),
                (large, simple, 0.2),
                (small, complex_task, 0.2),
                (large, complex_task, 1.0),
            ]
        ]
        history += [{"model_id": small.id, "features": [float("nan"), 0], "reward": 8}]
        self.assertEqual(choose_model(MOCK_MODELS, "adaptive", simple, history), small)
        self.assertEqual(choose_model(MOCK_MODELS, "adaptive", complex_task, history), large)
        self.assertEqual(choose_model([small], "adaptive", complex_task, history), small)

    def test_invalid_policy_or_context_is_rejected(self):
        with self.assertRaises(ValueError):
            choose_model([], "rules", [], [])
        with self.assertRaises(ValueError):
            choose_model(MOCK_MODELS, "random", [], [])
        with self.assertRaises(ValueError):
            choose_model(MOCK_MODELS, "adaptive", [float("inf")], [])

    def test_reward_penalizes_cost_and_failures(self):
        self.assertGreater(task_reward(1, 100, 1), task_reward(1, 200, 1))
        self.assertGreater(task_reward(1, 100, 1), task_reward(1, 100, 1, failed=True))


class ModelAdapterTests(unittest.TestCase):
    def test_mock_limits_are_applied_and_covered_by_reservation(self):
        prompt = "résumé café morning night"
        for model in MOCK_MODELS:
            result = invoke(model, prompt, 2, 1)
            self.assertEqual(invoke(model, prompt, 2, 1), result)
            self.assertLessEqual(result.output_tokens, 2)
            self.assertLessEqual(result.cost_micros, estimate_cost(model, prompt, 2))
            with self.assertRaises(ProviderError) as caught:
                invoke(model, prompt, 2, 0.001)
            self.assertTrue(caught.exception.retryable)
            self.assertFalse(caught.exception.ambiguous)
            self.assertEqual(caught.exception.cost_micros, 0)

    def test_live_models_require_explicit_configuration_and_prices(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "example-token"}, clear=True):
            self.assertEqual(list(get_models()), ["mock-small", "mock-large"])
        with patch.dict(os.environ, {"AGENTOS_OPENAI_MODEL": "example-model", "OPENAI_API_KEY": "example-token"}, clear=True):
            with self.assertRaisesRegex(ValueError, "integer token prices"):
                get_models()

    def _mock_http(self, handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return patch("agentos.model_providers.httpx.Client", return_value=client)

    def test_openai_request_and_actual_count(self):
        def respond(request):
            self.assertEqual(str(request.url), "https://api.openai.com/v1/responses")
            self.assertEqual(request.headers["Authorization"], "Bearer example-token")
            body = json.loads(request.content)
            self.assertEqual(body["max_output_tokens"], 128)
            self.assertFalse(body["store"])
            return httpx.Response(200, json={
                "status": "completed",
                "usage": {"input_tokens": 9, "output_tokens": 6},
                "output": [{
                    "type": "message",
                    "content": [{"type": "output_text", "text": "ok"}],
                }],
            })

        model = Model("openai", "openai", 1_000_000, 2_000_000, 1, 0.95, "example-model")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "example-token"}, clear=True), self._mock_http(respond) as client:
            result = invoke(model, "sample", 128, 2)
            self.assertFalse(client.call_args.kwargs["follow_redirects"])
            self.assertFalse(client.call_args.kwargs["trust_env"])
        self.assertEqual((result.text, result.cost_micros), ("ok", 21))

    def test_gemini_counts_reasoning_without_returning_it(self):
        def respond(request):
            self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
            self.assertEqual(request.headers["x-goog-api-key"], "example-token")
            return httpx.Response(200, json={
                "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 27},
                "candidates": [{
                    "finishReason": "STOP",
                    "content": {"parts": [{"text": "hidden", "thought": True}, {"text": "ok"}]},
                }],
            })

        model = Model("gemini", "gemini", 1_000_000, 2_000_000, 1, 0.9, "example-model", 64)
        with patch.dict(os.environ, {"GEMINI_API_KEY": "example-token"}, clear=True), self._mock_http(respond):
            result = invoke(model, "sample", 128, 2)
        self.assertEqual((result.text, result.output_tokens, result.cost_micros), ("ok", 17, 44))

    def test_interrupted_request_is_ambiguous_and_billable_incomplete_text_is_metered(self):
        model = Model("openai", "openai", 1_000_000, 2_000_000, 1, 0.95, "example-model")

        def read_timeout(request):
            raise httpx.ReadTimeout("sensitive example", request=request)

        def incomplete(request):
            return httpx.Response(200, json={
                "status": "incomplete",
                "usage": {"input_tokens": 10, "output_tokens": 10},
                "output": [],
            })

        with patch.dict(os.environ, {"OPENAI_API_KEY": "example-token"}, clear=True):
            with self._mock_http(read_timeout), self.assertRaises(ProviderError) as timed_out:
                invoke(model, "sample", 128, 2)
            with self._mock_http(incomplete), self.assertRaises(ProviderError) as no_text:
                invoke(model, "sample", 128, 2)
        self.assertTrue(timed_out.exception.ambiguous)
        self.assertTrue(timed_out.exception.retryable)
        self.assertIsNone(timed_out.exception.cost_micros)
        self.assertNotIn("sensitive example", str(timed_out.exception))
        self.assertFalse(no_text.exception.ambiguous)
        self.assertEqual(no_text.exception.cost_micros, 30)
