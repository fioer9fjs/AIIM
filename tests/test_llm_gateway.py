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

    def test_last_model_trip_triggers_recovery_wait_when_attempted_any_is_true(self):
        now = [100.0]

        def fake_monotonic():
            return now[0]

        def fake_sleep(sec):
            now[0] += float(sec)

        models = ["model-a", "model-b"]
        calls = []

        def fake_generate_content(**kwargs):
            m = kwargs["model"]
            calls.append((m, now[0]))
            if m == "model-b":
                raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")
            resp = Mock()
            resp.text = '{"ok": true}'
            return resp

        fake_client = Mock()
        fake_client.models.generate_content.side_effect = fake_generate_content

        with patch("scripts.llm_gateway.time.monotonic", side_effect=fake_monotonic), \
             patch("scripts.llm_gateway.time.sleep", side_effect=fake_sleep), \
             patch("scripts.llm_gateway.random.uniform", return_value=0.5):
            # model-a opens at t=100 -> open_until = 160.0
            llm_gateway.record_model_failure(
                "model-a", "429 RESOURCE_EXHAUSTED", exhausted_retries=True
            )
            # Advance to t=150 so model-a has only 10s left while model-b is still closed
            now[0] = 150.0

            data, used_model, err = llm_gateway.generate_json_with_fallback(
                "last model trip prompt",
                models,
                "fake-api-key",
                client_factory=lambda _k: fake_client,
                has_genai=True,
                deadline_monotonic=300.0,
                allow_all_open_wait=True,
            )

        self.assertEqual(data, {"ok": True})
        self.assertEqual(used_model, "model-a")
        self.assertEqual(err, "")
        # model-b was attempted 3 times in pass 0 (attempted_any=True), then gateway waited for model-a
        called_models = [c[0] for c in calls]
        self.assertEqual(called_models, ["model-b", "model-b", "model-b", "model-a"])
        self.assertGreaterEqual(now[0], 160.5)

    def test_transient_503_single_jitter_retry_recovers_and_caps_at_two_attempts(self):
        # Subcase 1: Transient single 503 recovers on attempt 1 after 1 jitter sleep
        sleeps = []
        attempts = [0]

        def flaky_503(**kwargs):
            attempts[0] += 1
            if attempts[0] == 1:
                raise RuntimeError("503 Service Unavailable")
            resp = Mock()
            resp.text = '{"recovered": true}'
            return resp

        fake_client = Mock()
        fake_client.models.generate_content.side_effect = flaky_503

        with patch("scripts.llm_gateway.time.sleep", side_effect=sleeps.append):
            data, used_model, err = llm_gateway.generate_json_with_fallback(
                "flaky 503 prompt",
                ["model-a", "model-b"],
                "fake-api-key",
                client_factory=lambda _k: fake_client,
                has_genai=True,
                allow_all_open_wait=False,
            )

        self.assertEqual(data, {"recovered": True})
        self.assertEqual(used_model, "model-a")
        self.assertEqual(err, "")
        self.assertEqual(attempts[0], 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.0)
        self.assertLessEqual(sleeps[0], 1.5)

        # Subcase 2: Sustained 503 stops after attempt 1 (2 calls total) and falls back to model-b
        llm_gateway.reset_llm_model_health()
        sleeps.clear()
        called = []

        def persistent_503(**kwargs):
            m = kwargs["model"]
            called.append(m)
            if m == "model-a":
                raise RuntimeError("503 Service Unavailable")
            resp = Mock()
            resp.text = '{"fallback": true}'
            return resp

        fake_client2 = Mock()
        fake_client2.models.generate_content.side_effect = persistent_503

        with patch("scripts.llm_gateway.time.sleep", side_effect=sleeps.append):
            data2, used_model2, err2 = llm_gateway.generate_json_with_fallback(
                "persistent 503 prompt",
                ["model-a", "model-b"],
                "fake-api-key",
                client_factory=lambda _k: fake_client2,
                has_genai=True,
                allow_all_open_wait=False,
            )

        self.assertEqual(data2, {"fallback": True})
        self.assertEqual(used_model2, "model-b")
        self.assertEqual(err2, "")
        self.assertEqual(called, ["model-a", "model-a", "model-b"])
        self.assertEqual(len(sleeps), 1)

        # Subcase 3: Mid-retry circuit abort on attempt 1 stops 503 retry
        llm_gateway.reset_llm_model_health()
        abort_calls = [0]

        def abort_on_503(**kwargs):
            abort_calls[0] += 1
            # Another worker trips model-a's 503 breaker while attempt 0 is in flight
            llm_gateway.record_model_failure("model-a", "503 Service Unavailable")
            llm_gateway.record_model_failure("model-a", "503 Service Unavailable")
            raise RuntimeError("503 Service Unavailable")

        fake_client3 = Mock()
        fake_client3.models.generate_content.side_effect = abort_on_503

        with patch("scripts.llm_gateway.time.sleep"):
            data3, used_model3, _err3 = llm_gateway.generate_json_with_fallback(
                "abort 503 prompt",
                ["model-a"],
                "fake-api-key",
                client_factory=lambda _k: fake_client3,
                has_genai=True,
                allow_all_open_wait=False,
            )

        self.assertIsNone(data3)
        self.assertEqual(used_model3, "")
        self.assertEqual(abort_calls[0], 1)

    def test_consecutive_5xx_resets_after_breaker_window_expiry(self):
        now = [100.0]

        with patch("scripts.llm_gateway.time.monotonic", side_effect=lambda: now[0]):
            # Two consecutive 503s trip the breaker (trips=1, open_until=160.0)
            llm_gateway.record_model_failure("model-5xx", "503 Service Unavailable")
            llm_gateway.record_model_failure("model-5xx", "504 DEADLINE_EXCEEDED")

            is_open, rem = llm_gateway.is_model_circuit_open("model-5xx", count_skip=False)
            self.assertTrue(is_open)
            self.assertAlmostEqual(rem, 60.0, places=1)
            with llm_gateway.LLM_RATE_LIMIT_LOCK:
                self.assertEqual(llm_gateway.LLM_MODEL_BREAKER["model-5xx"]["trips"], 1)

            # Advance past breaker expiry (half-open probe)
            now[0] = 161.0
            llm_gateway.record_model_failure("model-5xx", "503 Service Unavailable")

            # Single half-open probe failure must reset consecutive_5xx=1 and NOT double-escalate
            is_open_after_one, _ = llm_gateway.is_model_circuit_open("model-5xx", count_skip=False)
            self.assertFalse(is_open_after_one)
            with llm_gateway.LLM_RATE_LIMIT_LOCK:
                b = dict(llm_gateway.LLM_MODEL_BREAKER["model-5xx"])
            self.assertEqual(b["consecutive_5xx"], 1)
            self.assertEqual(b["trips"], 1)

            # A second consecutive 5xx after expiry re-trips and escalates to trips=2 (120s)
            now[0] = 162.0
            llm_gateway.record_model_failure("model-5xx", "503 Service Unavailable")
            is_open_after_two, rem2 = llm_gateway.is_model_circuit_open("model-5xx", count_skip=False)
            self.assertTrue(is_open_after_two)
            self.assertAlmostEqual(rem2, 120.0, places=1)
            with llm_gateway.LLM_RATE_LIMIT_LOCK:
                self.assertEqual(llm_gateway.LLM_MODEL_BREAKER["model-5xx"]["trips"], 2)


if __name__ == "__main__":
    unittest.main()
