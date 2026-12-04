import threading
import unittest
from unittest.mock import Mock, patch

import scripts.llm_gateway as llm_gateway


class TestLLMGateway(unittest.TestCase):
    def setUp(self):
        llm_gateway.reset_llm_model_health()

    def tearDown(self):
        llm_gateway.reset_llm_model_health()

    def test_concurrent_429_double_trip_guard_and_bounded_cooldown(self):
        barrier = threading.Barrier(4)

        def worker():
            barrier.wait()
            llm_gateway.record_model_failure(
                "gemma-4-26b-a4b-it",
                "429 RESOURCE_EXHAUSTED: retry in 5s",
                exhausted_retries=True,
            )

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        with llm_gateway.LLM_RATE_LIMIT_LOCK:
            breaker = llm_gateway.LLM_MODEL_BREAKER["gemma-4-26b-a4b-it"]
            stats = llm_gateway.LLM_MODEL_STATS["gemma-4-26b-a4b-it"]
            # Even with 4 concurrent failures, the circuit was tripped only once
            # instead of extending/counting 4 separate trips.
            self.assertEqual(breaker["trips"], 1)
            self.assertEqual(breaker["reason"], "429_quota")
            self.assertGreater(breaker["open_until"], 0.0)
            self.assertEqual(stats["err_429"], 4)

    def test_mid_retry_circuit_abort_stops_remaining_attempts(self):
        call_count = 0

        class FakeModels:
            def generate_content(self, **kwargs):
                nonlocal call_count
                call_count += 1
                # Simulate another worker opening this model's breaker while
                # this attempt was in flight / before attempt 1.
                llm_gateway.record_model_failure(
                    "gemma-4-26b-a4b-it",
                    "429 RESOURCE_EXHAUSTED",
                    exhausted_retries=True,
                )
                raise RuntimeError("429 RESOURCE_EXHAUSTED")

        fake_client = Mock()
        fake_client.models = FakeModels()

        with patch("scripts.llm_gateway.time.sleep"):
            data, used_model, err = llm_gateway.generate_json_with_fallback(
                "test prompt",
                ["gemma-4-26b-a4b-it"],
                "fake-api-key",
                client_factory=lambda _k: fake_client,
                has_genai=True,
                allow_all_open_wait=False,
            )

        self.assertIsNone(data)
        self.assertEqual(used_model, "")
        self.assertIn("429 resource_exhausted", err.lower())
        self.assertTrue(
            llm_gateway.is_model_circuit_open("gemma-4-26b-a4b-it", count_skip=False)[0]
        )
        # Must abort after attempt 0 instead of retrying attempts 1 and 2.
        self.assertEqual(call_count, 1)

    def test_all_models_open_wait_recovers_within_deadline(self):
        now = [100.0]

        def fake_monotonic():
            return now[0]

        def fake_sleep(sec):
            now[0] += float(sec)

        models = ["gemma-4-26b-a4b-it", "gemini-3.6-flash"]
        with patch("scripts.llm_gateway.time.monotonic", side_effect=fake_monotonic), \
             patch("scripts.llm_gateway.time.sleep", side_effect=fake_sleep):
            for m in models:
                llm_gateway.record_model_failure(
                    m,
                    "429 RESOURCE_EXHAUSTED: retry in 4s",
                    exhausted_retries=True,
                )

            response = Mock()
            response.text = '{"ok": true}'
            fake_client = Mock()
            fake_client.models.generate_content.return_value = response

            data, used_model, err = llm_gateway.generate_json_with_fallback(
                "recover prompt",
                models,
                "fake-api-key",
                client_factory=lambda _k: fake_client,
                has_genai=True,
                deadline_monotonic=now[0] + 120.0,
                allow_all_open_wait=True,
            )

        self.assertEqual(data, {"ok": True})
        self.assertIn(used_model, models)
        self.assertEqual(err, "")
        self.assertGreaterEqual(now[0], 160.5)

    def test_all_models_open_noop_sleep_does_not_spin(self):
        with patch("scripts.llm_gateway.time.monotonic", return_value=100.0), \
             patch("scripts.llm_gateway.time.sleep") as mock_sleep:
            llm_gateway.record_model_failure(
                "gemma-4-26b-a4b-it",
                "429 RESOURCE_EXHAUSTED",
                exhausted_retries=True,
            )
            llm_gateway.record_model_failure(
                "gemini-3.6-flash",
                "429 RESOURCE_EXHAUSTED",
                exhausted_retries=True,
            )

            fake_client = Mock()
            data, used_model, _err = llm_gateway.generate_json_with_fallback(
                "noop sleep prompt",
                ["gemma-4-26b-a4b-it", "gemini-3.6-flash"],
                "fake-api-key",
                client_factory=lambda _k: fake_client,
                has_genai=True,
                allow_all_open_wait=True,
            )

        self.assertIsNone(data)
        self.assertEqual(used_model, "")
        # Should sleep once for recovery window, detect clock did not advance, and exit cleanly.
        self.assertEqual(mock_sleep.call_count, 1)
        fake_client.models.generate_content.assert_not_called()

    def test_deadline_and_permanent_404_excluded_from_recoverable_wait(self):
        with patch("scripts.llm_gateway.time.monotonic", return_value=200.0):
            llm_gateway.record_model_failure("bad-model-404", "404 NOT_FOUND")
            llm_gateway.record_model_failure(
                "rate-limited-model",
                "429 RESOURCE_EXHAUSTED",
                exhausted_retries=True,
            )

            # Only permanent model -> no wait
            self.assertIsNone(llm_gateway.get_soonest_recoverable_wait(["bad-model-404"]))
            # Mixed list -> waits only for recoverable model (excluding permanent 404)
            wait_sec = llm_gateway.get_soonest_recoverable_wait(
                ["bad-model-404", "rate-limited-model"],
                deadline_monotonic=300.0,
            )
            self.assertIsNotNone(wait_sec)
            self.assertAlmostEqual(wait_sec, 60.5, places=1)
            # Insufficient deadline budget -> returns None instead of blocking past deadline
            self.assertIsNone(
                llm_gateway.get_soonest_recoverable_wait(
                    ["rate-limited-model"],
                    deadline_monotonic=240.0,
                )
            )

    def test_adaptive_rpm_pacing_escalates_on_429_and_decays_on_success(self):
        baseline = llm_gateway.BASE_MIN_REQUEST_INTERVAL_SEC
        self.assertAlmostEqual(llm_gateway.ADAPTIVE_MIN_INTERVAL_SEC, baseline)

        llm_gateway.record_model_failure(
            "gemma-4-26b-a4b-it",
            "429 RESOURCE_EXHAUSTED",
            exhausted_retries=True,
        )
        escalated = llm_gateway.ADAPTIVE_MIN_INTERVAL_SEC
        self.assertGreater(escalated, baseline)

        for _ in range(10):
            llm_gateway.record_model_success("gemma-4-26b-a4b-it")
        recovered = llm_gateway.ADAPTIVE_MIN_INTERVAL_SEC
        self.assertLess(recovered, escalated)
        self.assertGreaterEqual(recovered, baseline)


if __name__ == "__main__":
    unittest.main()
