import math
import os
import threading
import time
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


class TestDecisionGatewayAndEmbeddings(unittest.TestCase):
    def setUp(self):
        llm_gateway.reset_llm_model_health()

    def tearDown(self):
        llm_gateway.reset_llm_model_health()

    def test_required_public_constants(self):
        self.assertEqual(
            llm_gateway.DECISION_API_URL,
            "https://generativelanguage.googleapis.com/v1beta/decisions",
        )
        self.assertEqual(llm_gateway.DEFAULT_DECISION_MODEL, "gemini-decision-2")
        self.assertEqual(
            llm_gateway.PREFERRED_DECISION_MODELS,
            ("gemini-decision-2", "gemini-decision-1"),
        )
        self.assertEqual(llm_gateway.DEFAULT_DECISION_TPM_LIMIT, 42_000)
        self.assertEqual(llm_gateway.DEFAULT_EMBEDDING_MODEL, "gemini-embedding-001")
        self.assertEqual(llm_gateway.DEFAULT_EMBEDDING_DIM, 256)
        self.assertEqual(llm_gateway.DEFAULT_EMBEDDING_TPM_LIMIT, 28_000)

    def test_feature_flags_parse_env_case_insensitive_and_stripped(self):
        for fn, env_name in (
            (llm_gateway.is_decision_api_enabled, "USE_DECISION_API"),
            (llm_gateway.is_semantic_embeddings_enabled, "USE_SEMANTIC_EMBEDDINGS"),
            (llm_gateway.is_pre_stage3_dedup_enabled, "USE_PRE_STAGE3_DEDUP"),
        ):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop(env_name, None)
                self.assertTrue(fn())
            for truthy in ("true", "TRUE", " 1 ", "yes", "on", ""):
                with patch.dict(os.environ, {env_name: truthy}, clear=False):
                    self.assertTrue(fn(), msg=f"{env_name}={truthy!r} should be True")
            for falsy in ("0", "false", "FALSE", " no ", "OFF", "  False  "):
                with patch.dict(os.environ, {env_name: falsy}, clear=False):
                    self.assertFalse(fn(), msg=f"{env_name}={falsy!r} should be False")

    def test_parse_noul_answer_valid_clamped_and_malformed(self):
        live_answers = {
            "q_name": {"type": "noul", "noul": 0.9859, "confidence": 0.9859},
            "over_bounds": {"type": "noul", "noul": 1.45, "confidence": -0.2},
            "missing_conf": {"type": "noul", "noul": 0.72},
            "nan_prob": {"type": "noul", "noul": float("nan"), "confidence": 0.9},
            "bool_prob": {"type": "noul", "noul": True, "confidence": 0.9},
            "bad_entry": "not-a-dict",
        }
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "q_name"), (0.9859, 0.9859))
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "over_bounds"), (1.0, 0.0))
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "missing_conf"), (0.72, 0.0))
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "nan_prob", default=0.25), (0.25, 0.0))
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "bool_prob", default=0.3), (0.3, 0.0))
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "bad_entry", default=0.4), (0.4, 0.0))
        self.assertEqual(llm_gateway.parse_noul_answer(live_answers, "missing_key", default=0.5), (0.5, 0.0))
        self.assertEqual(llm_gateway.parse_noul_answer(None, "q_name", default=0.1), (0.1, 0.0))

    def test_parse_choice_answer_direct_probability_fallback_and_malformed(self):
        allowed = ["critical", "high", "medium", "low"]
        live_answers = {
            "sev": {
                "type": "choice",
                "choice": "high",
                "confidence": 0.9352,
                "probabilities": {"high": 0.9352, "medium": 0.0648},
            },
            "fallback_probs": {
                "type": "choice",
                "choice": "extreme",
                "confidence": 0.88,
                "probabilities": {"extreme": 0.70, "medium": 0.21, "low": 0.09},
            },
            "clamped_conf": {
                "type": "choice",
                "choice": "low",
                "confidence": 1.9,
            },
            "conf_from_probs": {
                "type": "choice",
                "choice": "critical",
                "probabilities": {"critical": 0.81},
            },
            "no_allowed_match": {
                "type": "choice",
                "choice": "invalid",
                "probabilities": {"invalid": 0.95, "other": 0.05},
            },
        }
        self.assertEqual(
            llm_gateway.parse_choice_answer(live_answers, "sev", allowed, default="medium"),
            ("high", 0.9352),
        )
        self.assertEqual(
            llm_gateway.parse_choice_answer(live_answers, "fallback_probs", allowed, default="low"),
            ("medium", 0.21),
        )
        self.assertEqual(
            llm_gateway.parse_choice_answer(live_answers, "clamped_conf", allowed),
            ("low", 1.0),
        )
        self.assertEqual(
            llm_gateway.parse_choice_answer(live_answers, "conf_from_probs", allowed),
            ("critical", 0.81),
        )
        self.assertEqual(
            llm_gateway.parse_choice_answer(live_answers, "no_allowed_match", allowed, default="medium"),
            ("medium", 0.0),
        )
        self.assertEqual(
            llm_gateway.parse_choice_answer(None, "sev", allowed, default="low"),
            ("low", 0.0),
        )
        self.assertEqual(
            llm_gateway.parse_choice_answer(live_answers, "sev", [], default="low"),
            ("low", 0.0),
        )

    def test_call_decision_model_validation_and_feature_flag(self):
        questions = {"is_inc": {"type": "noul", "instructions": "Is this an incident?"}}
        with patch("scripts.llm_gateway.requests.post") as mock_post:
            with patch.dict(os.environ, {"USE_DECISION_API": "false"}, clear=False):
                ans, model, err = llm_gateway.call_decision_model("text", questions, "fake-key")
                self.assertIsNone(ans)
                self.assertEqual(model, "")
                self.assertIn("disabled", err.lower())

            ans, model, err = llm_gateway.call_decision_model("text", questions, "")
            self.assertIsNone(ans)
            self.assertIn("missing", err.lower())

            ans, model, err = llm_gateway.call_decision_model("   ", questions, "fake-key")
            self.assertIsNone(ans)
            self.assertIn("input_text", err.lower())

            ans, model, err = llm_gateway.call_decision_model("text", {}, "fake-key")
            self.assertIsNone(ans)
            self.assertIn("questions", err.lower())

            mock_post.assert_not_called()

    def test_call_decision_model_happy_path_headers_tls_reconcile_and_telemetry(self):
        questions = {
            "q_name": {"type": "noul", "instructions": "Binary check"},
            "sev": {"type": "choice", "choices": ["high", "low"], "instructions": "Severity"},
        }
        payload = {
            "answers": {
                "q_name": {"type": "noul", "noul": 0.9859, "confidence": 0.9859},
                "sev": {
                    "type": "choice",
                    "choice": "high",
                    "confidence": 0.9352,
                    "probabilities": {"high": 0.9352, "low": 0.0648},
                },
            },
            "usage": {"total_input_tokens": 250, "total_output_tokens": 0},
        }
        mock_resp = Mock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = payload

        with patch("scripts.llm_gateway.time.monotonic", return_value=100.0), \
             patch("scripts.llm_gateway.requests.post", return_value=mock_resp) as mock_post:
            answers, used_model, err = llm_gateway.call_decision_model(
                "Autonomous trading model malfunction caused market halt.",
                questions,
                "AIzaSyTestSecretKey1234567890",
                timeout_sec=10.0,
                deadline_monotonic=104.0,
            )

        self.assertEqual(answers, payload["answers"])
        self.assertEqual(used_model, "gemini-decision-2")
        self.assertEqual(err, "")

        mock_post.assert_called_once()
        args, kwargs = mock_post.call_args
        self.assertEqual(args[0], llm_gateway.DECISION_API_URL)
        self.assertEqual(
            kwargs["headers"],
            {
                "x-goog-api-key": "AIzaSyTestSecretKey1234567890",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(kwargs["json"]["model"], "gemini-decision-2")
        self.assertEqual(kwargs["json"]["questions"], questions)
        self.assertTrue(kwargs["verify"])
        self.assertFalse(kwargs["allow_redirects"])
        # Bounded timeout must respect remaining deadline (4.0s < 10.0s)
        self.assertAlmostEqual(kwargs["timeout"], 4.0, places=2)

        # Reconciled TPM entry matches usage.total_input_tokens = 250
        with llm_gateway.LLM_RATE_LIMIT_LOCK:
            window = list(llm_gateway.LLM_TPM_WINDOWS["gemini-decision-2"])
        self.assertEqual(len(window), 1)
        self.assertEqual(window[0][1], 250)

        telemetry = llm_gateway.format_llm_model_telemetry()
        self.assertIn("gemini-decision-2(ok=1,429=0,5xx=0,skip=0)", telemetry)

    def test_call_decision_model_rejects_redirect_and_scrubs_api_key(self):
        secret_key = "AIzaSyVerySecretLeakTest999999"
        redirect_resp = Mock()
        redirect_resp.status_code = 302
        redirect_resp.is_redirect = True
        redirect_resp.headers = {"Location": "https://evil.example/steal"}

        with patch("scripts.llm_gateway.requests.post", return_value=redirect_resp) as mock_post:
            answers, used_model, err = llm_gateway.call_decision_model(
                "Some incident text",
                {"q": {"type": "noul", "instructions": "Check"}},
                secret_key,
                allow_all_open_wait=False,
            )

        self.assertIsNone(answers)
        self.assertEqual(used_model, "")
        self.assertIn("redirect", err.lower())
        self.assertNotIn(secret_key, err)
        self.assertEqual(mock_post.call_count, 1)

        # Verify exception / HTTP error body containing API key is also scrubbed
        err_resp = Mock()
        err_resp.status_code = 400
        err_resp.text = f"Bad request with x-goog-api-key: {secret_key} token=topsecret"
        with patch("scripts.llm_gateway.requests.post", return_value=err_resp):
            answers2, used_model2, err2 = llm_gateway.call_decision_model(
                "Some incident text",
                {"q": {"type": "noul", "instructions": "Check"}},
                secret_key,
                allow_all_open_wait=False,
            )
        self.assertIsNone(answers2)
        self.assertEqual(used_model2, "")
        self.assertNotIn(secret_key, err2)
        self.assertNotIn("topsecret", err2)
        self.assertIn("[REDACTED", err2)

    def test_call_decision_model_503_single_jitter_retry_and_cap(self):
        questions = {"q": {"type": "noul", "instructions": "Check"}}
        sleeps = []
        calls = [0]

        def flaky_post(*args, **kwargs):
            calls[0] += 1
            resp = Mock()
            if calls[0] == 1:
                resp.status_code = 503
                resp.text = "Service Unavailable"
            else:
                resp.status_code = 200
                resp.json.return_value = {
                    "answers": {"q": {"type": "noul", "noul": 0.9, "confidence": 0.9}},
                    "usage": {"total_input_tokens": 120},
                }
            return resp

        with patch("scripts.llm_gateway.requests.post", side_effect=flaky_post), \
             patch("scripts.llm_gateway.time.sleep", side_effect=sleeps.append):
            answers, used_model, err = llm_gateway.call_decision_model(
                "Incident text",
                questions,
                "fake-key",
                allow_all_open_wait=False,
            )

        self.assertEqual(answers, {"q": {"type": "noul", "noul": 0.9, "confidence": 0.9}})
        self.assertEqual(used_model, "gemini-decision-2")
        self.assertEqual(err, "")
        self.assertEqual(calls[0], 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.0)
        self.assertLessEqual(sleeps[0], 1.5)

        # Sustained 504 on single pinned model caps at 2 attempts (1 retry) and records 5xx failure
        llm_gateway.reset_llm_model_health()
        sleeps.clear()
        resp_504 = Mock()
        resp_504.status_code = 504
        resp_504.text = "Gateway Timeout"
        with patch("scripts.llm_gateway.requests.post", return_value=resp_504) as mock_post, \
             patch("scripts.llm_gateway.time.sleep", side_effect=sleeps.append):
            ans2, m2, err2 = llm_gateway.call_decision_model(
                "Incident text",
                questions,
                "fake-key",
                model="gemini-decision-2",
                allow_all_open_wait=False,
            )

        self.assertIsNone(ans2)
        self.assertEqual(m2, "")
        self.assertIn("504", err2)
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(len(sleeps), 1)

    def test_call_decision_model_429_circuit_breaker_mid_retry_abort_and_recovery(self):
        questions = {"q": {"type": "noul", "instructions": "Check"}}
        call_count = [0]

        def mid_retry_trip(*args, **kwargs):
            call_count[0] += 1
            # Another thread trips breaker while attempt 0 is in flight
            llm_gateway.record_model_failure(
                "gemini-decision-2",
                "429 RESOURCE_EXHAUSTED",
                exhausted_retries=True,
            )
            resp = Mock()
            resp.status_code = 429
            resp.text = "RESOURCE_EXHAUSTED"
            return resp

        with patch("scripts.llm_gateway.requests.post", side_effect=mid_retry_trip), \
             patch("scripts.llm_gateway.time.sleep"):
            ans, m, err = llm_gateway.call_decision_model(
                "Incident text",
                questions,
                "fake-key",
                model="gemini-decision-2",
                allow_all_open_wait=False,
            )

        self.assertIsNone(ans)
        self.assertEqual(m, "")
        self.assertIn("429", err)
        # Aborts after attempt 0 because breaker opened mid-retry
        self.assertEqual(call_count[0], 1)

        # Recovery wait with advancing monotonic clock (both decision models open -> waits and recovers)
        llm_gateway.reset_llm_model_health()
        now = [100.0]

        def fake_monotonic():
            return now[0]

        def fake_sleep(sec):
            now[0] += float(sec)

        ok_resp = Mock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "answers": {"q": {"type": "noul", "noul": 0.85, "confidence": 0.85}},
            "usage": {"total_input_tokens": 110},
        }

        with patch("scripts.llm_gateway.time.monotonic", side_effect=fake_monotonic), \
             patch("scripts.llm_gateway.time.sleep", side_effect=fake_sleep), \
             patch("scripts.llm_gateway.requests.post", return_value=ok_resp):
            llm_gateway.record_model_failure(
                "gemini-decision-2",
                "429 RESOURCE_EXHAUSTED",
                exhausted_retries=True,
            )
            llm_gateway.record_model_failure(
                "gemini-decision-1",
                "429 RESOURCE_EXHAUSTED",
                exhausted_retries=True,
            )
            ans2, m2, err2 = llm_gateway.call_decision_model(
                "Incident text",
                questions,
                "fake-key",
                deadline_monotonic=now[0] + 120.0,
                allow_all_open_wait=True,
            )

        self.assertEqual(ans2, {"q": {"type": "noul", "noul": 0.85, "confidence": 0.85}})
        self.assertEqual(m2, "gemini-decision-2")
        self.assertEqual(err2, "")
        self.assertGreaterEqual(now[0], 160.5)

    def test_call_decision_model_tpm_sliding_window_wait_deadline_abort_and_reset(self):
        questions = {"q": {"type": "noul", "instructions": "Check incident"}}
        now = [100.0]
        sleeps = []

        def fake_monotonic():
            return now[0]

        def fake_sleep(sec):
            sleeps.append(float(sec))
            now[0] += float(sec)

        ok_resp = Mock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "answers": {"q": {"type": "noul", "noul": 0.9, "confidence": 0.9}},
            "usage": {"total_input_tokens": 300},
        }

        # Limit = 350 TPM; first call reconciles to 300 tokens -> second call on pinned model (est 100) must wait ~60s
        with patch.dict(os.environ, {"DECISION_TPM_LIMIT": "350"}, clear=False), \
             patch("scripts.llm_gateway.time.monotonic", side_effect=fake_monotonic), \
             patch("scripts.llm_gateway.time.sleep", side_effect=fake_sleep), \
             patch("scripts.llm_gateway.requests.post", return_value=ok_resp) as mock_post:
            ans1, m1, err1 = llm_gateway.call_decision_model(
                "Incident one", questions, "fake-key", model="gemini-decision-2", deadline_monotonic=300.0
            )
            self.assertIsNotNone(ans1)
            self.assertEqual(m1, "gemini-decision-2")
            self.assertEqual(err1, "")
            self.assertEqual(len(sleeps), 0)

            # Tight deadline (only 10s left) on pinned model must abort cleanly WITHOUT sleeping
            ans_abort, _, err_abort = llm_gateway.call_decision_model(
                "Incident two", questions, "fake-key", model="gemini-decision-2", deadline_monotonic=now[0] + 10.0
            )
            self.assertIsNone(ans_abort)
            self.assertIn("deadline", err_abort.lower())
            self.assertEqual(len(sleeps), 0)
            self.assertEqual(mock_post.call_count, 1)

            # Generous deadline waits until 60s window clears and succeeds
            ans2, _, err2 = llm_gateway.call_decision_model(
                "Incident three", questions, "fake-key", model="gemini-decision-2", deadline_monotonic=now[0] + 120.0
            )
            self.assertIsNotNone(ans2)
            self.assertEqual(err2, "")
            self.assertEqual(len(sleeps), 1)
            self.assertGreaterEqual(sleeps[0], 60.0)
            self.assertEqual(mock_post.call_count, 2)

        # reset_llm_model_health clears TPM windows
        llm_gateway.reset_llm_model_health()
        with llm_gateway.LLM_RATE_LIMIT_LOCK:
            self.assertEqual(len(llm_gateway.LLM_TPM_WINDOWS), 0)

    def test_embed_texts_with_fallback_batching_normalization_and_empty_slots(self):
        calls = []

        def fake_embed_content(*, model, contents, config):
            calls.append((model, list(contents), config))
            embs = []
            for text in contents:
                obj = Mock()
                if text == "zero":
                    obj.values = [0.0, 0.0, 0.0]
                elif text == "nan":
                    obj.values = [1.0, float("nan"), 2.0]
                else:
                    obj.values = [3.0, 4.0, 0.0]
                obj.statistics = Mock(token_count=12)
                embs.append(obj)
            return Mock(embeddings=embs)

        fake_client = Mock()
        fake_client.models.embed_content.side_effect = fake_embed_content

        inputs = ["first", "", "zero", "   ", "second", "nan"]
        vectors = llm_gateway.embed_texts_with_fallback(
            inputs,
            "fake-key",
            output_dimensionality=256,
            task_type="SEMANTIC_SIMILARITY",
            batch_size=2,
            client_factory=lambda _k: fake_client,
            has_genai=True,
        )

        self.assertEqual(len(vectors), len(inputs))
        self.assertEqual(vectors[0], [0.6, 0.8, 0.0])
        self.assertIsNone(vectors[1])  # empty string
        self.assertIsNone(vectors[2])  # zero-norm vector -> None safely
        self.assertIsNone(vectors[3])  # whitespace only
        self.assertEqual(vectors[4], [0.6, 0.8, 0.0])
        self.assertIsNone(vectors[5])  # NaN -> None safely

        # 4 non-empty items batched at size 2 -> exactly 2 API calls
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "gemini-embedding-001")
        self.assertEqual(calls[0][1], ["first", "zero"])
        self.assertEqual(calls[1][1], ["second", "nan"])

        # Verify normalized L2 norm is ~1.0 and 4-decimal rounding
        norm = math.sqrt(sum(v * v for v in vectors[0]))
        self.assertAlmostEqual(norm, 1.0, places=3)

        telemetry = llm_gateway.format_llm_model_telemetry()
        self.assertIn("gemini-embedding-001(ok=2,429=0,5xx=0,skip=0)", telemetry)

    def test_embed_texts_with_fallback_output_dim_config_fallback_and_truncation(self):
        configs_seen = []

        def reject_dim_once(*, model, contents, config):
            configs_seen.append(config)
            has_dim = (
                config.get("output_dimensionality")
                if isinstance(config, dict)
                else getattr(config, "output_dimensionality", None)
            )
            if has_dim is not None:
                raise ValueError("Unsupported field: output_dimensionality")
            # Return 6-dim vector; fallback should truncate to requested 4 dims and L2-normalize
            return Mock(embeddings=[Mock(values=[3.0, 4.0, 0.0, 0.0, 99.0, 99.0], statistics=None)])

        fake_client = Mock()
        fake_client.models.embed_content.side_effect = reject_dim_once

        vectors = llm_gateway.embed_texts_with_fallback(
            ["hello world"],
            "fake-key",
            output_dimensionality=4,
            client_factory=lambda _k: fake_client,
            has_genai=True,
        )

        self.assertEqual(len(vectors), 1)
        self.assertEqual(vectors[0], [0.6, 0.8, 0.0, 0.0])
        self.assertEqual(len(configs_seen), 2)

    def test_embed_texts_with_fallback_disabled_breaker_deadline_and_never_raises(self):
        fake_client = Mock()

        # Disabled via env flag
        with patch.dict(os.environ, {"USE_SEMANTIC_EMBEDDINGS": "off"}, clear=False):
            out = llm_gateway.embed_texts_with_fallback(
                ["a", "b"], "fake-key", client_factory=lambda _k: fake_client, has_genai=True
            )
        self.assertEqual(out, [None, None])
        fake_client.models.embed_content.assert_not_called()

        # Missing API key & empty input
        self.assertEqual(llm_gateway.embed_texts_with_fallback([], "fake-key", has_genai=True), [])
        self.assertEqual(
            llm_gateway.embed_texts_with_fallback(["a"], "", client_factory=lambda _k: fake_client, has_genai=True),
            [None],
        )

        # Open circuit breaker skips call
        llm_gateway.record_model_failure(
            "gemini-embedding-001", "429 RESOURCE_EXHAUSTED", exhausted_retries=True
        )
        out_open = llm_gateway.embed_texts_with_fallback(
            ["a", "b"], "fake-key", client_factory=lambda _k: fake_client, has_genai=True
        )
        self.assertEqual(out_open, [None, None])
        fake_client.models.embed_content.assert_not_called()

        # Partial failure never raises and preserves successful first batch
        llm_gateway.reset_llm_model_health()
        batch_num = [0]

        def fail_second_batch(*, model, contents, config):
            batch_num[0] += 1
            if batch_num[0] == 1:
                return Mock(embeddings=[Mock(values=[1.0, 0.0], statistics=None)])
            raise RuntimeError("Unexpected SDK boom")

        fake_client.models.embed_content.side_effect = fail_second_batch
        out_partial = llm_gateway.embed_texts_with_fallback(
            ["ok-text", "boom-text"],
            "fake-key",
            batch_size=1,
            client_factory=lambda _k: fake_client,
            has_genai=True,
        )
        self.assertEqual(out_partial, [[1.0, 0.0], None])

        # TPM deadline abort stops cleanly without hanging
        llm_gateway.reset_llm_model_health()
        now = [200.0]
        fake_client2 = Mock()
        fake_client2.models.embed_content.return_value = Mock(
            embeddings=[Mock(values=[1.0, 0.0], statistics=Mock(token_count=200))]
        )
        with patch.dict(os.environ, {"EMBEDDING_TPM_LIMIT": "220"}, clear=False), \
             patch("scripts.llm_gateway.time.monotonic", side_effect=lambda: now[0]), \
             patch("scripts.llm_gateway.time.sleep") as mock_sleep:
            out_tpm = llm_gateway.embed_texts_with_fallback(
                ["first batch", "second batch"],
                "fake-key",
                batch_size=1,
                deadline_monotonic=205.0,
                client_factory=lambda _k: fake_client2,
                has_genai=True,
            )
        self.assertEqual(out_tpm, [[1.0, 0.0], None])
        mock_sleep.assert_not_called()

    def test_embed_texts_157_texts_fit_default_28k_tpm_and_logs_scrubbed_tpm_abort(self):
        # Realistic 680-char AI incident blurbs across 157 items (57 new + 100 backfill) -> ~26.7k tokens via // 4
        texts = [("Incident summary " * 40)[:680] for _ in range(157)]
        fake_client = Mock()
        fake_client.models.embed_content.side_effect = lambda model, contents, config=None: Mock(
            embeddings=[Mock(values=[1.0, 0.0]) for _ in contents]
        )

        with patch.dict(os.environ, {}, clear=False), \
             patch("scripts.llm_gateway.time.sleep") as mock_sleep:
            os.environ.pop("EMBEDDING_TPM_LIMIT", None)
            out = llm_gateway.embed_texts_with_fallback(
                texts,
                "fake-key",
                batch_size=25,
                deadline_monotonic=time.monotonic() + 30.0,
                client_factory=lambda _k: fake_client,
                has_genai=True,
            )
        self.assertEqual(len(out), 157)
        self.assertTrue(all(v == [1.0, 0.0] for v in out), "All 157 items should complete within 28k TPM window.")
        mock_sleep.assert_not_called()

        # Verify TPM abort prints compact diagnostic without leaking API key
        llm_gateway.reset_llm_model_health()
        secret_key = "AIzaSySecretKeyLeakCheck999"
        captured_logs = []
        with patch.dict(os.environ, {"EMBEDDING_TPM_LIMIT": "90"}, clear=False), \
             patch("scripts.llm_gateway.time.monotonic", return_value=300.0), \
             patch("scripts.llm_gateway.time.sleep"), \
             patch("builtins.print", side_effect=lambda *args, **kwargs: captured_logs.append(" ".join(str(a) for a in args))):
            out_abort = llm_gateway.embed_texts_with_fallback(
                ["A" * 200, "B" * 200],
                secret_key,
                batch_size=1,
                deadline_monotonic=305.0,
                client_factory=lambda _k: fake_client,
                has_genai=True,
            )
        self.assertEqual(len(out_abort), 2)
        self.assertIsNotNone(out_abort[0])
        self.assertIsNone(out_abort[1])
        joined_logs = "\n".join(captured_logs)
        self.assertIn("[EMBEDDING GATEWAY] Stopped after 1/2 items:", joined_logs)
        self.assertNotIn(secret_key, joined_logs)

    def test_call_decision_model_malformed_200_and_permanent_404(self):
        questions = {"q": {"type": "noul", "instructions": "Check"}}

        # Malformed 200 missing 'answers' dict
        bad_resp = Mock()
        bad_resp.status_code = 200
        bad_resp.json.return_value = {"answers": ["not-a-dict"]}
        with patch("scripts.llm_gateway.requests.post", return_value=bad_resp):
            ans, model, err = llm_gateway.call_decision_model(
                "text", questions, "fake-key", allow_all_open_wait=False
            )
        self.assertIsNone(ans)
        self.assertEqual(model, "")
        self.assertIn("answers", err.lower())

        # Permanent 404 across decision-2 and decision-1 trips both permanent breakers and does NOT wait
        llm_gateway.reset_llm_model_health()
        not_found_resp = Mock()
        not_found_resp.status_code = 404
        not_found_resp.text = "NOT_FOUND: model not found"
        with patch("scripts.llm_gateway.requests.post", return_value=not_found_resp) as mock_post, \
             patch("scripts.llm_gateway.time.sleep") as mock_sleep:
            ans404, model404, err404 = llm_gateway.call_decision_model(
                "text", questions, "fake-key", allow_all_open_wait=True
            )
        self.assertIsNone(ans404)
        self.assertEqual(model404, "")
        self.assertIn("404", err404)
        self.assertEqual(mock_post.call_count, 2)
        sent_models = [c.kwargs["json"]["model"] for c in mock_post.call_args_list]
        self.assertEqual(sent_models, ["gemini-decision-2", "gemini-decision-1"])
        mock_sleep.assert_not_called()
        self.assertTrue(llm_gateway.is_model_circuit_open("gemini-decision-2", count_skip=False)[0])
        self.assertTrue(llm_gateway.is_model_circuit_open("gemini-decision-1", count_skip=False)[0])

    def test_concurrent_tpm_pacer_enforces_window_limit_without_races(self):
        barrier = threading.Barrier(4)
        results = []
        results_lock = threading.Lock()
        now = [500.0]

        def worker():
            barrier.wait()
            ok, entry, _ = llm_gateway._reserve_tpm_tokens(
                "gemini-decision-1",
                100,
                250,
                deadline_monotonic=505.0,
            )
            with results_lock:
                results.append((ok, entry))

        with patch("scripts.llm_gateway.time.monotonic", side_effect=lambda: now[0]), \
             patch("scripts.llm_gateway.time.sleep") as mock_sleep:
            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        # Limit is 250 tokens, each request needs 100 -> at most 2 succeed immediately;
        # the other 2 see wait (~60s) > deadline (5s) and abort cleanly without sleeping.
        succeeded = [r for r in results if r[0]]
        aborted = [r for r in results if not r[0]]
        self.assertEqual(len(succeeded), 2)
        self.assertEqual(len(aborted), 2)
        mock_sleep.assert_not_called()

    def test_embed_texts_sdk_config_constructor_fallback_and_503_retry(self):
        # Case 1: EmbedContentConfig constructor rejects output_dimensionality
        class LegacyEmbedConfig:
            def __init__(self, task_type=None, http_options=None):
                self.task_type = task_type
                self.http_options = http_options

        fake_types = Mock()
        fake_types.EmbedContentConfig = LegacyEmbedConfig
        fake_types.HttpOptions = lambda timeout=15000: {"timeout": timeout}

        seen_configs = []

        def fake_embed(*, model, contents, config):
            seen_configs.append(config)
            return Mock(embeddings=[Mock(values=[6.0, 8.0, 100.0, 200.0], statistics=None)])

        fake_client = Mock()
        fake_client.models.embed_content.side_effect = fake_embed

        with patch.object(llm_gateway, "genai_types", fake_types):
            vecs = llm_gateway.embed_texts_with_fallback(
                ["legacy sdk test"],
                "fake-key",
                output_dimensionality=2,
                client_factory=lambda _k: fake_client,
                has_genai=True,
            )

        self.assertEqual(vecs, [[0.6, 0.8]])
        self.assertEqual(len(seen_configs), 1)
        self.assertIsInstance(seen_configs[0], LegacyEmbedConfig)

        # Case 2: Single 503 retries once with jitter and recovers
        llm_gateway.reset_llm_model_health()
        sleeps = []
        attempts = [0]

        def flaky_embed(*, model, contents, config):
            attempts[0] += 1
            if attempts[0] == 1:
                raise RuntimeError("503 Service Unavailable")
            return Mock(embeddings=[Mock(values=[3.0, 4.0], statistics=None)])

        fake_client2 = Mock()
        fake_client2.models.embed_content.side_effect = flaky_embed

        with patch("scripts.llm_gateway.time.sleep", side_effect=sleeps.append):
            vecs2 = llm_gateway.embed_texts_with_fallback(
                ["retry test"],
                "fake-key",
                client_factory=lambda _k: fake_client2,
                has_genai=True,
            )

        self.assertEqual(vecs2, [[0.6, 0.8]])
        self.assertEqual(attempts[0], 2)
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.0)
        self.assertLessEqual(sleeps[0], 1.5)

    def test_get_decision_models_default_env_override_and_explicit_pin(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECISION_MODEL", None)
            self.assertEqual(
                llm_gateway.get_decision_models(),
                ["gemini-decision-2", "gemini-decision-1"],
            )
        with patch.dict(os.environ, {"DECISION_MODEL": "gemini-decision-1"}, clear=False):
            self.assertEqual(
                llm_gateway.get_decision_models(),
                ["gemini-decision-1", "gemini-decision-2"],
            )
        with patch.dict(os.environ, {"DECISION_MODEL": "gemini-decision-3-preview"}, clear=False):
            self.assertEqual(
                llm_gateway.get_decision_models(),
                ["gemini-decision-3-preview", "gemini-decision-2", "gemini-decision-1"],
            )
        self.assertEqual(
            llm_gateway.get_decision_models(model="gemini-decision-1"),
            ["gemini-decision-1"],
        )
        self.assertEqual(
            llm_gateway.get_decision_models(
                model="gemini-decision-2",
                fallback_models=("gemini-decision-1", "gemini-decision-2"),
            ),
            ["gemini-decision-2", "gemini-decision-1"],
        )

    def test_call_decision_model_falls_back_from_decision2_to_decision1_on_404_429_503_and_tpm(self):
        questions = {"q": {"type": "noul", "instructions": "Check incident"}}
        ok_payload = {
            "answers": {"q": {"type": "noul", "noul": 0.91, "confidence": 0.91}},
            "usage": {"total_input_tokens": 120},
        }

        # 1) 404 on gemini-decision-2 -> immediate failover to gemini-decision-1, then next call skips decision-2
        seen_models = []

        def fake_post_404_then_ok(*args, **kwargs):
            m = kwargs["json"]["model"]
            seen_models.append(m)
            resp = Mock()
            if m == "gemini-decision-2":
                resp.status_code = 404
                resp.text = "NOT_FOUND: gemini-decision-2 unavailable"
            else:
                resp.status_code = 200
                resp.json.return_value = ok_payload
            return resp

        with patch("scripts.llm_gateway.requests.post", side_effect=fake_post_404_then_ok), \
             patch("scripts.llm_gateway.time.sleep") as mock_sleep:
            ans1, used1, err1 = llm_gateway.call_decision_model("Incident A", questions, "fake-key")
            ans2, used2, err2 = llm_gateway.call_decision_model("Incident B", questions, "fake-key")

        self.assertEqual(ans1, ok_payload["answers"])
        self.assertEqual(used1, "gemini-decision-1")
        self.assertEqual(err1, "")
        self.assertEqual(ans2, ok_payload["answers"])
        self.assertEqual(used2, "gemini-decision-1")
        self.assertEqual(err2, "")
        # Call 1 tried decision-2 then decision-1; Call 2 skipped open decision-2 and hit decision-1 directly
        self.assertEqual(seen_models, ["gemini-decision-2", "gemini-decision-1", "gemini-decision-1"])
        mock_sleep.assert_not_called()

        # 2) 429 exhaustion on gemini-decision-2 -> fails over immediately to gemini-decision-1 without 65s all-open wait
        llm_gateway.reset_llm_model_health()
        seen_429 = []

        def fake_post_429_then_ok(*args, **kwargs):
            m = kwargs["json"]["model"]
            seen_429.append(m)
            resp = Mock()
            if m == "gemini-decision-2":
                resp.status_code = 429
                resp.text = "RESOURCE_EXHAUSTED"
            else:
                resp.status_code = 200
                resp.json.return_value = ok_payload
            return resp

        sleeps_429 = []
        with patch("scripts.llm_gateway.requests.post", side_effect=fake_post_429_then_ok), \
             patch("scripts.llm_gateway.time.sleep", side_effect=sleeps_429.append):
            ans3, used3, err3 = llm_gateway.call_decision_model(
                "Incident C", questions, "fake-key", allow_all_open_wait=True
            )

        self.assertEqual(ans3, ok_payload["answers"])
        self.assertEqual(used3, "gemini-decision-1")
        self.assertEqual(err3, "")
        self.assertEqual(seen_429, ["gemini-decision-2", "gemini-decision-2", "gemini-decision-2", "gemini-decision-1"])
        # Only per-attempt 429 jitter sleeps (2 sleeps < 10s), never 60s all-open wait
        self.assertTrue(all(s < 10.0 for s in sleeps_429))

        # 3) TPM saturation on gemini-decision-2 with tight deadline -> fails over to fresh gemini-decision-1 TPM window
        llm_gateway.reset_llm_model_health()
        now = [200.0]
        seen_tpm = []

        def fake_post_tpm(*args, **kwargs):
            m = kwargs["json"]["model"]
            seen_tpm.append(m)
            resp = Mock()
            resp.status_code = 200
            resp.json.return_value = {
                "answers": ok_payload["answers"],
                "usage": {"total_input_tokens": 300},
            }
            return resp

        with patch.dict(os.environ, {"DECISION_TPM_LIMIT": "350"}, clear=False), \
             patch("scripts.llm_gateway.time.monotonic", side_effect=lambda: now[0]), \
             patch("scripts.llm_gateway.time.sleep") as mock_tpm_sleep, \
             patch("scripts.llm_gateway.requests.post", side_effect=fake_post_tpm):
            a_first, m_first, e_first = llm_gateway.call_decision_model(
                "Incident 1", questions, "fake-key", deadline_monotonic=now[0] + 10.0
            )
            a_second, m_second, e_second = llm_gateway.call_decision_model(
                "Incident 2", questions, "fake-key", deadline_monotonic=now[0] + 10.0
            )

        self.assertIsNotNone(a_first)
        self.assertEqual(m_first, "gemini-decision-2")
        self.assertEqual(e_first, "")
        self.assertIsNotNone(a_second)
        self.assertEqual(m_second, "gemini-decision-1")
        self.assertEqual(e_second, "")
        self.assertEqual(seen_tpm, ["gemini-decision-2", "gemini-decision-1"])
        mock_tpm_sleep.assert_not_called()

        # 4) Sustained HTTP 503 on gemini-decision-2 -> 1 jitter retry then failover to gemini-decision-1
        llm_gateway.reset_llm_model_health()
        seen_503 = []
        sleeps_503 = []

        def fake_post_503_then_ok(*args, **kwargs):
            m = kwargs["json"]["model"]
            seen_503.append(m)
            resp = Mock()
            if m == "gemini-decision-2":
                resp.status_code = 503
                resp.text = "Service Unavailable"
            else:
                resp.status_code = 200
                resp.json.return_value = ok_payload
            return resp

        with patch("scripts.llm_gateway.requests.post", side_effect=fake_post_503_then_ok), \
             patch("scripts.llm_gateway.time.sleep", side_effect=sleeps_503.append):
            ans_503, used_503, err_503 = llm_gateway.call_decision_model(
                "Incident D", questions, "fake-key", allow_all_open_wait=True
            )

        self.assertEqual(ans_503, ok_payload["answers"])
        self.assertEqual(used_503, "gemini-decision-1")
        self.assertEqual(err_503, "")
        self.assertEqual(seen_503, ["gemini-decision-2", "gemini-decision-2", "gemini-decision-1"])
        self.assertEqual(len(sleeps_503), 1)
        self.assertGreaterEqual(sleeps_503[0], 1.0)
        self.assertLessEqual(sleeps_503[0], 1.5)


if __name__ == "__main__":
    unittest.main()
