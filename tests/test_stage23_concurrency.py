"""
Empirical Adversarial Stress Tests: Stage 2 & Stage 3 Concurrency, Thread Safety & Backoff
Target: scripts/ingest.py (process_candidates_concurrently, stage2_binary_gatekeeper, stage3_extract_taxonomy)
100% self-contained: 0 network requests, 0 real API keys required.
"""

import io
import os
from contextlib import redirect_stdout
import unittest
from unittest.mock import patch, MagicMock
import time
import threading
import concurrent.futures
from typing import Dict, Any, List

from scripts.ingest import (
    process_candidates_concurrently,
    stage2_binary_gatekeeper,
    stage3_extract_taxonomy,
    PREFERRED_MODELS_STAGE2,
    PREFERRED_MODELS_STAGE3,
    _WORKING_MODEL_LOCK,
)
import scripts.ingest as ingest_mod


class TestStage23ConcurrencyAndBackoff(unittest.TestCase):

    def setUp(self):
        # Isolate generative Flash-Lite hierarchy tests from Decision API when merged
        env_patcher = patch.dict(os.environ, {"USE_DECISION_API": "false"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        # Reset working model and per-model circuit breaker/cooldown state before each test
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None
            ingest_mod._WORKING_MODEL_STAGE3 = None
        ingest_mod._reset_llm_model_health()

    def tearDown(self):
        # Clean up working model and per-model circuit breaker/cooldown state after each test
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None
            ingest_mod._WORKING_MODEL_STAGE3 = None
        ingest_mod._reset_llm_model_health()

    # -------------------------------------------------------------------------
    # TEST 1: Concurrency Speedup in process_candidates_concurrently
    # -------------------------------------------------------------------------
    def test_process_candidates_concurrently_speedup(self):
        """
        Adversarial Concurrency Benchmark:
        Verifies that evaluating 10 candidates with 100ms artificial delay each
        using 4 workers executes in ~300ms (wave: 4 + 4 + 2 items = ~300ms),
        demonstrating significant concurrent speedup vs 1000ms serial execution.
        """
        # --- ARRANGE ---
        num_candidates = 10
        simulated_delay = 0.100  # 100ms
        candidates = [
            {
                "title": f"Autonomous AI Breach Incident #{i}",
                "link": f"https://example.com/incident-{i}",
                "pub_date_clean": "2026-10-23",
                "scraped_title": f"Autonomous AI Breach Incident #{i}",
                "scraped_text": f"Detailed operational report of breach incident #{i} involving rogue agents.",
                "source_type": "google_news_rss"
            }
            for i in range(num_candidates)
        ]

        def mock_process_article(cand, api_key):
            time.sleep(simulated_delay)
            return {
                "incident_id": f"ai-incident-{cand['link'].split('-')[-1]}",
                "title": cand["title"],
                "date": cand["pub_date_clean"],
                "source_urls": [cand["link"]],
                "financial_damage_usd": 150000.0,
                "impact_scope": "discrete_incident"
            }

        # --- ACT ---
        # 1. Baseline serial duration
        t_serial_start = time.perf_counter()
        for cand in candidates:
            mock_process_article(cand, api_key="test-api-key")
        dur_serial = time.perf_counter() - t_serial_start

        # 2. Concurrent execution with 4 workers
        with patch("scripts.ingest.process_article_3stage_pipeline", new=mock_process_article):
            t_conc_start = time.perf_counter()
            results = process_candidates_concurrently(candidates, api_key="test-api-key", max_workers=4)
            dur_conc = time.perf_counter() - t_conc_start

        # --- ASSERT ---
        self.assertEqual(len(results), num_candidates, "All 10 candidates must be successfully processed.")
        
        speedup = dur_serial / max(dur_conc, 0.001)
        print(f"\n  [BENCHMARK] 10 items: Serial={dur_serial*1000:.1f}ms vs 4-Worker={dur_conc*1000:.1f}ms (Speedup: {speedup:.2f}x)")
        
        self.assertLess(
            dur_conc, 
            0.85, 
            f"Concurrent execution time {dur_conc:.3f}s was too slow for 4 workers (expected ~0.30s-0.45s)."
        )
        self.assertGreater(
            speedup, 
            1.8, 
            f"Concurrency speedup {speedup:.2f}x is below the expected minimum 1.8x threshold."
        )

    # -------------------------------------------------------------------------
    # TEST 2: Thread-Safety of _WORKING_MODEL_STAGE2 and _WORKING_MODEL_STAGE3
    # -------------------------------------------------------------------------
    def test_thread_safe_working_model_updates(self):
        """
        Stress-tests concurrent reads and updates to _WORKING_MODEL_STAGE2 & _WORKING_MODEL_STAGE3
        under high thread contention (16 threads across 48 tasks), ensuring zero race conditions
        or memory corruption.
        """
        # --- ARRANGE ---
        num_tasks = 48
        errors = []

        def mock_generate_content(model, contents, config=None):
            # Simulate slight thread interleaving
            time.sleep(0.005)
            mock_resp = MagicMock()
            if "is_ai_incident" in str(contents):
                mock_resp.text = '{"is_ai_incident": true, "confidence": 0.95, "rejection_reason": ""}'
            else:
                mock_resp.text = '{"title": "Test Incident", "system_classification": "Autonomous Agent"}'
            return mock_resp

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = mock_generate_content

        def worker_task(idx: int):
            try:
                if idx % 2 == 0:
                    res = stage2_binary_gatekeeper(f"Title {idx}", f"Text {idx}", api_key="dummy-key")
                    if not res.get("is_ai_incident"):
                        errors.append(f"Stage 2 failed for task {idx}")
                else:
                    res = stage3_extract_taxonomy(f"Title {idx}", f"Text {idx}", api_key="dummy-key")
                    if not res or not isinstance(res, dict):
                        errors.append(f"Stage 3 failed for task {idx}")
            except Exception as e:
                errors.append(f"Task {idx} raised unexpected exception: {e}")

        # --- ACT ---
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True):
            with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
                futures = [executor.submit(worker_task, i) for i in range(num_tasks)]
                concurrent.futures.wait(futures)

        # --- ASSERT ---
        self.assertEqual(len(errors), 0, f"Thread contention produced errors: {errors}")
        with _WORKING_MODEL_LOCK:
            s2_model = ingest_mod._WORKING_MODEL_STAGE2
            s3_model = ingest_mod._WORKING_MODEL_STAGE3

        self.assertIn(
            s2_model, 
            PREFERRED_MODELS_STAGE2, 
            f"_WORKING_MODEL_STAGE2 corrupt or invalid: {s2_model}"
        )
        self.assertIn(
            s3_model, 
            PREFERRED_MODELS_STAGE3, 
            f"_WORKING_MODEL_STAGE3 corrupt or invalid: {s3_model}"
        )

    # -------------------------------------------------------------------------
    # TEST 3: Rate-Limit Backoff (429) & Hierarchy Fallback in Stage 2
    # -------------------------------------------------------------------------
    def test_stage2_rate_limit_backoff_and_hierarchy_fallback(self):
        """
        Simulates 429 RESOURCE_EXHAUSTED errors on primary model (gemini-3.5-flash-lite).
        Verifies:
        1. Full-jitter exponential backoff handles retries on primary model.
        2. Clean fallback to secondary model (gemini-3.6-flash) in the hierarchy.
        3. _WORKING_MODEL_STAGE2 is updated to the secondary model upon success.
        """
        # --- ARRANGE ---
        self.assertEqual(
            PREFERRED_MODELS_STAGE2,
            ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemma-4-26b-a4b-it", "gemma-4-31b-it"],
        )
        primary_model = PREFERRED_MODELS_STAGE2[0]    # 'gemini-3.5-flash-lite'
        secondary_model = PREFERRED_MODELS_STAGE2[1]  # 'gemini-3.6-flash'
        
        sleep_durations = []
        models_called = []

        def spy_sleep(seconds):
            sleep_durations.append(seconds)

        def mock_generate_content(model, contents, config=None):
            models_called.append(model)
            if model == primary_model:
                raise Exception("429 RESOURCE_EXHAUSTED: Rate limit exceeded. Please retry later.")
            elif model == secondary_model:
                resp = MagicMock()
                resp.text = '{"is_ai_incident": true, "confidence": 0.98, "rejection_reason": ""}'
                return resp
            raise Exception("Unexpected model invoked")

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = mock_generate_content

        # --- ACT ---
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep", side_effect=spy_sleep):
            result = stage2_binary_gatekeeper(
                title="Rogue AI Financial Trading Incident",
                text="Autonomous algorithmic agent caused market dislocation and $10M loss.",
                api_key="valid-mock-key"
            )

        # --- ASSERT ---
        self.assertTrue(result["is_ai_incident"], "Gatekeeper should succeed on secondary model.")
        self.assertEqual(result["confidence"], 0.98)

        # Verify retry count: primary model attempted 3 times with 3 backoff sleeps
        primary_attempts = [m for m in models_called if m == primary_model]
        secondary_attempts = [m for m in models_called if m == secondary_model]
        self.assertEqual(len(primary_attempts), 3, "Primary model should be attempted 3 times.")
        self.assertEqual(len(secondary_attempts), 1, "Secondary model should be called once.")
        self.assertEqual(len(sleep_durations), 3, "Exactly 3 retry sleeps should be recorded.")

        # Verify full-jitter exponential backoff formula: (1.5 ** attempt) + uniform(0.5, 1.5)
        # Attempt 0: 1.0 + [0.5, 1.5] = [1.5, 2.5]
        # Attempt 1: 1.5 + [0.5, 1.5] = [2.0, 3.0]
        # Attempt 2: 2.25 + [0.5, 1.5] = [2.75, 3.75]
        self.assertTrue(1.5 <= sleep_durations[0] <= 2.5, f"Sleep 0 {sleep_durations[0]} outside [1.5, 2.5]")
        self.assertTrue(2.0 <= sleep_durations[1] <= 3.0, f"Sleep 1 {sleep_durations[1]} outside [2.0, 3.0]")
        self.assertTrue(2.75 <= sleep_durations[2] <= 3.75, f"Sleep 2 {sleep_durations[2]} outside [2.75, 3.75]")

        # Verify cached working model was switched to secondary model
        with _WORKING_MODEL_LOCK:
            self.assertEqual(ingest_mod._WORKING_MODEL_STAGE2, secondary_model)

    # -------------------------------------------------------------------------
    # TEST 4: Rate-Limit Backoff (429) & Hierarchy Fallback in Stage 3
    # -------------------------------------------------------------------------
    def test_stage3_rate_limit_backoff_and_hierarchy_fallback(self):
        """
        Simulates 429 RESOURCE_EXHAUSTED errors on Stage 3 primary model (gemini-3.6-flash).
        Verifies:
        1. Clean retry backoff on gemini-3.6-flash.
        2. Fallback to gemini-3.5-flash-lite.
        3. Proper taxonomy JSON parsing and working model update.
        """
        # --- ARRANGE ---
        self.assertEqual(
            PREFERRED_MODELS_STAGE3,
            [
                "gemini-3.6-flash",
                "gemini-3.5-flash-lite",
                "gemini-3.5-flash",
                "gemini-3.8-flash",
                "gemma-4-26b-a4b-it",
                "gemma-4-31b-it",
            ],
        )
        primary_model = PREFERRED_MODELS_STAGE3[0]    # 'gemini-3.6-flash'
        secondary_model = PREFERRED_MODELS_STAGE3[1]  # 'gemini-3.5-flash-lite'
        
        sleep_durations = []
        models_called = []

        def spy_sleep(seconds):
            sleep_durations.append(seconds)

        def mock_generate_content(model, contents, config=None):
            models_called.append(model)
            if model == primary_model:
                raise Exception("429 Quota exceeded for model gemini-3.6-flash: RESOURCE_EXHAUSTED")
            elif model == secondary_model:
                resp = MagicMock()
                resp.text = '''```json
                {
                    "title": "Autonomous AI Agent Compromised Cloud Database",
                    "summary": "Agent leaked AWS keys leading to unauthorized data dump.",
                    "system_classification": "Autonomous Agent",
                    "harm_domain": "Security & Privacy",
                    "financial_damage_reported": "$500,000",
                    "affected_entities": ["Acme Corp"]
                }
                ```'''
                return resp
            raise Exception("Unexpected model invoked")

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = mock_generate_content

        # --- ACT ---
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep", side_effect=spy_sleep):
            result = stage3_extract_taxonomy(
                title="Autonomous AI Agent Compromised Cloud Database",
                text="Agent leaked AWS keys leading to unauthorized data dump.",
                api_key="valid-mock-key"
            )

        # --- ASSERT ---
        self.assertIsNotNone(result, "Stage 3 must return taxonomy data after secondary fallback.")
        self.assertEqual(result["system_classification"], "Autonomous Agent")
        self.assertEqual(models_called.count(primary_model), 3)
        self.assertEqual(models_called.count(secondary_model), 1)
        self.assertEqual(len(sleep_durations), 3)

        with _WORKING_MODEL_LOCK:
            self.assertEqual(ingest_mod._WORKING_MODEL_STAGE3, secondary_model)

    # -------------------------------------------------------------------------
    # TEST 5: Subsequent Invocations Prioritize Working Model
    # -------------------------------------------------------------------------
    def test_working_model_prioritized_on_subsequent_calls(self):
        """
        Verifies that once a model succeeds and becomes _WORKING_MODEL_STAGE2,
        subsequent invocations try that working model first without re-attempting
        failing models at the head of the static list.
        """
        # --- ARRANGE ---
        # Set working model to index 2 ('gemma-4-26b-a4b-it')
        working_model = PREFERRED_MODELS_STAGE2[2]
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = working_model

        models_called = []
        def mock_generate_content(model, contents, config=None):
            models_called.append(model)
            resp = MagicMock()
            resp.text = '{"is_ai_incident": true, "confidence": 0.90, "rejection_reason": ""}'
            return resp

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = mock_generate_content

        # --- ACT ---
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True):
            stage2_binary_gatekeeper("Title", "Text", api_key="dummy-key")

        # --- ASSERT ---
        self.assertEqual(len(models_called), 1)
        self.assertEqual(models_called[0], working_model, "Working model must be tried first.")

    # -------------------------------------------------------------------------
    # TEST 6: Non-Retryable Error Immediately Advances Model Without Jitter Delay
    # -------------------------------------------------------------------------
    def test_non_retryable_error_does_not_waste_jitter_sleeps(self):
        """
        Verifies that non-transient errors (e.g. 400 Bad Request) do not waste
        retry attempts or jitter sleeps, and immediately advance to the next model.
        """
        # --- ARRANGE ---
        primary_model = PREFERRED_MODELS_STAGE2[0]
        secondary_model = PREFERRED_MODELS_STAGE2[1]

        sleep_calls = []
        models_called = []

        def mock_generate_content(model, contents, config=None):
            models_called.append(model)
            if model == primary_model:
                raise Exception("400 Bad Request: Invalid model argument or malformed request.")
            elif model == secondary_model:
                resp = MagicMock()
                resp.text = '{"is_ai_incident": false, "confidence": 0.99, "rejection_reason": "Not an incident"}'
                return resp
            raise Exception("Unexpected model invoked")

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = mock_generate_content

        # --- ACT ---
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep", side_effect=sleep_calls.append):
            result = stage2_binary_gatekeeper("Title", "Text", api_key="dummy-key")

        # --- ASSERT ---
        self.assertEqual(len(sleep_calls), 0, "Non-transient 400 error must not trigger retry sleep.")
        self.assertEqual(models_called.count(primary_model), 1, "Primary model should only be tried once on 400.")
        self.assertEqual(models_called.count(secondary_model), 1)
        self.assertFalse(result["is_ai_incident"])

    # -------------------------------------------------------------------------
    # TEST 7: Total Quota Exhaustion Fails Gracefully Without Crashing
    # -------------------------------------------------------------------------
    def test_total_quota_exhaustion_fails_gracefully(self):
        """
        Adversarial Edge Case:
        All models in Stage 2 hierarchy return 429 Quota Exhausted.
        Verifies pipeline fails safely and gracefully, returning default rejection
        without unhandled exceptions.
        """
        # --- ARRANGE ---
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = Exception("429 RESOURCE_EXHAUSTED across all models")

        # --- ACT ---
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep"):  # No-op sleep for fast execution
            result = stage2_binary_gatekeeper("Title", "Text", api_key="dummy-key")

        # --- ASSERT ---
        self.assertIsInstance(result, dict)
        self.assertFalse(result["is_ai_incident"])
        self.assertIn("LLM Gatekeeper execution error", result["rejection_reason"])

    # -------------------------------------------------------------------------
    # TEST 8: Error Isolation in process_candidates_concurrently
    # -------------------------------------------------------------------------
    def test_process_candidates_concurrently_error_isolation(self):
        """
        Verifies that an unhandled exception or parsing failure on a single candidate
        is cleanly caught and isolated, allowing other concurrent candidates to succeed.
        """
        # --- ARRANGE ---
        candidates = [
            {"title": "Good Incident 1", "link": "https://example.com/1"},
            {"title": "Exploding Incident 2", "link": "https://example.com/2"},
            {"title": "Good Incident 3", "link": "https://example.com/3"},
        ]

        def mock_process_article(cand, api_key):
            if "Exploding" in cand["title"]:
                raise RuntimeError("Catastrophic downstream parse explosion!")
            return {"incident_id": f"id-{cand['link']}", "title": cand["title"]}

        # --- ACT ---
        with patch("scripts.ingest.process_article_3stage_pipeline", side_effect=mock_process_article):
            results = process_candidates_concurrently(candidates, api_key="dummy-key", max_workers=3)

        # --- ASSERT ---
        self.assertEqual(len(results), 2, "Only the 2 healthy candidates should be returned.")
        titles = [r["title"] for r in results]
        self.assertIn("Good Incident 1", titles)
        self.assertIn("Good Incident 3", titles)

    # -------------------------------------------------------------------------
    # TEST 9: Per-Model Cooldown Isolation Across Threads
    # -------------------------------------------------------------------------
    def test_per_model_cooldown_isolation_does_not_block_other_models(self):
        """
        Triggering a 429 cooldown on 'gemini-3.6-flash' must NOT sleep when another
        thread waits for 'gemini-3.5-flash-lite', while waiting on 'gemini-3.6-flash'
        still observes and sleeps for the remaining per-model cooldown.
        """
        # --- ARRANGE ---
        ingest_mod._record_llm_cooldown(2.0, model_name="gemini-3.6-flash")

        other_model_sleeps: List[float] = []
        same_model_sleeps: List[float] = []
        repeat_same_model_sleeps: List[float] = []

        def worker_check():
            with patch("time.sleep", side_effect=other_model_sleeps.append):
                ingest_mod._wait_for_llm_cooldown(model_name="gemini-3.5-flash-lite")

            with patch("time.sleep", side_effect=same_model_sleeps.append):
                ingest_mod._wait_for_llm_cooldown(model_name="gemini-3.6-flash")

            # Already acknowledged in this thread -> should not sleep again
            with patch("time.sleep", side_effect=repeat_same_model_sleeps.append):
                ingest_mod._wait_for_llm_cooldown(model_name="gemini-3.6-flash")

        # --- ACT ---
        t = threading.Thread(target=worker_check)
        t.start()
        t.join(timeout=2.0)

        # --- ASSERT ---
        self.assertFalse(t.is_alive(), "Worker thread timed out.")
        self.assertEqual(other_model_sleeps, [], "Cooldown on gemini-3.6-flash must not stall gemini-3.5-flash-lite.")
        self.assertEqual(len(same_model_sleeps), 1, "Thread must sleep once for gemini-3.6-flash cooldown.")
        self.assertGreater(same_model_sleeps[0], 0.5)
        self.assertLessEqual(same_model_sleeps[0], 2.0)
        self.assertEqual(repeat_same_model_sleeps, [], "Already-acknowledged model cooldown must not re-sleep.")

    # -------------------------------------------------------------------------
    # TEST 10: Per-Model Circuit Breaker (429 Exhaustion, 503/504 Recovery, 404 Permanent)
    # -------------------------------------------------------------------------
    def test_per_model_circuit_breaker_skips_exhausted_429_and_503_models_and_recovers(self):
        """
        Verifies per-model circuit breaker behavior:
        1. Exhausting 3x 429 on Stage 2 primary model trips its breaker; the next call
           skips the primary model with 0 calls and 0 sleeps.
        2. Two consecutive 503/504 errors trip the breaker; 3rd call skips immediately;
           advancing monotonic time past open_until and succeeding once resets cleanly.
        3. A permanent 404 NOT_FOUND error trips the breaker immediately on 1st failure.
        """
        primary_model = PREFERRED_MODELS_STAGE2[0]
        secondary_model = PREFERRED_MODELS_STAGE2[1]

        # --- CASE 1: 3x 429 exhaustion trips breaker ---
        calls_case1: List[str] = []
        sleeps_case1: List[float] = []

        def mock_429_primary(model, contents, config=None):
            calls_case1.append(model)
            if model == primary_model:
                raise Exception("429 RESOURCE_EXHAUSTED: quota exceeded")
            resp = MagicMock()
            resp.text = '{"is_ai_incident": true, "confidence": 0.95, "rejection_reason": ""}'
            return resp

        client_case1 = MagicMock()
        client_case1.models.generate_content.side_effect = mock_429_primary

        with patch("scripts.ingest.get_thread_genai_client", return_value=client_case1), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep", side_effect=sleeps_case1.append):
            res1 = stage2_binary_gatekeeper("Incident 1", "Agent failure text body.", api_key="dummy-key")
            self.assertTrue(res1["is_ai_incident"])
            self.assertEqual(calls_case1.count(primary_model), 3)
            self.assertEqual(len(sleeps_case1), 3)

            # Force candidate 2 to evaluate primary_model first while breaker is open
            with _WORKING_MODEL_LOCK:
                ingest_mod._WORKING_MODEL_STAGE2 = None
            calls_case1.clear()
            sleeps_case1.clear()

            res2 = stage2_binary_gatekeeper("Incident 2", "Another agent failure body.", api_key="dummy-key")
            self.assertTrue(res2["is_ai_incident"])
            self.assertNotIn(primary_model, calls_case1, "Open breaker must skip primary model with 0 calls.")
            self.assertEqual(calls_case1, [secondary_model])
            self.assertEqual(sleeps_case1, [], "Open breaker skip must incur 0 sleeps.")

        # --- CASE 2: 2 consecutive 503/504 trip breaker, then recover after open_until ---
        ingest_mod._reset_llm_model_health()
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None

        now = [1000.0]
        calls_case2: List[str] = []
        sleeps_case2: List[float] = []
        primary_mode = ["503"]

        def mock_5xx_then_ok(model, contents, config=None):
            calls_case2.append(model)
            if model == primary_model:
                if primary_mode[0] == "503":
                    raise Exception("503 Service Unavailable")
                if primary_mode[0] == "504":
                    raise Exception("504 DEADLINE_EXCEEDED: timed out")
            resp = MagicMock()
            resp.text = '{"is_ai_incident": true, "confidence": 0.97, "rejection_reason": ""}'
            return resp

        client_case2 = MagicMock()
        client_case2.models.generate_content.side_effect = mock_5xx_then_ok

        with patch("scripts.ingest.get_thread_genai_client", return_value=client_case2), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep", side_effect=sleeps_case2.append), \
             patch("time.monotonic", side_effect=lambda: now[0]):
            # 1st 503 -> consecutive_5xx=1 (breaker still closed)
            stage2_binary_gatekeeper("Incident A", "Text A", api_key="dummy-key")
            is_open, _ = ingest_mod._is_model_circuit_open(primary_model)
            self.assertFalse(is_open, "Single 503 must not trip breaker yet.")

            # 2nd 504 -> consecutive_5xx=2 (breaker trips, open_until = 1060.0)
            with _WORKING_MODEL_LOCK:
                ingest_mod._WORKING_MODEL_STAGE2 = None
            primary_mode[0] = "504"
            stage2_binary_gatekeeper("Incident B", "Text B", api_key="dummy-key")
            is_open, rem = ingest_mod._is_model_circuit_open(primary_model)
            self.assertTrue(is_open, "Two consecutive 503/504 errors must trip breaker.")
            self.assertGreater(rem, 0.0)

            # 3rd call before open_until -> primary_model skipped immediately
            with _WORKING_MODEL_LOCK:
                ingest_mod._WORKING_MODEL_STAGE2 = None
            calls_case2.clear()
            sleeps_case2.clear()
            now[0] = 1010.0
            res3 = stage2_binary_gatekeeper("Incident C", "Text C", api_key="dummy-key")
            self.assertTrue(res3["is_ai_incident"])
            self.assertNotIn(primary_model, calls_case2)
            self.assertEqual(calls_case2, [secondary_model])
            self.assertEqual(sleeps_case2, [])

            # Advance past open_until -> primary_model recovers and resets breaker cleanly
            with _WORKING_MODEL_LOCK:
                ingest_mod._WORKING_MODEL_STAGE2 = None
            calls_case2.clear()
            now[0] = 1061.0
            primary_mode[0] = "ok"
            res4 = stage2_binary_gatekeeper("Incident D", "Text D", api_key="dummy-key")
            self.assertTrue(res4["is_ai_incident"])
            self.assertEqual(calls_case2, [primary_model])
            with ingest_mod._LLM_RATE_LIMIT_LOCK:
                breaker_state = dict(ingest_mod._LLM_MODEL_BREAKER.get(primary_model, {}))
            self.assertEqual(breaker_state.get("consecutive_5xx"), 0)
            self.assertEqual(breaker_state.get("trips"), 0)
            self.assertEqual(breaker_state.get("open_until"), 0.0)

        # --- CASE 3: Permanent 404 NOT_FOUND trips breaker on 1st failure ---
        ingest_mod._reset_llm_model_health()
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None

        calls_case3: List[str] = []

        def mock_404_primary(model, contents, config=None):
            calls_case3.append(model)
            if model == primary_model:
                raise Exception("404 NOT_FOUND: model not found")
            resp = MagicMock()
            resp.text = '{"is_ai_incident": true, "confidence": 0.91, "rejection_reason": ""}'
            return resp

        client_case3 = MagicMock()
        client_case3.models.generate_content.side_effect = mock_404_primary

        with patch("scripts.ingest.get_thread_genai_client", return_value=client_case3), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("time.sleep"):
            stage2_binary_gatekeeper("Incident 404-1", "Text 404-1", api_key="dummy-key")
            self.assertEqual(calls_case3.count(primary_model), 1)
            is_open, rem = ingest_mod._is_model_circuit_open(primary_model)
            self.assertTrue(is_open, "Permanent 404 NOT_FOUND must trip breaker on 1st failure.")
            self.assertGreater(rem, 3000.0)

            with _WORKING_MODEL_LOCK:
                ingest_mod._WORKING_MODEL_STAGE2 = None
            calls_case3.clear()
            stage2_binary_gatekeeper("Incident 404-2", "Text 404-2", api_key="dummy-key")
            self.assertNotIn(primary_model, calls_case3)

    # -------------------------------------------------------------------------
    # TEST 11: Stage 3 Flash-Lite Fallback & LLM Model Telemetry Logging
    # -------------------------------------------------------------------------
    def test_stage3_falls_back_to_gemini_flash_lite_and_logs_model_telemetry(self):
        """
        Verifies Wave 2 model hierarchy: Stage 2 uses 'gemini-3.5-flash-lite' primary,
        Stage 3 tries 'gemini-3.6-flash' first and falls back to 'gemini-3.5-flash-lite'
        (ahead of 'gemma-4-31b-it') on 429, and _format_llm_model_telemetry() reports counts.
        """
        # --- ARRANGE ---
        self.assertEqual(PREFERRED_MODELS_STAGE2[0], "gemini-3.5-flash-lite")
        self.assertEqual(PREFERRED_MODELS_STAGE3[0], "gemini-3.6-flash")
        self.assertEqual(PREFERRED_MODELS_STAGE3[1], "gemini-3.5-flash-lite")
        self.assertIn("gemma-4-31b-it", PREFERRED_MODELS_STAGE3)
        self.assertLess(
            PREFERRED_MODELS_STAGE3.index("gemini-3.5-flash-lite"),
            PREFERRED_MODELS_STAGE3.index("gemma-4-31b-it"),
        )

        failing_stage3_models = {"gemini-3.6-flash"}

        def mock_generate_content(model, contents, config=None):
            resp = MagicMock()
            is_stage2 = "is_ai_incident" in str(contents)
            if is_stage2 and model == PREFERRED_MODELS_STAGE2[0]:
                resp.text = '{"is_ai_incident": true, "confidence": 0.96, "rejection_reason": ""}'
                return resp
            if not is_stage2 and model in failing_stage3_models:
                raise Exception(f"429 RESOURCE_EXHAUSTED for {model}")
            if not is_stage2 and model == "gemini-3.5-flash-lite":
                resp.text = (
                    '{"title": "Flash-Lite Extracted Incident", '
                    '"summary": "Autonomous agent caused production disruption.", '
                    '"severity": "high", '
                    '"affected_parties": ["Acme AI"], '
                    '"geographic_scope": ["Global"]}'
                )
                return resp
            raise AssertionError(f"Unexpected model invoked: {model} (is_stage2={is_stage2})")

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = mock_generate_content

        candidates = [
            {
                "title": "Flash-Lite Extracted Incident",
                "link": "https://example.com/flash-lite-incident",
                "scraped_title": "Flash-Lite Extracted Incident",
                "scraped_text": "Detailed report of an autonomous AI agent causing a production outage.",
                "pub_date_clean": "2026-12-04",
            }
        ]

        # --- ACT ---
        buf = io.StringIO()
        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True), \
             patch("scripts.ingest._pace_llm_request"), \
             patch("scripts.ingest.assign_compliance_frameworks"), \
             patch("scripts.ingest.assign_impact_scope"), \
             patch("scripts.ingest.estimate_financial_damage", return_value=(0, "unspecified")), \
             patch("time.sleep"):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(candidates, api_key="dummy-key", max_workers=1)

        output = buf.getvalue()
        telemetry_line = ingest_mod._format_llm_model_telemetry()

        # --- ASSERT ---
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Flash-Lite Extracted Incident")
        with _WORKING_MODEL_LOCK:
            self.assertEqual(ingest_mod._WORKING_MODEL_STAGE3, "gemini-3.5-flash-lite")

        self.assertIn("(gemini-3.5-flash-lite)", output)
        self.assertIn("[LLM MODEL TELEMETRY]", telemetry_line)
        self.assertIn("[LLM MODEL TELEMETRY]", output)
        self.assertIn("gemini-3.5-flash-lite(ok=2,429=0,5xx=0,skip=0)", telemetry_line)
        self.assertIn("gemini-3.6-flash(ok=0,429=3,5xx=0,skip=0)", telemetry_line)

    # -------------------------------------------------------------------------
    # TEST 12: Wall-Clock Deadline Budget & Graceful Early Flush
    # -------------------------------------------------------------------------
    def test_process_candidates_concurrently_wall_clock_deadline_flushes_completed_incidents(self):
        """
        Simulates max_wall_clock_sec triggering after 2 of 6 candidates:
        stops submitting the remaining 4, returns the 2 completed incidents intact,
        and logs [STAGE 2/3 DEADLINE] and 'Deferred (Deadline): 4' without crashing.
        """
        # --- ARRANGE ---
        candidates = [
            {"title": f"Deadline Incident #{i}", "link": f"https://example.com/dl-{i}"}
            for i in range(6)
        ]

        barrier = threading.Barrier(2)
        state_lock = threading.Lock()
        started_titles: List[str] = []

        def mock_process_article(cand, api_key):
            with state_lock:
                started_titles.append(cand["title"])
                call_num = len(started_titles)
            # Synchronize first 2 workers so both are definitely running before deadline check
            if call_num <= 2:
                try:
                    barrier.wait(timeout=2.0)
                except threading.BrokenBarrierError:
                    pass
            return {"incident_id": f"id-{cand['link']}", "title": cand["title"]}

        def fake_monotonic():
            with state_lock:
                return 100.0 if len(started_titles) >= 2 else 0.0

        # --- ACT ---
        buf = io.StringIO()
        with patch("scripts.ingest.process_article_3stage_pipeline", side_effect=mock_process_article), \
             patch("time.monotonic", side_effect=fake_monotonic):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(
                    candidates,
                    api_key="dummy-key",
                    max_workers=2,
                    max_wall_clock_sec=10.0,
                )

        output = buf.getvalue()

        # --- ASSERT ---
        self.assertEqual(len(started_titles), 2, "Must stop submitting remaining 4 candidates once deadline triggers.")
        self.assertEqual(len(results), 2, "Completed in-flight incidents must be flushed intact.")
        self.assertIn("[STAGE 2/3 DEADLINE]", output)
        self.assertIn("Deferred (Deadline): 4", output)
        self.assertIn("Passed: 2", output)


class TestStage23DeciderConcurrency(unittest.TestCase):
    """
    Concurrency, rejection-caching, batch-fallback, and deadline tests for
    process_candidates_concurrently when gemini-decision-1 Decider API is active.
    """

    def setUp(self):
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None
            ingest_mod._WORKING_MODEL_STAGE3 = None
        ingest_mod._reset_llm_model_health()
        ingest_mod._LAST_STAGE2_REJECTED_URLS.clear()

    def tearDown(self):
        with _WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None
            ingest_mod._WORKING_MODEL_STAGE3 = None
        ingest_mod._reset_llm_model_health()
        ingest_mod._LAST_STAGE2_REJECTED_URLS.clear()

    def test_process_candidates_concurrently_decider_primary_reject_cache_and_batch_fallback(self):
        """
        Verifies end-to-end Stage 2 Decider orchestration in process_candidates_concurrently:
        - Decider pass advances directly to Stage 3 (_stage2_passed=True, no duplicate Stage 2 call).
        - Decider definitive reject is recorded in _LAST_STAGE2_REJECTED_URLS.
        - Decider API/gateway errors fall back to stage2_batch_gatekeeper (one recovered, one gateway-failed).
        - Gateway errors are NEVER recorded in _LAST_STAGE2_REJECTED_URLS.
        """
        candidates = [
            {
                "title": "Autonomous AI Trading Agent Causes Production Outage",
                "link": "https://example.com/decider-pass",
                "scraped_title": "Autonomous AI Trading Agent Causes Production Outage",
                "scraped_text": "Operational failure in production AI trading engine halted market orders for two hours.",
                "pub_date_clean": "2026-12-07",
                "source_type": "google_news_rss",
            },
            {
                "title": "Startup Announces New AI Note Feature and Series B Valuation",
                "link": "https://example.com/decider-reject",
                "scraped_title": "Startup Announces New AI Note Feature and Series B Valuation",
                "scraped_text": "Product launch update introducing new note summarization tools for business subscribers.",
                "pub_date_clean": "2026-12-07",
                "source_type": "google_news_rss",
            },
            {
                "title": "Decider Error Recovered By Batch Fallback",
                "link": "https://example.com/decider-err-recovered",
                "scraped_title": "Decider Error Recovered By Batch Fallback",
                "scraped_text": "Enterprise AI assistant exposed internal customer transcripts after a permissions bug.",
                "pub_date_clean": "2026-12-07",
                "source_type": "security_rss",
            },
            {
                "title": "Decider Error Also Fails Batch Fallback",
                "link": "https://example.com/decider-err-dropped",
                "scraped_title": "Decider Error Also Fails Batch Fallback",
                "scraped_text": "AI routing system suffered a severe configuration fault across regional nodes.",
                "pub_date_clean": "2026-12-07",
                "source_type": "security_rss",
            },
        ]

        decider_stage2_calls: List[str] = []
        stage3_calls: List[str] = []
        batch_fallback_links: List[str] = []

        def fake_call_decision(input_text, questions, api_key, **kwargs):
            # Distinguish Stage 2 vs Stage 3A by question keys
            if "is_ai_incident_or_official_warning" in questions:
                decider_stage2_calls.append(input_text)
                if "Production Outage" in input_text:
                    return (
                        {
                            "is_ai_incident_or_official_warning": {"type": "noul", "noul": 0.92, "confidence": 0.92},
                            "is_raw_cve_or_theoretical_only": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                            "is_product_launch_or_market_news": {"type": "noul", "noul": 0.04, "confidence": 0.96},
                            "is_non_ai_incident": {"type": "noul", "noul": 0.03, "confidence": 0.97},
                        },
                        "gemini-decision-1",
                        "",
                    )
                if "Series B Valuation" in input_text:
                    return (
                        {
                            "is_ai_incident_or_official_warning": {"type": "noul", "noul": 0.12, "confidence": 0.88},
                            "is_raw_cve_or_theoretical_only": {"type": "noul", "noul": 0.04, "confidence": 0.96},
                            "is_product_launch_or_market_news": {"type": "noul", "noul": 0.92, "confidence": 0.92},
                            "is_non_ai_incident": {"type": "noul", "noul": 0.08, "confidence": 0.92},
                        },
                        "gemini-decision-1",
                        "",
                    )
                return None, "", "gemini-decision-1: 503 Service Unavailable"

            # Stage 3A call
            return (
                {
                    "verification_status": {"type": "choice", "choice": "confirmed", "confidence": 0.94},
                    "lifecycle_phase": {"type": "choice", "choice": "operation_and_monitoring", "confidence": 0.91},
                    "system_classification": {"type": "choice", "choice": "autonomous_agent", "confidence": 0.88},
                    "intent": {"type": "choice", "choice": "unintentional_failure", "confidence": 0.90},
                    "primary_purpose": {"type": "choice", "choice": "financial_fintech", "confidence": 0.85},
                    "root_cause_category": {"type": "choice", "choice": "model", "confidence": 0.82},
                    "harm_domain": {"type": "choice", "choice": "systemic_integrity", "confidence": 0.89},
                    "harm_type": {"type": "choice", "choice": "economic_labor", "confidence": 0.80},
                    "impact_scope": {"type": "choice", "choice": "discrete_incident", "confidence": 0.93},
                    "eu_ai_act_tier": {"type": "choice", "choice": "high_risk", "confidence": 0.87},
                    "nist_ai_rmf_function": {"type": "choice", "choice": "MANAGE", "confidence": 0.90},
                    "iso_42001_category": {"type": "choice", "choice": "Operational_Security", "confidence": 0.92},
                    "temporality": {"type": "choice", "choice": "actual", "confidence": 0.96},
                    "severity": {"type": "choice", "choice": "high", "confidence": 0.89},
                    "natsec_impact": {"type": "noul", "noul": 0.15, "confidence": 0.85},
                },
                "gemini-decision-1",
                "",
            )

        def fake_stage2_batch(cands, api_key, batch_size=8, deadline_monotonic=None):
            batch_fallback_links.extend(c["link"] for c in cands)
            recovered = dict(cands[0])
            recovered["_stage2_passed"] = True
            return [recovered], [], 1, 0

        def fake_generate_json(prompt, models, api_key, **kwargs):
            stage3_calls.append(prompt)
            return (
                {
                    "title": "Extracted Incident Title",
                    "summary": "Concise operational incident summary.",
                    "alleged_incident_date": None,
                    "root_cause_subtype": "runtime_loop",
                    "failure_mode": "Agent failed during live execution.",
                    "financial_damage_usd": 0,
                    "geographic_scope": ["Global"],
                    "affected_parties": ["Enterprise Customers"],
                },
                "gemini-3.6-flash",
                "",
            )

        buf = io.StringIO()
        with patch.dict(os.environ, {"USE_DECISION_API": "true"}), \
             patch.object(ingest_mod.llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(ingest_mod.llm_gateway, "call_decision_model", side_effect=fake_call_decision), \
             patch("scripts.ingest.stage2_batch_gatekeeper", side_effect=fake_stage2_batch), \
             patch("scripts.ingest.llm_gateway.generate_json_with_fallback", side_effect=fake_generate_json), \
             patch("scripts.ingest._pace_llm_request"):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(candidates, api_key="test-key", max_workers=2)

        output = buf.getvalue()
        self.assertEqual(len(decider_stage2_calls), 4)
        self.assertEqual(
            batch_fallback_links,
            [
                "https://example.com/decider-err-recovered",
                "https://example.com/decider-err-dropped",
            ],
        )
        self.assertEqual(len(results), 2)
        self.assertEqual(len(stage3_calls), 2)
        for prompt_text in stage3_calls:
            self.assertIn("Closed taxonomy and compliance labels have already been classified separately.", prompt_text)
        # Only definitive decider rejection is cached; API errors are NEVER cached
        self.assertEqual(ingest_mod._LAST_STAGE2_REJECTED_URLS, ["https://example.com/decider-reject"])
        self.assertIn("decider:product_or_non_operational(0.92)", output)
        self.assertIn("[STAGE 2 DECIDER] Evaluated 4/4 (gemini-decision-1): Passed=1, Rejected=1, Fallback=2", output)
        self.assertIn("Passed: 2 | Stage 2 Rejected: 1 | Stage 2 Errors: 1 | Stage 3 Failed: 0", output)

    def test_process_candidates_concurrently_decider_stage2_respects_wall_clock_deadline(self):
        candidates = [
            {
                "title": f"Incident #{i}",
                "link": f"https://example.com/decider-dl-{i}",
                "scraped_title": f"Incident #{i}",
                "scraped_text": f"Detailed operational report #{i} of AI system failure in production.",
            }
            for i in range(4)
        ]

        call_count = [0]
        now_clock = [0.0]

        def fake_call_decision(input_text, questions, api_key, **kwargs):
            if "is_ai_incident_or_official_warning" in questions:
                call_count[0] += 1
                # Expire budget right after the 1st candidate
                now_clock[0] = 20.0
                return (
                    {
                        "is_ai_incident_or_official_warning": {"type": "noul", "noul": 0.90, "confidence": 0.90},
                        "is_raw_cve_or_theoretical_only": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                        "is_product_launch_or_market_news": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                        "is_non_ai_incident": {"type": "noul", "noul": 0.05, "confidence": 0.95},
                    },
                    "gemini-decision-1",
                    "",
                )
            return None, "", "deadline"

        buf = io.StringIO()
        with patch.dict(os.environ, {"USE_DECISION_API": "true"}), \
             patch.object(ingest_mod.llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(ingest_mod.llm_gateway, "call_decision_model", side_effect=fake_call_decision), \
             patch("scripts.ingest.time.monotonic", side_effect=lambda: now_clock[0]):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(
                    candidates,
                    api_key="test-key",
                    max_workers=2,
                    max_wall_clock_sec=10.0,
                )

        output = buf.getvalue()
        self.assertEqual(call_count[0], 1, "Must stop Stage 2 Decider evaluations once deadline expires.")
        self.assertEqual(results, [])
        self.assertIn("[STAGE 2/3 DEADLINE]", output)
        self.assertIn("Deferred (Deadline): 4", output)

    def test_process_candidates_concurrently_decider_logs_decision2_and_decision1_fallback_models(self):
        candidates = [
            {
                "title": "Primary Decision2 Incident",
                "link": "https://example.com/decider-d2",
                "scraped_title": "Primary Decision2 Incident",
                "scraped_text": "Operational AI model failure in production served by Decision 2.",
            },
            {
                "title": "Fallback Decision1 Incident",
                "link": "https://example.com/decider-d1",
                "scraped_title": "Fallback Decision1 Incident",
                "scraped_text": "Operational AI outage served after failover to Decision 1.",
            },
        ]

        def fake_call_decision(input_text, questions, api_key, **kwargs):
            used_model = "gemini-decision-2" if "Decision2" in input_text else "gemini-decision-1"
            if "is_ai_incident_or_official_warning" in questions:
                return (
                    {
                        "is_ai_incident_or_official_warning": {"type": "noul", "noul": 0.92, "confidence": 0.92},
                        "is_raw_cve_or_theoretical_only": {"type": "noul", "noul": 0.04, "confidence": 0.96},
                        "is_product_launch_or_market_news": {"type": "noul", "noul": 0.03, "confidence": 0.97},
                        "is_non_ai_incident": {"type": "noul", "noul": 0.02, "confidence": 0.98},
                    },
                    used_model,
                    "",
                )
            return (
                {
                    "verification_status": {"type": "choice", "choice": "confirmed", "confidence": 0.94},
                    "lifecycle_phase": {"type": "choice", "choice": "operation_and_monitoring", "confidence": 0.91},
                    "system_classification": {"type": "choice", "choice": "autonomous_agent", "confidence": 0.88},
                    "intent": {"type": "choice", "choice": "unintentional_failure", "confidence": 0.90},
                    "primary_purpose": {"type": "choice", "choice": "financial_fintech", "confidence": 0.85},
                    "root_cause_category": {"type": "choice", "choice": "model", "confidence": 0.82},
                    "harm_domain": {"type": "choice", "choice": "systemic_integrity", "confidence": 0.89},
                    "harm_type": {"type": "choice", "choice": "economic_labor", "confidence": 0.80},
                    "impact_scope": {"type": "choice", "choice": "discrete_incident", "confidence": 0.93},
                    "eu_ai_act_tier": {"type": "choice", "choice": "high_risk", "confidence": 0.87},
                    "nist_ai_rmf_function": {"type": "choice", "choice": "MANAGE", "confidence": 0.90},
                    "iso_42001_category": {"type": "choice", "choice": "Operational_Security", "confidence": 0.92},
                    "temporality": {"type": "choice", "choice": "actual", "confidence": 0.96},
                    "severity": {"type": "choice", "choice": "high", "confidence": 0.89},
                    "natsec_impact": {"type": "noul", "noul": 0.15, "confidence": 0.85},
                },
                used_model,
                "",
            )

        def fake_generate_json(prompt, models, api_key, **kwargs):
            return (
                {
                    "title": "Extracted Incident Title",
                    "summary": "Concise operational incident summary.",
                    "alleged_incident_date": None,
                    "root_cause_subtype": "runtime_loop",
                    "failure_mode": "Agent failed during live execution.",
                    "financial_damage_usd": 0,
                    "geographic_scope": ["Global"],
                    "affected_parties": ["Enterprise Customers"],
                },
                "gemini-3.6-flash",
                "",
            )

        buf = io.StringIO()
        with patch.dict(os.environ, {"USE_DECISION_API": "true"}), \
             patch.object(ingest_mod.llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(ingest_mod.llm_gateway, "call_decision_model", side_effect=fake_call_decision), \
             patch("scripts.ingest.llm_gateway.generate_json_with_fallback", side_effect=fake_generate_json), \
             patch("scripts.ingest._pace_llm_request"):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(candidates, api_key="test-key", max_workers=2)

        output = buf.getvalue()
        self.assertEqual(len(results), 2)
        self.assertIn("[STAGE 2 DECIDER] Evaluated 2/2 (gemini-decision-2+gemini-decision-1): Passed=2, Rejected=0, Fallback=0", output)


if __name__ == "__main__":
    unittest.main()
