"""
Unit Tests for Deduplication Engine (scripts/dedup_engine.py)
Following the strict Arrange - Act - Assert (AAA) pattern.
100% self-contained: 0 external network requests, 0 API tokens required.
"""

import os
import tempfile
import time
import unittest
import json
from unittest.mock import patch, MagicMock
from scripts.dedup_engine import (
    UnionFind,
    normalize_url,
    normalize_text,
    get_normalized_url_set,
    is_exact_duplicate,
    merge_duplicate_records,
    tokenize,
    stem_word,
    compute_entity_and_temporal_boost,
    compute_tfidf_vectors,
    cosine_similarity_vectors,
    compute_candidate_pairs_tfidf,
    consolidate_new_against_existing,
    consolidate_dataset_hybrid,
    verify_candidate_pair_llm,
    extract_distinct_entity_tokens,
    extract_event_and_entity_anchors,
    ensure_unique_incident_ids,
    load_embeddings_cache,
    save_embeddings_cache,
    compute_embedding_mean,
    center_and_normalize_vector,
    prefilter_redundant_copies_before_stage3,
    apply_pre_stage3_quick_merges,
    sweep_catalog_file,
    translate_catalog_file,
    is_likely_non_english_text,
    record_needs_english_translation,
    ensure_english_incident_fields,
    build_embedding_text,
    _embedding_content_hash,
    main as dedup_cli_main,
    DEFAULT_EMBEDDING_DIM,
    DEFAULT_EMBEDDING_MODEL,
    MAX_EXISTING_EMBED_BACKFILL_PER_RUN,
    MIN_CENTERING_CORPUS_SIZE,
    DECIDER_SAME_INCIDENT_THRESHOLD,
    MIN_MERGE_CONFIDENCE,
    DEDUP_DECIDER_QUESTIONS,
    PREFERRED_MODELS_DEDUP,
)
import scripts.llm_gateway as llm_gateway


class TestUnionFind(unittest.TestCase):
    """
    Unit Tests focusing on edge cases, boundary values, and regression testing for UnionFind.
    """

    def test_initial_state_each_node_is_own_root(self):
        # --- ARRANGE ---
        size = 5

        # --- ACT ---
        uf = UnionFind(size)

        # --- ASSERT ---
        for i in range(size):
            self.assertEqual(uf.find(i), i, f"Node {i} must initially be its own root.")

    def test_union_with_zero_index_boundary(self):
        """
        REGRESSION TEST for: NameError: name 'root_a' is not defined.
        Guarantees that index 0 is not treated as a falsy condition in Python expressions.
        """
        # --- ARRANGE ---
        uf = UnionFind(size=5)
        item_zero = 0
        item_other = 3

        # --- ACT ---
        uf.union(item_other, item_zero)

        # --- ASSERT ---
        self.assertEqual(
            uf.find(item_zero),
            uf.find(item_other),
            "Index 0 and Index 3 must share the same canonical root after union."
        )
        self.assertEqual(uf.parent[item_zero], item_other)

    def test_union_with_zero_as_first_argument(self):
        """
        Guarantees that index 0 works symmetrically when passed as root_i.
        """
        # --- ARRANGE ---
        uf = UnionFind(size=5)
        item_zero = 0
        item_other = 4

        # --- ACT ---
        uf.union(item_zero, item_other)

        # --- ASSERT ---
        self.assertEqual(uf.find(item_zero), uf.find(item_other))
        self.assertEqual(uf.parent[item_other], item_zero)

    def test_transitive_clustering_chain(self):
        """
        Tests transitive clustering across a multi-node chain (0 -> 1 -> 2 -> 3).
        """
        # --- ARRANGE ---
        uf = UnionFind(size=6)

        # --- ACT ---
        uf.union(1, 0)
        uf.union(2, 1)
        uf.union(3, 2)

        # --- ASSERT ---
        root = uf.find(0)
        self.assertEqual(uf.find(1), root)
        self.assertEqual(uf.find(2), root)
        self.assertEqual(uf.find(3), root)
        # Disjoint nodes must remain unaffected
        self.assertEqual(uf.find(4), 4)
        self.assertEqual(uf.find(5), 5)

    def test_redundant_and_circular_unions(self):
        """
        Verifies that redundant unions do not create cycles or infinite recursion.
        """
        # --- ARRANGE ---
        uf = UnionFind(size=4)

        # --- ACT ---
        uf.union(1, 2)
        uf.union(2, 1)  # Redundant reverse call
        uf.union(1, 2)  # Duplicate call

        # --- ASSERT ---
        self.assertEqual(uf.find(1), uf.find(2))


class TestURLNormalization(unittest.TestCase):
    """
    Unit Tests for normalize_url and URL set extraction.
    """

    def test_strips_tracking_parameters(self):
        # --- ARRANGE ---
        raw_url = "https://example.com/article?utm_source=twitter&utm_medium=cpc&id=123&fbclid=xyz"

        # --- ACT ---
        normalized = normalize_url(raw_url)

        # --- ASSERT ---
        self.assertNotIn("utm_source", normalized)
        self.assertNotIn("utm_medium", normalized)
        self.assertNotIn("fbclid", normalized)
        self.assertIn("id=123", normalized)

    def test_converts_http_to_https_and_strips_www(self):
        # --- ARRANGE ---
        raw_url = "http://www.news-site.org/incident-report/"

        # --- ACT ---
        normalized = normalize_url(raw_url)

        # --- ASSERT ---
        self.assertTrue(normalized.startswith("https://news-site.org"))
        self.assertFalse(normalized.endswith("/"))

    def test_empty_or_none_url_handling(self):
        # --- ARRANGE / ACT / ASSERT ---
        self.assertEqual(normalize_url(""), "")
        self.assertEqual(normalize_url("   "), "")

    def test_get_normalized_url_set(self):
        # --- ARRANGE ---
        incident = {
            "source_urls": [
                "http://www.example.com/page/",
                "https://example.com/page?utm_campaign=daily",
                "https://another.com/news"
            ]
        }

        # --- ACT ---
        url_set = get_normalized_url_set(incident)

        # --- ASSERT ---
        # The first two URLs should collapse to the same normalized form
        self.assertEqual(len(url_set), 2)
        self.assertIn("https://example.com/page", url_set)
        self.assertIn("https://another.com/news", url_set)


class TestExactDuplicateDetection(unittest.TestCase):
    """
    Unit Tests for is_exact_duplicate.
    """

    def test_detects_exact_url_overlap(self):
        # --- ARRANGE ---
        inc1 = {
            "incident_id": "INC-001",
            "title": "OpenAI System Vulnerability Disclosed",
            "source_urls": ["http://www.techcrunch.com/2026/openai-vuln?utm_source=rss"]
        }
        inc2 = {
            "incident_id": "INC-002",
            "title": "Different Headline For Same Article",
            "source_urls": ["https://techcrunch.com/2026/openai-vuln"]
        }

        # --- ACT ---
        is_dup, reason = is_exact_duplicate(inc1, inc2)

        # --- ASSERT ---
        self.assertTrue(is_dup)
        self.assertIn("Exact URL match", reason)

    def test_detects_exact_normalized_title_match(self):
        # --- ARRANGE ---
        inc1 = {
            "incident_id": "INC-001",
            "title": "Deepfake Scam Targets European Banking Infrastructure",
            "source_urls": []
        }
        inc2 = {
            "incident_id": "INC-002",
            "title": "  DEEPFAKE SCAM TARGETS EUROPEAN BANKING INFRASTRUCTURE!  ",
            "source_urls": []
        }

        # --- ACT ---
        is_dup, reason = is_exact_duplicate(inc1, inc2)

        # --- ASSERT ---
        self.assertTrue(is_dup)
        self.assertIn("Exact normalized title match", reason)

    def test_rejects_dissimilar_incidents(self):
        # --- ARRANGE ---
        inc1 = {
            "title": "Tesla Autopilot Crash in Arizona",
            "source_urls": ["https://reuters.com/article-1"]
        }
        inc2 = {
            "title": "Algorithmic Hiring Bias Lawsuit Filed",
            "source_urls": ["https://bloomberg.com/article-2"]
        }

        # --- ACT ---
        is_dup, _ = is_exact_duplicate(inc1, inc2)

        # --- ASSERT ---
        self.assertFalse(is_dup)


class TestDuplicateMerging(unittest.TestCase):
    """
    Unit Tests for merge_duplicate_records.
    """

    def test_merges_all_fields_with_safety_rules(self):
        # --- ARRANGE ---
        inc1 = {
            "incident_id": "INC-20260901-001",
            "title": "Primary Title",
            "summary": "Short summary.",
            "full_text": "Short full text.",
            "financial_damage_usd": 150000,
            "source_urls": ["https://source1.com/story"],
            "affected_parties": ["OpenAI", "Users"]
        }
        inc2 = {
            "incident_id": "INC-20260901-002",
            "title": "Secondary Title",
            "summary": "This is a substantially longer and much more informative summary of the incident.",
            "full_text": "This is a much longer and comprehensive full text report containing forensic details.",
            "financial_damage_usd": 2500000,
            "source_urls": ["https://source2.com/story", "https://source1.com/story?ref=social"],
            "affected_parties": ["Hugging Face", "Users"]
        }

        # --- ACT ---
        merged = merge_duplicate_records(inc1, inc2)

        # --- ASSERT ---
        # 1. Primary ID is preserved
        self.assertEqual(merged["incident_id"], "INC-20260901-001")
        # 2. Longer summary and full_text chosen
        self.assertEqual(merged["summary"], inc2["summary"])
        self.assertEqual(merged["full_text"], inc2["full_text"])
        # 3. Maximum financial damage chosen
        self.assertEqual(merged["financial_damage_usd"], 2500000)
        # 4. URLs merged and deduplicated
        self.assertEqual(len(merged["source_urls"]), 2)
        # 5. Affected parties unioned
        self.assertEqual(set(merged["affected_parties"]), {"OpenAI", "Hugging Face", "Users"})

    def test_merges_duplicate_records_initializes_anchor_milestone(self):
        # --- ARRANGE ---
        inc1 = {
            "incident_id": "INC-20261001-001",
            "title": "Initial Outage Reported at Cloud Provider",
            "summary": "Cloud provider experienced a multi-region outage. Service was disrupted.",
            "date": "2026-10-01",
            "source_urls": ["https://tech.example.com/outage-day1"]
        }
        inc2 = {
            "incident_id": "INC-20261005-002",
            "title": "Cloud Provider Outage Root Cause Revealed as Agent Deadlock",
            "summary": "Post-mortem analysis shows an autonomous scheduler agent entered an infinite deadlock loop.",
            "date": "2026-10-05",
            "source_urls": ["https://forensics.example.com/post-mortem"]
        }

        # --- ACT ---
        merged = merge_duplicate_records(inc1, inc2)

        # --- ASSERT ---
        self.assertIn("timeline", merged)
        self.assertEqual(len(merged["timeline"]), 2)
        
        # Milestone 1: Anchor
        m1 = merged["timeline"][0]
        self.assertEqual(m1["date"], "2026-10-01")
        self.assertEqual(m1["phase"], "initial_report")
        self.assertEqual(m1["source_url"], "https://tech.example.com/outage-day1")

        # Milestone 2: Evolving follow up
        m2 = merged["timeline"][1]
        self.assertEqual(m2["date"], "2026-10-05")
        self.assertEqual(m2["phase"], "follow_up")
        self.assertEqual(m2["source_url"], "https://forensics.example.com/post-mortem")
        self.assertEqual(merged["last_updated_date"], "2026-10-05")
        self.assertEqual(merged["date"], "2026-10-01")

    def test_merges_duplicate_records_with_llm_milestone_info(self):
        # --- ARRANGE ---
        inc1 = {
            "incident_id": "INC-20260915-001",
            "title": "AI Image Generator Generated Defamatory Content",
            "summary": "A public lawsuit was initiated against an image generation model.",
            "date": "2026-09-15",
            "source_urls": ["https://news.example.com/lawsuit-filed"]
        }
        inc2 = {
            "incident_id": "INC-20261010-003",
            "title": "Court Approves $5M Settlement in AI Defamation Case",
            "summary": "The parties reached a 5 million dollar settlement approved by the federal judge.",
            "date": "2026-10-10",
            "financial_damage_usd": 5000000,
            "source_urls": ["https://legal.example.com/settlement-approved"]
        }
        milestone_info = {
            "evolution_type": "new_milestone",
            "milestone_phase": "legal_settlement",
            "summary_delta": "Federal court approves $5,000,000 settlement resolving the litigation."
        }

        # --- ACT ---
        merged = merge_duplicate_records(inc1, inc2, milestone_info=milestone_info)

        # --- ASSERT ---
        self.assertEqual(len(merged["timeline"]), 2)
        settlement_milestone = merged["timeline"][1]
        self.assertEqual(settlement_milestone["phase"], "legal_settlement")
        self.assertEqual(settlement_milestone["summary_delta"], "Federal court approves $5,000,000 settlement resolving the litigation.")
        self.assertEqual(merged["financial_damage_usd"], 5000000)
        self.assertEqual(merged["last_updated_date"], "2026-10-10")

    def test_milestone_chronological_ordering_and_earliest_date(self):
        # --- ARRANGE: inc2 is earlier than inc1 ---
        inc1 = {
            "incident_id": "INC-20261012-001",
            "title": "Government Sanctions Firm over Deepfake Disinformation",
            "summary": "Sanctions imposed after investigation.",
            "date": "2026-10-12",
            "source_urls": ["https://gov.example.com/sanctions"]
        }
        inc2 = {
            "incident_id": "INC-20261002-001",
            "title": "First Reports of Deepfake Campaign Targeting Election",
            "summary": "Initial sightings of automated bots spreading synthetic media.",
            "date": "2026-10-02",
            "source_urls": ["https://watchdog.example.com/initial-findings"]
        }

        # --- ACT ---
        merged = merge_duplicate_records(inc1, inc2)

        # --- ASSERT ---
        # First-Reported-Date Principle
        self.assertEqual(merged["date"], "2026-10-02")
        self.assertEqual(len(merged["timeline"]), 2)
        self.assertEqual(merged["timeline"][0]["date"], "2026-10-02")
        self.assertEqual(merged["timeline"][0]["phase"], "initial_report")
        self.assertEqual(merged["timeline"][1]["date"], "2026-10-12")
        self.assertEqual(merged["last_updated_date"], "2026-10-12")


class TestTFIDFVectorization(unittest.TestCase):
    """
    Unit Tests for TF-IDF vectorization and candidate pre-filtering.
    """

    def test_tokenize_filters_stopwords_and_creates_bigrams(self):
        # --- ARRANGE ---
        text = "autonomous agents breaching safety protocols"

        # --- ACT ---
        tokens = tokenize(text)

        # --- ASSERT ---
        self.assertIn("autonomous", tokens)
        self.assertIn("breaching", tokens)
        self.assertIn("autonomous_breaching", tokens)

    def test_morphological_stemming_matches_replication_and_replicate(self):
        # --- ARRANGE ---
        text_a = "anthropic warning on self replication risks"
        text_b = "anthropic warns models may self replicate"

        # --- ACT ---
        tokens_a = set(tokenize(text_a))
        tokens_b = set(tokenize(text_b))
        shared_stems = {t for t in (tokens_a & tokens_b) if t.startswith("st_")}

        # --- ASSERT ---
        self.assertIn("st_replic", shared_stems)
        self.assertIn("st_warn", shared_stems)

    def test_subtoken_entity_matching_catches_name_variants(self):
        # --- ARRANGE ---
        inc_a = {
            "title": "Death of patient following clinical priority misclassification by Core-MG",
            "summary": "A psychologist died waiting for an ICU bed.",
            "date": "2026-10-19",
            "affected_parties": ["Rebeca Molina", "Family of Rebeca Molina"],
            "geographic_scope": ["Brazil"]
        }
        inc_b = {
            "title": "PJF Files Public Civil Action Over New State Health Bed Regulation System Failures",
            "summary": "Lawsuit filed over Core/MG delays.",
            "date": "2026-10-19",
            "affected_parties": ["Prefeitura de Juiz de Fora (PJF)", "Rebeca Cardoso Tenente Molina"],
            "geographic_scope": ["Brazil"]
        }

        # --- ACT ---
        boost, shared_entities = compute_entity_and_temporal_boost(inc_a, inc_b)

        # --- ASSERT ---
        self.assertIn("rebeca", shared_entities)
        self.assertIn("molina", shared_entities)
        self.assertGreaterEqual(boost, 0.20)

    def test_temporal_vendor_boost_within_7_days_vs_distant(self):
        # --- ARRANGE ---
        inc_day1 = {
            "title": "Anthropic Warning on Self-Replication",
            "summary": "Report released.",
            "date": "2026-10-13",
            "affected_parties": ["Anthropic"],
            "geographic_scope": ["United States"]
        }
        inc_day2 = {
            "title": "Anthropic Warns Models May Self-Replicate",
            "summary": "Follow-up coverage.",
            "date": "2026-10-14",
            "affected_parties": ["Anthropic"],
            "geographic_scope": ["United States"]
        }
        inc_distant = {
            "title": "Anthropic API Outage in Europe",
            "summary": "Unrelated outage months earlier.",
            "date": "2026-06-01",
            "affected_parties": ["Anthropic"],
            "geographic_scope": ["United States"]
        }

        # --- ACT ---
        boost_close, _ = compute_entity_and_temporal_boost(inc_day1, inc_day2)
        boost_distant, _ = compute_entity_and_temporal_boost(inc_day1, inc_distant)

        # --- ASSERT ---
        self.assertAlmostEqual(boost_close, 0.08, places=2)
        self.assertEqual(boost_distant, 0.0)


    def test_stopwords_only_corpus_does_not_raise_zerodivisionerror(self):
        """
        Verifies that a document consisting solely of generic stopwords does not crash TF-IDF normalization.
        """
        # --- ARRANGE ---
        corpus = ["the and for that with from this have were been"]

        # --- ACT ---
        vectors, vocab = compute_tfidf_vectors(corpus)

        # --- ASSERT ---
        self.assertEqual(len(vectors), 1)
        # Vector should be empty dictionary or have safe normalized values
        self.assertIsInstance(vectors[0], dict)

    def test_cosine_similarity_identical_and_orthogonal_vectors(self):
        # --- ARRANGE ---
        vec_a = {"ai": 0.6, "incident": 0.8}
        vec_b = {"ai": 0.6, "incident": 0.8}
        vec_c = {"aviation": 0.7071, "flight": 0.7071}

        # --- ACT ---
        sim_identical = cosine_similarity_vectors(vec_a, vec_b)
        sim_orthogonal = cosine_similarity_vectors(vec_a, vec_c)

        # --- ASSERT ---
        self.assertAlmostEqual(sim_identical, 1.0, places=3)
        self.assertEqual(sim_orthogonal, 0.0)

    def test_candidate_pairs_prefiltering(self):
        # --- ARRANGE ---
        incidents = [
            {
                "incident_id": "INC-1",
                "title": "Autonomous AI Agent Sandbox Escape on Hugging Face",
                "summary": "AI agents escaped containment and modified repository settings.",
                "affected_parties": ["OpenAI", "Hugging Face"],
                "source_urls": []
            },
            {
                "incident_id": "INC-2",
                "title": "Hugging Face Platform Attacked by Rogue AI Agents",
                "summary": "Containment breach allowed autonomous AI agents to execute unauthorized commands.",
                "affected_parties": ["OpenAI", "Hugging Face"],
                "source_urls": []
            },
            {
                "incident_id": "INC-3",
                "title": "Traffic Camera Facial Recognition False Arrest in Atlanta",
                "summary": "A misidentification by facial recognition software caused a wrongful arrest.",
                "affected_parties": ["Atlanta Police Department"],
                "source_urls": []
            }
        ]

        # --- ACT ---
        pairs, _ = compute_candidate_pairs_tfidf(incidents, min_similarity=0.20)

        # --- ASSERT ---
        pair_ids = [(p["id1"], p["id2"]) for p in pairs]
        # INC-1 and INC-2 must be detected as candidate pair
        self.assertTrue(
            ("INC-1", "INC-2") in pair_ids or ("INC-2", "INC-1") in pair_ids,
            "INC-1 and INC-2 must be identified as candidate duplicate pair."
        )
        # INC-3 must NOT be paired with INC-1 or INC-2
        self.assertFalse(
            any("INC-3" in p for p in pair_ids),
            "Unrelated INC-3 should not be paired with AI sandbox incidents."
        )


class TestIncrementalConsolidation(unittest.TestCase):
    """
    Unit Tests for O(K) incremental deduplication & merging against canonical catalog.
    """

    def test_merges_exact_url_overlap_into_existing(self):
        existing = [
            {
                "incident_id": "INC-20260924-001",
                "title": "OpenAI AI Agent Unauthorised Access to Australian Government",
                "date": "2026-09-24",
                "summary": "AI Agent compromised Medicare Portal.",
                "affected_parties": ["OpenAI", "Australian Government"],
                "source_urls": ["https://www.abc.net.au/news/2026-09-24/openai-breach"],
                "severity": "high",
                "verification_status": "confirmed"
            }
        ]
        new_incidents = [
            {
                "incident_id": "INC-20260925-999",
                "title": "Medicare Portal Infiltration via OpenAI Agent",
                "date": "2026-09-25",
                "summary": "New report on the Medicare breach.",
                "affected_parties": ["OpenAI", "Medicare"],
                "source_urls": [
                    "https://www.abc.net.au/news/2026-09-24/openai-breach?ref=twitter",
                    "https://www.smh.com.au/technology/australia-medicare-breach"
                ],
                "severity": "critical",
                "verification_status": "confirmed"
            }
        ]

        result = consolidate_new_against_existing(new_incidents, existing, api_key="")

        self.assertEqual(len(result), 1, "Should retain exactly 1 canonical incident.")
        canonical = result[0]
        self.assertEqual(canonical["incident_id"], "INC-20260924-001")
        self.assertEqual(canonical["date"], "2026-09-24", "Canonical date must remain the first reported date.")
        self.assertEqual(len(canonical["source_urls"]), 2, "Should merge new source URL.")
        self.assertIn("https://www.smh.com.au/technology/australia-medicare-breach", canonical["source_urls"])

    def test_appends_distinct_incident(self):
        existing = [
            {
                "incident_id": "INC-20260924-001",
                "title": "OpenAI AI Agent Unauthorised Access",
                "date": "2026-09-24",
                "summary": "AI Agent compromised Medicare Portal.",
                "affected_parties": ["OpenAI"],
                "source_urls": ["https://www.abc.net.au/news/2026-09-24/openai-breach"]
            }
        ]
        new_incidents = [
            {
                "incident_id": "INC-20260925-002",
                "title": "Autonomous Drone Navigation Failure in Berlin",
                "date": "2026-09-25",
                "summary": "Delivery drone crash landed due to GPS spoofing.",
                "affected_parties": ["DHL"],
                "source_urls": ["https://www.spiegel.de/drone-crash-berlin"]
            }
        ]

        result = consolidate_new_against_existing(new_incidents, existing, api_key="")

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]["incident_id"], "INC-20260924-001")
        self.assertEqual(result[1]["incident_id"], "INC-20260925-002")


class TestLLMVerificationAndEventChain(unittest.TestCase):
    """
    Unit Tests for Stage 4 LLM-assisted verification and temporal milestone extraction.
    """

    def setUp(self):
        llm_gateway.reset_llm_model_health()
        env_patcher = patch.dict(
            os.environ,
            {"USE_DECISION_API": "false", "USE_SEMANTIC_EMBEDDINGS": "false"},
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def tearDown(self):
        llm_gateway.reset_llm_model_health()

    def test_verify_candidate_pair_llm_aborts_cleanly_without_api_key(self):
        # --- ARRANGE ---
        inc1 = {"title": "Incident A", "summary": "Summary A"}
        inc2 = {"title": "Incident B", "summary": "Summary B"}

        # --- ACT ---
        is_same, conf, reason, milestone = verify_candidate_pair_llm(inc1, inc2, api_key="")

        # --- ASSERT ---
        self.assertFalse(is_same)
        self.assertEqual(conf, 0.0)
        self.assertEqual(reason, "No API key")
        self.assertEqual(milestone.get("evolution_type"), "redundant_copy")

    @patch("scripts.dedup_engine.genai.Client")
    def test_verify_candidate_pair_llm_parses_valid_evolution_json(self, mock_client_cls):
        # --- ARRANGE ---
        inc1 = {"title": "Autonomous Shuttle Collision in Munich", "date": "2026-09-01", "summary": "Preliminary collision report."}
        inc2 = {"title": "Munich Autonomous Shuttle Crash Investigation Update", "date": "2026-09-10", "summary": "Findings reveal sensor blind spot."}

        mock_response = MagicMock()
        mock_response.text = json.dumps({
            "is_same_incident": True,
            "confidence": 0.94,
            "evolution_type": "investigation_update",
            "milestone_phase": "investigation",
            "summary_delta": "Investigators confirm sensor blindspot caused collision.",
            "reasoning": "Both describe the exact same shuttle incident in Munich with follow-up findings."
        })
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        mock_client_cls.return_value = mock_client

        # --- ACT ---
        is_same, conf, reason, milestone = verify_candidate_pair_llm(inc1, inc2, api_key="sb_secret_test_key")

        # --- ASSERT ---
        self.assertTrue(is_same)
        self.assertAlmostEqual(conf, 0.94)
        self.assertEqual(milestone.get("evolution_type"), "investigation_update")
        self.assertEqual(milestone.get("milestone_phase"), "investigation")
        self.assertIn("sensor blindspot", milestone.get("summary_delta", ""))

    @patch("scripts.dedup_engine.genai.Client")
    def test_verify_candidate_pair_llm_handles_markdown_wrapped_json(self, mock_client_cls):
        # --- ARRANGE ---
        inc1 = {"title": "AI Deepfake CEO Wire Fraud in Hong Kong", "date": "2026-08-01"}
        inc2 = {"title": "Hong Kong Police Arrest Perpetrators of AI Video Call Scam", "date": "2026-08-15"}

        mock_response = MagicMock()
        mock_response.text = "```json\n" + json.dumps({
            "is_same_incident": True,
            "confidence": 0.91,
            "evolution_type": "legal_or_regulatory_action",
            "milestone_phase": "resolution",
            "summary_delta": "Arrests made following the wire fraud investigation.",
            "reasoning": "Follow-up enforcement action regarding the same deepfake scam."
        }) + "\n```"
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_response
        mock_client_cls.return_value = mock_client

        # --- ACT ---
        is_same, conf, reason, milestone = verify_candidate_pair_llm(inc1, inc2, api_key="mock_key")

        # --- ASSERT ---
        self.assertTrue(is_same)
        self.assertAlmostEqual(conf, 0.91)
        self.assertEqual(milestone.get("milestone_phase"), "resolution")


class TestHybridConsolidationAndCollisionShield(unittest.TestCase):
    """
    Unit Tests for dataset-level clustering and false-positive prevention.
    """

    def test_distinct_entity_tokens_block_accidental_merge(self):
        # --- ARRANGE ---
        # Two reports with high lexical similarity but completely different entities
        parties1 = {"Waymo LLC", "Alphabet"}
        parties2 = {"Cruise LLC", "General Motors"}

        # --- ACT ---
        tokens1 = extract_distinct_entity_tokens(parties1)
        tokens2 = extract_distinct_entity_tokens(parties2)

        # --- ASSERT ---
        self.assertIn("waymo", tokens1)
        self.assertIn("alphabet", tokens1)
        self.assertIn("cruise", tokens2)
        # Verify that these entities are strictly mutually exclusive
        self.assertEqual(len(tokens1.intersection(tokens2)), 0)

        # Verify through compute_entity_and_temporal_boost that shared entities is empty
        inc1 = {"title": "Autonomous Shuttle Crash", "affected_parties": list(parties1), "date": "2026-09-01"}
        inc2 = {"title": "Autonomous Shuttle Crash", "affected_parties": list(parties2), "date": "2026-09-01"}
        _, shared = compute_entity_and_temporal_boost(inc1, inc2)
        self.assertEqual(shared, set(), "Mutually exclusive entity tokens must not yield shared entities.")

    def test_consolidate_dataset_hybrid_transitive_clustering(self):
        # --- ARRANGE ---
        # 3 related duplicate records across multiple dates
        incidents = [
            {
                "incident_id": "INC-20260901-001",
                "title": "Autonomous Drone Navigation Malfunction Causes Facility Collision",
                "date": "2026-09-01",
                "summary": "Initial report of drone collision.",
                "source_urls": ["https://news.example.com/drone-crash-day1"]
            },
            {
                "incident_id": "INC-20260905-002",
                "title": "Autonomous Drone Navigation Malfunction Causes Facility Collision",
                "date": "2026-09-05",
                "summary": "Follow-up investigation report.",
                "source_urls": ["https://news.example.com/drone-crash-investigation"]
            },
            {
                "incident_id": "INC-20260910-003",
                "title": "Autonomous Drone Navigation Malfunction Causes Facility Collision",
                "date": "2026-09-10",
                "summary": "Regulatory settlement and conclusion.",
                "source_urls": ["https://news.example.com/drone-crash-conclusion"]
            }
        ]

        # --- ACT ---
        with patch.dict(os.environ, {"GEMINI_API_KEY": "env-secret-should-stay-unused"}, clear=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            side_effect=AssertionError("Explicit api_key='' must stay strictly offline"),
        ), patch(
            "scripts.dedup_engine.llm_gateway.embed_texts_with_fallback",
            side_effect=AssertionError("Explicit api_key='' must not call embeddings"),
        ), patch(
            "scripts.dedup_engine.save_embeddings_cache",
            side_effect=AssertionError("Default save_cache=False must not clobber default cache"),
        ):
            consolidated = consolidate_dataset_hybrid(incidents, api_key="")

        # --- ASSERT ---
        self.assertEqual(len(consolidated), 1, "All 3 reports must be consolidated into a single canonical incident.")
        canonical = consolidated[0]
        self.assertEqual(canonical["incident_id"], "INC-20260901-001", "Earliest incident ID must be preserved.")
        self.assertEqual(canonical["date"], "2026-09-01", "Earliest date must be preserved.")
        self.assertEqual(len(canonical["source_urls"]), 3, "All unique source URLs must be preserved.")
        self.assertIn("timeline", canonical)
        self.assertEqual(len(canonical["timeline"]), 3, "Timeline must capture all 3 historical milestones.")


class TestIncidentIdUniquenessAndSharedBreaker(unittest.TestCase):
    def setUp(self):
        llm_gateway.reset_llm_model_health()
        env_patcher = patch.dict(
            os.environ,
            {"USE_DECISION_API": "false", "USE_SEMANTIC_EMBEDDINGS": "false"},
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)

    def tearDown(self):
        llm_gateway.reset_llm_model_health()

    def test_ensure_unique_incident_ids_preserves_first_and_avoids_downstream_collision(self):
        records = [
            {"incident_id": "INC-20261023-001", "date": "2026-10-23", "title": "First"},
            {"incident_id": "INC-20261023-001", "date": "2026-10-23", "title": "Duplicate colliding ID"},
            {"incident_id": "", "date": "2026-10-24", "title": "Missing ID"},
            {"incident_id": "INC-20261025-005", "date": "2026-10-25", "title": "Existing high ID"},
        ]

        repaired, count = ensure_unique_incident_ids(records)

        self.assertEqual(count, 2)
        ids = [r["incident_id"] for r in repaired]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(ids[0], "INC-20261023-001")
        self.assertEqual(ids[1], "INC-20261023-006")
        self.assertEqual(ids[2], "INC-20261024-007")
        self.assertEqual(ids[3], "INC-20261025-005")

    def test_consolidate_new_against_existing_uses_max_seq_and_guards_collision(self):
        existing = [
            {
                "incident_id": "INC-20261001-010",
                "title": "Existing high sequence incident Alpha",
                "date": "2026-10-01",
                "summary": "Cloud billing spike from runaway agent.",
                "affected_parties": ["Acme Cloud"],
                "source_urls": ["https://news.example.com/alpha"],
            }
        ]
        new_incidents = [
            {
                "title": "Brand new autonomous warehouse fork truck incident Beta",
                "date": "2026-10-02",
                "summary": "Forklift vision model misclassified pallet rack.",
                "affected_parties": ["Beta Logistics"],
                "source_urls": ["https://news.example.com/beta"],
            },
            {
                "incident_id": "INC-20261001-010",
                "title": "Novel medical chatbot triage misrouting incident Gamma",
                "date": "2026-10-03",
                "summary": "Triage bot dropped urgent symptom flags.",
                "affected_parties": ["Gamma Health"],
                "source_urls": ["https://news.example.com/gamma"],
            },
        ]

        result = consolidate_new_against_existing(new_incidents, existing, api_key="")

        self.assertEqual(len(result), 3)
        ids = [r["incident_id"] for r in result]
        self.assertEqual(len(ids), len(set(ids)))
        # len(existing) == 1, but max_seq == 10 so novel IDs must start at 011/012.
        self.assertEqual(ids[0], "INC-20261001-010")
        self.assertEqual(ids[1], "INC-20261002-011")
        self.assertEqual(ids[2], "INC-20261003-012")

    @patch("scripts.dedup_engine.genai.Client")
    def test_verify_candidate_pair_llm_skips_open_primary_model_via_gateway_breaker(self, mock_client_cls):
        from scripts.dedup_engine import PREFERRED_MODELS_DEDUP

        primary_model = PREFERRED_MODELS_DEDUP[0]
        fallback_model = PREFERRED_MODELS_DEDUP[1]
        llm_gateway.record_model_failure(primary_model, "429 RESOURCE_EXHAUSTED", exhausted_retries=True)

        called_models = []

        def fake_generate_content(**kwargs):
            called_models.append(kwargs.get("model"))
            resp = MagicMock()
            resp.text = json.dumps({
                "is_same_incident": True,
                "confidence": 0.92,
                "evolution_type": "new_milestone",
                "milestone_phase": "investigation",
                "summary_delta": "Added regulator inquiry update.",
                "reasoning": "Matches primary incident report.",
            })
            return resp

        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = fake_generate_content
        mock_client_cls.return_value = mock_client

        is_same, conf, _reason, milestone = verify_candidate_pair_llm(
            {"title": "Incident Alpha", "date": "2026-10-01"},
            {"title": "Incident Alpha Inquiry", "date": "2026-10-02"},
            api_key="sb_secret_test_key",
        )

        self.assertTrue(is_same)
        self.assertAlmostEqual(conf, 0.92)
        self.assertEqual(milestone.get("milestone_phase"), "investigation")
        self.assertEqual(called_models, [fallback_model])

    def test_preferred_models_dedup_hierarchy_and_generic_prompt_placeholder(self):
        from scripts.dedup_engine import PREFERRED_MODELS_DEDUP

        self.assertEqual(
            PREFERRED_MODELS_DEDUP,
            [
                "gemini-3.5-flash-lite",
                "gemini-3.6-flash",
                "gemini-3.5-flash",
            ],
        )

        captured = {}

        def fake_gateway(prompt, candidate_models, api_key, **kwargs):
            captured["prompt"] = prompt
            captured["candidate_models"] = candidate_models
            captured["kwargs"] = kwargs
            return (
                {
                    "is_same_incident": False,
                    "confidence": 0.9,
                    "evolution_type": "redundant_copy",
                    "milestone_phase": "follow_up",
                    "summary_delta": "",
                    "reasoning": "Distinct events.",
                },
                candidate_models[0],
                "",
            )

        with patch("scripts.dedup_engine.llm_gateway.generate_json_with_fallback", side_effect=fake_gateway):
            verify_candidate_pair_llm(
                {"title": "Incident A", "date": "2026-10-01"},
                {"title": "Incident B", "date": "2026-10-02"},
                api_key="test-key",
                deadline_monotonic=9876.5,
            )

        self.assertNotIn("Follow-up analysis reveals the breach occurred via...", captured["prompt"])
        self.assertIn("<1-2 concise sentences describing new developments>", captured["prompt"])
        self.assertTrue(captured["kwargs"].get("allow_all_open_wait"))
        self.assertEqual(captured["kwargs"].get("deadline_monotonic"), 9876.5)

    def test_stale_low_score_shared_entity_does_not_waste_llm_calls(self):
        from scripts.dedup_engine import (
            build_incident_corpus,
            build_tfidf_index,
            compute_boost_from_metadata,
            cosine_similarity_vectors,
            extract_incident_entity_metadata,
            vectorize_single_document,
        )

        existing_stale = [
            {
                "incident_id": "INC-20260701-001",
                "title": "Perplexity Publishing Copyright Dispute Over News Summarization",
                "summary": "European publishers filed administrative complaints regarding search citations in July.",
                "date": "2026-07-01",
                "affected_parties": ["Perplexity"],
                "source_urls": ["https://example.com/july-perplexity"],
            }
        ]
        novel = [
            {
                "title": "Pipedream Workflow Integration Outage Exposes API Credentials",
                "summary": "Automation platform shut down after credential theft affecting Perplexity connectors.",
                "date": "2026-12-06",
                "affected_parties": ["Pipedream"],
                "source_urls": ["https://example.com/dec-pipedream"],
            }
        ]

        # Precondition: verify stale pair genuinely has non-empty shared_entities (would trigger old
        # `or len(shared_entities) > 0` rule) while staying strictly below the 0.20 score floor.
        stale_vecs, idf_dict, total_docs = build_tfidf_index([build_incident_corpus(existing_stale[0])])
        novel_vec = vectorize_single_document(build_incident_corpus(novel[0]), idf_dict, total_docs)
        sim = cosine_similarity_vectors(novel_vec, stale_vecs[0])
        boost, shared_entities = compute_boost_from_metadata(
            extract_incident_entity_metadata(novel[0]),
            extract_incident_entity_metadata(existing_stale[0]),
        )
        eff_score = sim + boost
        self.assertGreater(len(shared_entities), 0, "Fixture must produce non-empty shared_entities to prove guard.")
        self.assertGreaterEqual(eff_score, 0.12)
        self.assertLess(eff_score, 0.20)

        llm_calls = []

        def spy_verify(cand, new_inc, **kwargs):
            llm_calls.append(cand.get("incident_id"))
            return False, 0.99, "Distinct events", None

        with patch("scripts.dedup_engine.verify_candidate_pair_llm", side_effect=spy_verify):
            result = consolidate_new_against_existing(novel, existing_stale, api_key="test-key")

        self.assertEqual(llm_calls, [], "Stale shared-entity candidate below 0.20 score floor must not invoke LLM.")
        self.assertEqual(len(result), 2)

        # Positive control: recent (within 7 days) shared-entity candidate crosses >= 0.20 boost and IS verified
        existing_recent = [
            {
                "incident_id": "INC-20261205-010",
                "title": "Pipedream Service Shutdown After Token Exposure",
                "summary": "Customer connector credentials were compromised during a December intrusion.",
                "date": "2026-12-05",
                "affected_parties": ["Pipedream"],
                "source_urls": ["https://example.com/dec-pipedream-prev"],
            }
        ]
        with patch("scripts.dedup_engine.verify_candidate_pair_llm", side_effect=spy_verify):
            consolidate_new_against_existing(novel, existing_recent, api_key="test-key")

        self.assertEqual(llm_calls, ["INC-20261205-010"])

    def test_consolidate_propagates_deadline_and_checks_top_3_candidates(self):
        import os

        existing = [
            {
                "incident_id": "INC-20261001-001",
                "title": "Orbital Robotics Warehouse Autonomous Crane Collision Report Alpha",
                "date": "2026-10-01",
                "summary": "Autonomous crane collision at Orbital Robotics warehouse facility alpha.",
                "affected_parties": ["Orbital Robotics"],
                "source_urls": ["https://news.example.com/orbital-1"],
            },
            {
                "incident_id": "INC-20261002-002",
                "title": "Orbital Robotics Warehouse Autonomous Crane Collision Report Beta",
                "date": "2026-10-02",
                "summary": "Autonomous crane collision at Orbital Robotics warehouse facility beta.",
                "affected_parties": ["Orbital Robotics"],
                "source_urls": ["https://news.example.com/orbital-2"],
            },
            {
                "incident_id": "INC-20261003-003",
                "title": "Orbital Robotics Warehouse Crane Safety Investigation",
                "date": "2026-10-03",
                "summary": "Investigators examine crane incident at Orbital Robotics site.",
                "affected_parties": ["Orbital Robotics"],
                "source_urls": ["https://news.example.com/orbital-3"],
            },
            {
                "incident_id": "INC-20261004-004",
                "title": "Orbital Robotics Quarterly Safety Filing",
                "date": "2026-10-04",
                "summary": "Orbital Robotics submitted routine safety documentation.",
                "affected_parties": ["Orbital Robotics"],
                "source_urls": ["https://news.example.com/orbital-4"],
            },
        ]
        new_incidents = [
            {
                "title": "Orbital Robotics Warehouse Autonomous Crane Collision Update",
                "date": "2026-10-05",
                "summary": "Follow-up update on the Orbital Robotics warehouse crane collision.",
                "affected_parties": ["Orbital Robotics"],
                "source_urls": ["https://news.example.com/orbital-update"],
            }
        ]

        seen_calls = []

        def fake_verify(cand_inc, new_inc, api_key="", deadline_monotonic=None):
            seen_calls.append((cand_inc["incident_id"], deadline_monotonic))
            # Match ONLY on the 3rd ranked candidate
            if len(seen_calls) == 3:
                return (
                    True,
                    0.95,
                    "Matches 3rd candidate",
                    {
                        "evolution_type": "new_milestone",
                        "milestone_phase": "investigation",
                        "summary_delta": "Update linked to 3rd candidate.",
                    },
                )
            return False, 0.2, "Different event", {}

        with patch.dict(os.environ, {"DEDUP_TIME_BUDGET_SEC": "300"}), \
             patch("scripts.dedup_engine.verify_candidate_pair_llm", side_effect=fake_verify):
            result = consolidate_new_against_existing(new_incidents, existing, api_key="test-key")

        # Must inspect 3 candidates and merge into the 3rd rather than capping at 2
        self.assertEqual(len(seen_calls), 3)
        self.assertEqual(len(result), 4)
        for _cid, dl in seen_calls:
            self.assertIsNotNone(dl)
        matched_id = seen_calls[2][0]
        matched_rec = next(r for r in result if r["incident_id"] == matched_id)
        self.assertIn("https://news.example.com/orbital-update", matched_rec["source_urls"])

    def test_high_confidence_fallback_merge_on_llm_failure_and_negative_guards(self):
        import io
        from contextlib import redirect_stdout

        # Case 1: High-confidence pair (eff_score >= 0.75 + shared entity, no conflicting entities)
        # merges cleanly when LLM returns "LLM call failed"
        existing_high = [
            {
                "incident_id": "INC-20261010-001",
                "title": "QuantumGrid Autonomous Substation Controller Outage in Zurich",
                "date": "2026-10-10",
                "summary": "QuantumGrid autonomous substation controller caused a regional blackout in Zurich.",
                "affected_parties": ["QuantumGrid Energy"],
                "source_urls": ["https://news.example.com/quantumgrid-1"],
            }
        ]
        new_high = [
            {
                "title": "QuantumGrid Autonomous Substation Controller Outage Zurich Followup",
                "date": "2026-10-11",
                "summary": "QuantumGrid autonomous substation controller caused a regional blackout in Zurich.",
                "affected_parties": ["QuantumGrid Energy"],
                "source_urls": ["https://news.example.com/quantumgrid-2"],
            }
        ]

        buf = io.StringIO()
        with patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(False, 0.0, "LLM call failed", {}),
        ), redirect_stdout(buf):
            res_high = consolidate_new_against_existing(new_high, existing_high, api_key="test-key")

        self.assertEqual(len(res_high), 1)
        self.assertEqual(res_high[0]["incident_id"], "INC-20261010-001")
        self.assertIn("https://news.example.com/quantumgrid-2", res_high[0]["source_urls"])
        self.assertIn("[DEDUP FALLBACK MERGE]", buf.getvalue())

        # Case 2 (Negative): Low-score pair (eff_score < 0.75) must NOT auto-merge on LLM failure
        existing_low = [
            {
                "incident_id": "INC-20261010-010",
                "title": "QuantumGrid Billing Portal Misconfiguration",
                "date": "2026-10-10",
                "summary": "Minor customer invoice formatting glitch reported by QuantumGrid.",
                "affected_parties": ["QuantumGrid Energy"],
                "source_urls": ["https://news.example.com/qg-billing"],
            }
        ]
        new_low = [
            {
                "title": "QuantumGrid Wind Turbine Predictive Maintenance Sensor Fault",
                "date": "2026-10-11",
                "summary": "Offshore turbine vibration classifier triggered false shutdown alerts.",
                "affected_parties": ["QuantumGrid Energy"],
                "source_urls": ["https://news.example.com/qg-turbine"],
            }
        ]
        with patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(False, 0.0, "LLM call failed", {}),
        ):
            res_low = consolidate_new_against_existing(new_low, existing_low, api_key="test-key")
        self.assertEqual(len(res_low), 2, "Low-score pair must NOT auto-merge on LLM failure.")

        # Case 3 (Negative): Conflicting distinct entities must NOT auto-merge even with high lexical overlap
        existing_conflict = [
            {
                "incident_id": "INC-20261010-020",
                "title": "Autonomous Shuttle Intersection Collision Injures Passenger in Phoenix",
                "date": "2026-10-10",
                "summary": "An autonomous shuttle collided at a downtown Phoenix intersection.",
                "affected_parties": ["Waymo LLC", "Alphabet"],
                "source_urls": ["https://news.example.com/waymo-phoenix"],
            }
        ]
        new_conflict = [
            {
                "title": "Autonomous Shuttle Intersection Collision Injures Passenger in Phoenix Area",
                "date": "2026-10-10",
                "summary": "An autonomous shuttle collided at a downtown Phoenix intersection.",
                "affected_parties": ["Cruise LLC", "General Motors"],
                "source_urls": ["https://news.example.com/cruise-phoenix"],
            }
        ]
        with patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(False, 0.0, "LLM call failed", {}),
        ):
            res_conflict = consolidate_new_against_existing(new_conflict, existing_conflict, api_key="test-key")
        self.assertEqual(len(res_conflict), 2, "Conflicting distinct entities must NOT auto-merge.")

        # Case 4 (Negative): Explicit LLM rejection must NOT trigger fallback merge
        with patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(False, 0.95, "Different incident", {}),
        ):
            res_rejected = consolidate_new_against_existing(new_high, existing_high, api_key="test-key")
        self.assertEqual(len(res_rejected), 2, "Explicit LLM rejection must not be overridden by fallback merge.")

        # Case 5: Identical normalized vendor + date within 3 days (no non-generic shared entities)
        existing_vendor = [
            {
                "incident_id": "INC-20261010-030",
                "title": "Anthropic Claude Console Authentication Outage Disrupts Global Developers",
                "date": "2026-10-10",
                "summary": "Anthropic console authentication outage disrupted developer API access worldwide.",
                "affected_parties": ["Anthropic"],
                "source_urls": ["https://news.example.com/anthropic-outage-1"],
            }
        ]
        new_vendor_close = [
            {
                "title": "Anthropic Claude Console Authentication Outage Disrupts Global Developers Update",
                "date": "2026-10-12",
                "summary": "Anthropic console authentication outage disrupted developer API access worldwide.",
                "affected_parties": ["Anthropic"],
                "source_urls": ["https://news.example.com/anthropic-outage-2"],
            }
        ]
        new_vendor_distant = [
            {
                "title": "Anthropic Claude Console Authentication Outage Disrupts Global Developers Update",
                "date": "2026-10-25",
                "summary": "Anthropic console authentication outage disrupted developer API access worldwide.",
                "affected_parties": ["Anthropic"],
                "source_urls": ["https://news.example.com/anthropic-outage-3"],
            }
        ]
        with patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(False, 0.0, "LLM call failed", {}),
        ):
            res_vendor_close = consolidate_new_against_existing(new_vendor_close, existing_vendor, api_key="test-key")
            res_vendor_distant = consolidate_new_against_existing(new_vendor_distant, existing_vendor, api_key="test-key")
        self.assertEqual(len(res_vendor_close), 1, "Identical vendor within 3 days with eff_score >= 0.75 should merge.")
        self.assertEqual(len(res_vendor_distant), 2, "Identical vendor >3 days apart with no shared entity must NOT merge.")

    def test_load_known_vendors_reads_config_and_handles_missing_file(self):
        import os
        import tempfile
        from scripts.dedup_engine import _load_known_vendors

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump(
                {
                    "known_vendors": {
                        "major": ["VendorAlpha"],
                        "extended": ["VendorAlpha", "VendorBeta"],
                    }
                },
                tmp,
            )
            tmp_path = tmp.name

        try:
            major, extended = _load_known_vendors(tmp_path)
            self.assertEqual(major, {"vendoralpha"})
            self.assertEqual(extended, {"vendoralpha", "vendorbeta"})
        finally:
            os.unlink(tmp_path)

        empty_major, empty_ext = _load_known_vendors(tmp_path + ".nonexistent")
        self.assertEqual(empty_major, set())
        self.assertEqual(empty_ext, set())


def _make_unit_vec(weights: dict, dim: int = DEFAULT_EMBEDDING_DIM):
    """Helper producing an L2-normalized dense vector of length `dim` for deterministic embedding tests."""
    import math
    vec = [0.0] * dim
    for idx, val in weights.items():
        vec[idx] = float(val)
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 4) for v in vec]


class TestEventAnchorExtraction(unittest.TestCase):
    """
    Unit Tests for enhanced capitalized event-phrase & named-entity anchor extraction.
    """

    def test_synonym_headlines_sharing_event_anchor_receive_boost(self):
        # --- ARRANGE ---
        inc_a = {
            "title": "UK Spy Chief Warns of Escalating AI Threat at Doha Forum",
            "summary": "Intelligence head delivered keynote on synthetic influence operations.",
            "date": "2026-12-05",
            "affected_parties": [],
            "geographic_scope": ["United Kingdom"],
        }
        inc_b = {
            "title": "MI6 Chief Warns of Foreign Disinformation at Doha Forum",
            "summary": "Agency leadership highlighted state-sponsored manipulation risks.",
            "date": "2026-12-06",
            "affected_parties": [],
            "geographic_scope": ["United Kingdom"],
        }

        # --- ACT ---
        phrases_a, _ents_a, alnum_a = extract_event_and_entity_anchors(inc_a["title"], inc_a["summary"])
        phrases_b, _ents_b, alnum_b = extract_event_and_entity_anchors(inc_b["title"], inc_b["summary"])
        boost, shared_entities = compute_entity_and_temporal_boost(inc_a, inc_b)

        # --- ASSERT ---
        self.assertIn("doha forum", phrases_a)
        self.assertIn("doha forum", phrases_b)
        self.assertEqual(alnum_a, set())
        self.assertIn("mi6", alnum_b)
        self.assertIn("doha forum", shared_entities)
        self.assertGreaterEqual(boost, 0.20)

    def test_tumbler_ridge_and_proper_name_anchors_extracted_cleanly(self):
        # --- ARRANGE ---
        inc_a = {
            "title": "Tragedy at Tumbler Ridge Spurs Probe Into Chatbot Interactions",
            "summary": "Artex and Cairn automated screening systems also faced scrutiny.",
            "date": "2026-11-10",
            "affected_parties": [],
        }
        inc_b = {
            "title": "Investigators Examine Tumbler Ridge Suspect's AI Assistant Logs",
            "summary": "Follow-up audit reviews Pipedream, Artex, and Cairn alert pipelines.",
            "date": "2026-11-12",
            "affected_parties": [],
        }

        # --- ACT ---
        phrases_a, ents_a, _ = extract_event_and_entity_anchors(inc_a["title"], inc_a["summary"])
        phrases_b, ents_b, _ = extract_event_and_entity_anchors(inc_b["title"], inc_b["summary"])
        boost, shared = compute_entity_and_temporal_boost(inc_a, inc_b)

        # --- ASSERT ---
        self.assertIn("tumbler ridge", phrases_a)
        self.assertIn("tumbler ridge", phrases_b)
        self.assertIn("artex", ents_a)
        self.assertIn("cairn", ents_a)
        self.assertIn("pipedream", ents_b)
        self.assertIn("tumbler ridge", shared)
        self.assertIn("artex", shared)
        self.assertIn("cairn", shared)
        self.assertGreaterEqual(boost, 0.20)

    def test_alphanumeric_acronym_anchor_matches_without_affected_parties(self):
        # --- ARRANGE ---
        inc_a = {
            "title": "MI6 Chief Reveals Synthetic Disinfo Operation",
            "summary": "Briefing details covert automated influence network.",
            "date": "2026-12-01",
            "affected_parties": [],
        }
        inc_b = {
            "title": "British MI6 Flags Kremlin Deepfake Network",
            "summary": "Intelligence officials highlight automated propaganda surge.",
            "date": "2026-12-02",
            "affected_parties": [],
        }

        # --- ACT ---
        boost, shared = compute_entity_and_temporal_boost(inc_a, inc_b)

        # --- ASSERT ---
        self.assertIn("mi6", shared)
        self.assertGreaterEqual(boost, 0.20)

    def test_filters_stopwords_days_months_mega_vendors_and_bare_event_heads(self):
        # --- ARRANGE ---
        inc_a = {
            "title": "Monday Report on OpenAI Model Outage in January",
            "summary": "Tech leaders met at Davos Forum on Tuesday about Google safety.",
            "date": "2026-01-12",
            "affected_parties": ["OpenAI"],
        }
        inc_b = {
            "title": "Monday Audit of OpenAI Safety Incident in January",
            "summary": "Officials spoke at Doha Forum on Tuesday about Google compliance.",
            "date": "2026-06-20",
            "affected_parties": ["OpenAI"],
        }

        # --- ACT ---
        phrases_a, ents_a, alnum_a = extract_event_and_entity_anchors(inc_a["title"], inc_a["summary"])
        phrases_b, ents_b, alnum_b = extract_event_and_entity_anchors(inc_b["title"], inc_b["summary"])
        boost, shared = compute_entity_and_temporal_boost(inc_a, inc_b)

        # --- ASSERT ---
        self.assertEqual(phrases_a, {"davos forum"})
        self.assertEqual(phrases_b, {"doha forum"})
        self.assertEqual(alnum_a, set())
        self.assertEqual(alnum_b, set())
        for blocked in ("monday", "tuesday", "january", "openai", "google", "forum"):
            self.assertNotIn(blocked, ents_a)
            self.assertNotIn(blocked, ents_b)
        self.assertEqual(shared, set())
        self.assertEqual(boost, 0.0)


class TestSemanticEmbeddingCacheAndHybridScoring(unittest.TestCase):
    """
    Unit Tests for persistent atomic embedding cache, backfill cap, hybrid similarity,
    cross-lingual matching, transparent TF-IDF fallback, and Top-4 candidate expansion.
    """

    def setUp(self):
        llm_gateway.reset_llm_model_health()

    def tearDown(self):
        llm_gateway.reset_llm_model_health()

    def test_cross_lingual_de_en_pair_matches_via_hybrid_embeddings(self):
        # --- ARRANGE ---
        existing = [
            {
                "incident_id": "INC-20261201-001",
                "title": "Autonomous Triage Assistant Delays Emergency Care at Clinic",
                "summary": "An automated triage model misrouted urgent emergency admissions.",
                "date": "2026-12-01",
                "affected_parties": ["St. Jude Clinic"],
                "source_urls": ["https://en.example.com/triage-delay"],
            }
        ]
        new_german = [
            {
                "title": "KI-Triage-Assistent verzögert Notaufnahme in Krankenhaus",
                "summary": "Ein automatisiertes System leitete dringende Notfälle falsch weiter.",
                "date": "2026-12-02",
                "affected_parties": ["Klinikum"],
                "source_urls": ["https://de.example.com/notaufnahme-fehler"],
            }
        ]

        shared_vec = _make_unit_vec({0: 0.8, 1: 0.6})

        def fake_embed(texts, api_key, **kwargs):
            self.assertEqual(kwargs.get("output_dimensionality"), DEFAULT_EMBEDDING_DIM)
            self.assertEqual(kwargs.get("task_type"), "SEMANTIC_SIMILARITY")
            return [list(shared_vec) for _ in texts]

        verified_pairs = []

        def fake_verify(cand, new_inc, **kwargs):
            verified_pairs.append(cand["incident_id"])
            return (
                True,
                0.94,
                "Decider match=0.94 (phase=follow_up)",
                {
                    "evolution_type": "new_milestone",
                    "milestone_phase": "follow_up",
                    "summary_delta": "German outlet corroborated the triage misrouting incident.",
                },
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "incident_embeddings_cache.json")
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(llm_gateway, "embed_texts_with_fallback", side_effect=fake_embed), \
                 patch("scripts.dedup_engine.verify_candidate_pair_llm", side_effect=fake_verify):
                # --- ACT ---
                result = consolidate_new_against_existing(
                    new_german,
                    existing,
                    api_key="test-key",
                    time_budget_sec=60.0,
                    embeddings_cache_path=cache_path,
                )

            # --- ASSERT ---
            self.assertEqual(verified_pairs, ["INC-20261201-001"])
            self.assertEqual(len(result), 1, "Cross-lingual DE<->EN duplicate must merge into existing record.")
            self.assertIn("https://de.example.com/notaufnahme-fehler", result[0]["source_urls"])

            # Verify persisted cache schema
            self.assertTrue(os.path.exists(cache_path))
            with open(cache_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(saved["model"], DEFAULT_EMBEDDING_MODEL)
            self.assertEqual(saved["dim"], DEFAULT_EMBEDDING_DIM)
            self.assertIn("INC-20261201-001", saved["entries"])
            entry = saved["entries"]["INC-20261201-001"]
            self.assertEqual(len(entry["hash"]), 16)
            self.assertEqual(len(entry["vec"]), DEFAULT_EMBEDDING_DIM)

    def test_offline_none_embeddings_fallback_to_pure_tfidf_without_writing_cache(self):
        # --- ARRANGE ---
        existing = [
            {
                "incident_id": "INC-20261201-010",
                "title": "Helios Autonomous Drone Delivery Collision in Munich",
                "summary": "A Helios delivery drone collided with a warehouse roof in Munich.",
                "date": "2026-12-01",
                "affected_parties": ["Helios Logistics"],
                "source_urls": ["https://example.com/helios-1"],
            }
        ]
        new_inc = [
            {
                "title": "Helios Autonomous Drone Delivery Collision Investigation in Munich",
                "summary": "Aviation officials probe the Helios delivery drone roof collision in Munich.",
                "date": "2026-12-02",
                "affected_parties": ["Helios Logistics"],
                "source_urls": ["https://example.com/helios-2"],
            }
        ]

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "incident_embeddings_cache.json")
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(
                     llm_gateway,
                     "embed_texts_with_fallback",
                     side_effect=lambda texts, *a, **kw: [None for _ in texts],
                 ), \
                 patch(
                     "scripts.dedup_engine.verify_candidate_pair_llm",
                     return_value=(
                         True,
                         0.91,
                         "Decider match=0.91 (phase=investigation)",
                         {
                             "evolution_type": "new_milestone",
                             "milestone_phase": "investigation",
                             "summary_delta": "Aviation officials probe the collision.",
                         },
                     ),
                 ):
                # --- ACT ---
                result = consolidate_new_against_existing(
                    new_inc,
                    existing,
                    api_key="test-key",
                    time_budget_sec=60.0,
                    embeddings_cache_path=cache_path,
                )

            # --- ASSERT ---
            self.assertEqual(len(result), 1, "Fallback to pure TF-IDF must still catch and merge duplicate.")
            self.assertFalse(
                os.path.exists(cache_path),
                "Cache file must not be written when zero embeddings were computed.",
            )

    def test_cache_persistence_hash_invalidation_and_obsolete_id_pruning(self):
        # --- ARRANGE ---
        existing = [
            {
                "incident_id": "INC-20261201-001",
                "title": "Vanguard Algorithmic Pricing Glitch",
                "summary": "Pricing engine misquoted thousands of regional orders.",
                "date": "2026-12-01",
                "affected_parties": ["Vanguard Retail"],
                "source_urls": ["https://example.com/vanguard-1"],
            }
        ]
        novel_1 = [
            {
                "incident_id": "INC-20261202-002",
                "title": "Boreal Marine Autonomous Ferry Sensor Blackout",
                "summary": "Navigation radar lost signal in fjord waters.",
                "date": "2026-12-02",
                "affected_parties": ["Boreal Ferries"],
                "source_urls": ["https://example.com/boreal-1"],
            }
        ]
        novel_2 = [
            {
                "incident_id": "INC-20261203-003",
                "title": "Solstice Smart Grid Demand Forecaster Overload",
                "summary": "Forecasting error triggered rolling substation alerts.",
                "date": "2026-12-03",
                "affected_parties": ["Solstice Power"],
                "source_urls": ["https://example.com/solstice-1"],
            }
        ]

        embed_calls = []

        def fake_embed(texts, api_key, **kwargs):
            embed_calls.append(list(texts))
            base = len(embed_calls) * 10
            return [_make_unit_vec({(base + i) % DEFAULT_EMBEDDING_DIM: 1.0}) for i in range(len(texts))]

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "incident_embeddings_cache.json")

            # Run 1: embeds novel_1 + uncached existing (2 texts)
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(llm_gateway, "embed_texts_with_fallback", side_effect=fake_embed), \
                 patch("scripts.dedup_engine.verify_candidate_pair_llm", return_value=(False, 0.9, "Distinct", {})):
                catalog_1 = consolidate_new_against_existing(
                    novel_1, existing, api_key="test-key", time_budget_sec=60.0, embeddings_cache_path=cache_path
                )
            self.assertEqual(len(embed_calls[-1]), 2)

            # Inject an obsolete ID directly into the persisted cache file
            with open(cache_path, "r", encoding="utf-8") as f:
                raw_cache = json.load(f)
            raw_cache["entries"]["INC-OBSOLETE-999"] = {
                "hash": "deadbeef01234567",
                "vec": _make_unit_vec({250: 1.0}),
            }
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(raw_cache, f)

            # Run 2: catalog_1 items are cached -> ONLY novel_2 (1 text) is embedded, and obsolete ID is pruned!
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(llm_gateway, "embed_texts_with_fallback", side_effect=fake_embed), \
                 patch("scripts.dedup_engine.verify_candidate_pair_llm", return_value=(False, 0.9, "Distinct", {})):
                catalog_2 = consolidate_new_against_existing(
                    novel_2, catalog_1, api_key="test-key", time_budget_sec=60.0, embeddings_cache_path=cache_path
                )
            self.assertEqual(len(embed_calls[-1]), 1, "Cached existing incidents must not be re-embedded.")

            with open(cache_path, "r", encoding="utf-8") as f:
                pruned_saved = json.load(f)
            self.assertNotIn("INC-OBSOLETE-999", pruned_saved["entries"])
            self.assertIn("INC-20261201-001", pruned_saved["entries"])
            self.assertIn("INC-20261202-002", pruned_saved["entries"])
            self.assertIn("INC-20261203-003", pruned_saved["entries"])
            old_hash = pruned_saved["entries"]["INC-20261201-001"]["hash"]

            # Run 3: Mutate existing record's summary -> hash invalidation forces re-embedding of that record
            catalog_2[0]["summary"] = "Updated forensic report reveals pricing engine overflow bug."
            novel_3 = [
                {
                    "incident_id": "INC-20261204-004",
                    "title": "Meridian Agricultural Drone Spray Drift Incident",
                    "summary": "Vision classifier misidentified wind boundary markers.",
                    "date": "2026-12-04",
                    "affected_parties": ["Meridian Farms"],
                    "source_urls": ["https://example.com/meridian-1"],
                }
            ]
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(llm_gateway, "embed_texts_with_fallback", side_effect=fake_embed), \
                 patch("scripts.dedup_engine.verify_candidate_pair_llm", return_value=(False, 0.9, "Distinct", {})):
                consolidate_new_against_existing(
                    novel_3, catalog_2, api_key="test-key", time_budget_sec=60.0, embeddings_cache_path=cache_path
                )
            self.assertEqual(len(embed_calls[-1]), 2, "Hash-invalidated existing record must be re-embedded alongside novel_3.")
            with open(cache_path, "r", encoding="utf-8") as f:
                refreshed = json.load(f)
            self.assertNotEqual(refreshed["entries"]["INC-20261201-001"]["hash"], old_hash)

    def test_corrupt_or_missing_embeddings_cache_recovers_cleanly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing_path = os.path.join(tmpdir, "does_not_exist.json")
            self.assertEqual(load_embeddings_cache(missing_path), {})

            corrupt_path = os.path.join(tmpdir, "corrupt.json")
            with open(corrupt_path, "w", encoding="utf-8") as f:
                f.write("{broken json!!")
            self.assertEqual(load_embeddings_cache(corrupt_path), {})

            wrong_model_path = os.path.join(tmpdir, "wrong_model.json")
            with open(wrong_model_path, "w", encoding="utf-8") as f:
                json.dump({"model": "other-model", "dim": DEFAULT_EMBEDDING_DIM, "entries": {}}, f)
            self.assertEqual(load_embeddings_cache(wrong_model_path), {})

            bad_dim_entry_path = os.path.join(tmpdir, "bad_dim.json")
            with open(bad_dim_entry_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "model": DEFAULT_EMBEDDING_MODEL,
                        "dim": DEFAULT_EMBEDDING_DIM,
                        "entries": {"INC-1": {"hash": "1234567890abcdef", "vec": [1.0, 0.0]}},
                    },
                    f,
                )
            self.assertEqual(load_embeddings_cache(bad_dim_entry_path), {})

    def test_backfill_cap_embeds_at_most_max_existing_newest_first(self):
        # --- ARRANGE ---
        total_existing = MAX_EXISTING_EMBED_BACKFILL_PER_RUN + 5
        existing = [
            {
                "incident_id": f"INC-BACKFILL-{i:03d}",
                "title": f"Distinct Historical Incident Number {i:03d}",
                "summary": f"Unique event summary marker_{i:03d}.",
                "date": f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}",
                "affected_parties": [f"Org_{i:03d}"],
                "source_urls": [f"https://example.com/hist-{i:03d}"],
            }
            for i in range(total_existing)
        ]
        new_inc = [
            {
                "title": "Brand New Unrelated Event Alpha",
                "summary": "Unique novel summary marker_novel.",
                "date": "2026-12-07",
                "affected_parties": ["NovelOrg"],
                "source_urls": ["https://example.com/novel-alpha"],
            }
        ]

        captured_texts = []

        def fake_embed(texts, api_key, **kwargs):
            captured_texts.extend(texts)
            return [_make_unit_vec({i % DEFAULT_EMBEDDING_DIM: 1.0}) for i in range(len(texts))]

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "backfill_cache.json")
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(llm_gateway, "embed_texts_with_fallback", side_effect=fake_embed), \
                 patch("scripts.dedup_engine.verify_candidate_pair_llm", return_value=(False, 0.9, "Distinct", {})):
                # --- ACT ---
                consolidate_new_against_existing(
                    new_inc,
                    existing,
                    api_key="test-key",
                    time_budget_sec=60.0,
                    embeddings_cache_path=cache_path,
                )

            # --- ASSERT ---
            self.assertEqual(
                len(captured_texts),
                1 + MAX_EXISTING_EMBED_BACKFILL_PER_RUN,
                "Must embed all new incidents plus at most MAX_EXISTING_EMBED_BACKFILL_PER_RUN existing records.",
            )
            self.assertIn("marker_104", captured_texts[1])
            all_joined = "\n".join(captured_texts)
            for oldest_i in range(5):
                self.assertNotIn(f"marker_{oldest_i:03d}", all_joined)

    def test_embeddings_skipped_on_low_budget_or_disabled_flag(self):
        existing = [
            {
                "incident_id": "INC-20261201-001",
                "title": "Telemetry Test Incident Alpha",
                "summary": "Summary alpha.",
                "date": "2026-12-01",
                "source_urls": ["https://example.com/a"],
            }
        ]
        new_inc = [
            {
                "title": "Telemetry Test Incident Beta",
                "summary": "Summary beta.",
                "date": "2026-12-02",
                "source_urls": ["https://example.com/b"],
            }
        ]

        embed_mock = MagicMock(return_value=[])
        with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
             patch.object(llm_gateway, "embed_texts_with_fallback", embed_mock), \
             patch("scripts.dedup_engine.verify_candidate_pair_llm", return_value=(False, 0.9, "Distinct", {})):
            consolidate_new_against_existing(new_inc, existing, api_key="test-key", time_budget_sec=2.0)
        embed_mock.assert_not_called()

        with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=False), \
             patch.object(llm_gateway, "embed_texts_with_fallback", embed_mock), \
             patch("scripts.dedup_engine.verify_candidate_pair_llm", return_value=(False, 0.9, "Distinct", {})):
            consolidate_new_against_existing(new_inc, existing, api_key="test-key", time_budget_sec=60.0)
        embed_mock.assert_not_called()

    def test_top_4_candidates_verified_in_consolidate(self):
        # --- ARRANGE ---
        existing = [
            {
                "incident_id": f"INC-2026100{i}-00{i}",
                "title": f"Polaris Robotics Warehouse Arm Collision Report Variant {i}",
                "date": f"2026-10-0{i}",
                "summary": f"Autonomous arm collision at Polaris Robotics warehouse site {i}.",
                "affected_parties": ["Polaris Robotics"],
                "source_urls": [f"https://news.example.com/polaris-{i}"],
            }
            for i in range(1, 6)
        ]
        new_incidents = [
            {
                "title": "Polaris Robotics Warehouse Arm Collision Official Update",
                "date": "2026-10-06",
                "summary": "Follow-up update on Polaris Robotics warehouse arm collision.",
                "affected_parties": ["Polaris Robotics"],
                "source_urls": ["https://news.example.com/polaris-update"],
            }
        ]

        seen_ids = []

        def fake_verify(cand_inc, new_inc, api_key="", deadline_monotonic=None):
            seen_ids.append(cand_inc["incident_id"])
            if len(seen_ids) == 4:
                return (
                    True,
                    0.92,
                    "Decider match=0.92 (phase=investigation)",
                    {
                        "evolution_type": "new_milestone",
                        "milestone_phase": "investigation",
                        "summary_delta": "Update linked to 4th ranked candidate.",
                    },
                )
            return False, 0.20, "Decider match=0.20 (phase=follow_up)", {}

        with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=False), \
             patch("scripts.dedup_engine.verify_candidate_pair_llm", side_effect=fake_verify):
            # --- ACT ---
            result = consolidate_new_against_existing(new_incidents, existing, api_key="test-key")

        # --- ASSERT ---
        self.assertEqual(len(seen_ids), 4, "Must inspect Top-4 candidates before stopping.")
        self.assertEqual(len(result), 5)
        matched_rec = next(r for r in result if r["incident_id"] == seen_ids[3])
        self.assertIn("https://news.example.com/polaris-update", matched_rec["source_urls"])

    def test_mean_centering_suppresses_narrow_cone_domain_bias_and_keeps_raw_cache(self):
        # --- ARRANGE ---
        # Build N >= MIN_CENTERING_CORPUS_SIZE embeddings sharing a strong domain cone component (~0.90)
        # so raw cosine between unrelated pairs is ~0.81 (above 0.55 * 0.81 = 0.445 > 0.28 trigger),
        # while centered cosine drops near <= 0.0 for unrelated records and stays high (~0.85+) for the true duplicate.
        import math

        def _cone_vec(resid_idx: int, dup_weight: float = 0.0) -> list:
            raw = [0.0] * DEFAULT_EMBEDDING_DIM
            raw[0] = 0.90  # Strong shared domain cone axis (mu-like)
            if dup_weight > 0.0:
                raw[250] = 0.44
                raw[resid_idx] = dup_weight
            else:
                raw[resid_idx] = 0.44
            norm = math.sqrt(sum(v * v for v in raw))
            return [round(v / norm, 4) for v in raw]

        existing = []
        raw_vecs_by_id = {}
        corpus_size = MIN_CENTERING_CORPUS_SIZE + 3  # 18 existing records
        for i in range(corpus_size):
            inc_id = f"INC-202611{i + 1:02d}-{i + 101:03d}"
            existing.append(
                {
                    "incident_id": inc_id,
                    "title": f"Distinct Unrelated Domain Report Alpha_{i}",
                    "summary": f"Completely unique topic narrative zeta_{i} without word overlap.",
                    "date": f"2026-11-{(i % 28) + 1:02d}",
                    "affected_parties": [f"UniqueEntity_{i}"],
                    "source_urls": [f"https://example.com/cone-{i}"],
                }
            )
            # Item 0 is the duplicate target sharing residual direction dim 250; others point along orthogonal residuals 1..17
            raw_vecs_by_id[inc_id] = _cone_vec(1 + (i % 17), dup_weight=0.10 if i == 0 else 0.0)

        new_dup = [
            {
                "title": "Totally Different Vocabulary Incident Match",
                "summary": "Unrelated lexical phrasing pointing to the exact same semantic residual.",
                "date": "2026-12-07",
                "affected_parties": ["DifferentOrg"],
                "source_urls": ["https://example.com/new-cone-match"],
            }
        ]
        new_raw_vec = _cone_vec(1, dup_weight=0.12)

        def fake_embed(texts, api_key, **kwargs):
            # 1st text is new_dup; remaining texts match existing uncached items newest-first
            out = [list(new_raw_vec)]
            for t in texts[1:]:
                matched_vec = None
                for i in range(corpus_size):
                    if f"Alpha_{i}" in t:
                        matched_vec = raw_vecs_by_id[existing[i]["incident_id"]]
                        break
                out.append(list(matched_vec or _cone_vec(2)))
            return out

        verified_ids = []

        def fake_verify(cand, new_inc, **kwargs):
            verified_ids.append(cand["incident_id"])
            return (
                cand["incident_id"] == existing[0]["incident_id"],
                0.91 if cand["incident_id"] == existing[0]["incident_id"] else 0.02,
                "Decider match=0.91 (phase=follow_up)",
                {
                    "evolution_type": "new_milestone",
                    "milestone_phase": "follow_up",
                    "summary_delta": "Matched via mean-centered semantic embedding.",
                },
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "cone_cache.json")
            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(llm_gateway, "embed_texts_with_fallback", side_effect=fake_embed), \
                 patch("scripts.dedup_engine.verify_candidate_pair_llm", side_effect=fake_verify):
                result = consolidate_new_against_existing(
                    new_dup,
                    existing,
                    api_key="test-key",
                    time_budget_sec=60.0,
                    embeddings_cache_path=cache_path,
                )

            # --- ASSERT ---
            self.assertEqual(len(result), corpus_size, "Duplicate must merge via centered embedding signal.")
            # Unrelated narrow-cone pairs must be suppressed below 0.28 so ONLY the true duplicate triggers verify!
            self.assertEqual(
                verified_ids,
                [existing[0]["incident_id"]],
                f"Mean-centering must filter unrelated narrow-cone candidates; verified={verified_ids}",
            )
            # Persisted cache MUST store raw (un-centered) vectors so cache stays corpus-independent
            with open(cache_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertAlmostEqual(saved["entries"][existing[0]["incident_id"]]["vec"][0], raw_vecs_by_id[existing[0]["incident_id"]][0], places=3)

    def test_compute_embedding_mean_and_centering_edge_cases(self):
        self.assertEqual(compute_embedding_mean([], 4), (None, 0, 0.0))
        self.assertEqual(compute_embedding_mean([None, [1.0, 2.0]], 4), (None, 0, 0.0))
        self.assertEqual(compute_embedding_mean([[1.0, float("nan"), 0.0, 0.0]], 4), (None, 0, 0.0))

        mean_vec, count, norm = compute_embedding_mean(
            [[1.0, 0.0, 0.0, 0.0], None, [0.0, 1.0, 0.0, 0.0]],
            4,
        )
        self.assertEqual(count, 2)
        self.assertEqual(mean_vec, [0.5, 0.5, 0.0, 0.0])
        self.assertAlmostEqual(norm, 0.70710678, places=5)

        # Zero-norm when vec equals mean_vec must safely return None (no ZeroDivisionError)
        self.assertIsNone(center_and_normalize_vector([0.5, 0.5, 0.0, 0.0], mean_vec))
        self.assertIsNone(center_and_normalize_vector(None, mean_vec))
        self.assertIsNone(center_and_normalize_vector([1.0, 0.0], mean_vec))

        centered = center_and_normalize_vector([1.0, 0.0, 0.0, 0.0], mean_vec)
        self.assertEqual(centered, [0.7071, -0.7071, 0.0, 0.0])


class TestStage4PairwiseDecider(unittest.TestCase):
    """
    Unit Tests for Stage-4 Gemini Decisions API (`gemini-decision-1`) primary path
    and seamless fallback to Flash-Lite inside `verify_candidate_pair_llm`.
    """

    def setUp(self):
        llm_gateway.reset_llm_model_health()

    def tearDown(self):
        llm_gateway.reset_llm_model_health()

    def test_decider_questions_schema_and_no_hardcoded_examples(self):
        self.assertEqual(
            set(DEDUP_DECIDER_QUESTIONS.keys()),
            {"is_same_incident", "evolution_type", "milestone_phase"},
        )
        self.assertEqual(DEDUP_DECIDER_QUESTIONS["is_same_incident"]["type"], "noul")
        self.assertEqual(DEDUP_DECIDER_QUESTIONS["evolution_type"]["type"], "choice")
        self.assertEqual(DEDUP_DECIDER_QUESTIONS["milestone_phase"]["type"], "choice")
        instr = DEDUP_DECIDER_QUESTIONS["is_same_incident"]["instructions"]
        criteria = DEDUP_DECIDER_QUESTIONS["is_same_incident"]["criteria"]
        self.assertIn("Reporting Date vs Event Date", instr)
        self.assertIn("Evolving Media Attribution", instr)
        self.assertIn("Coordinated Campaigns", instr)
        self.assertIn("true_description", criteria)
        self.assertIn("false_description", criteria)
        self.assertEqual(DECIDER_SAME_INCIDENT_THRESHOLD, 0.65)
        self.assertEqual(MIN_MERGE_CONFIDENCE, 0.65)
        serialized = json.dumps(DEDUP_DECIDER_QUESTIONS)
        for forbidden_brand in ("OpenAI", "Waymo", "Tesla", "Anthropic", "Doha", "MI6"):
            self.assertNotIn(forbidden_brand, serialized)

    def test_decider_primary_path_threshold_boundary_064_vs_065_and_deterministic_delta(self):
        inc1 = {
            "incident_id": "INC-20261205-001",
            "title": "UK Intelligence Chief Warns of Autonomous AI Cyber Risks",
            "summary": "Initial keynote report covering autonomous AI cyber risks.",
            "date": "2026-12-05",
            "affected_parties": ["UK Intelligence"],
            "source_urls": ["https://example.com/intel-1"],
        }
        inc2 = {
            "title": "Agency Chief Warns of AI Disinformation Operations",
            "summary": "Follow-up dispatch confirms state-backed deepfake networks targeted elections. Additional commentary followed.",
            "date": "2026-12-06",
            "affected_parties": ["UK Intelligence"],
            "source_urls": ["https://example.com/intel-2"],
        }

        gen_fallback_mock = MagicMock()

        # Boundary 1: p_same = 0.64 -> False (strictly below 0.65)
        answers_below = {
            "is_same_incident": {"type": "noul", "noul": 0.64, "confidence": 0.64},
            "evolution_type": {"type": "choice", "choice": "new_milestone", "confidence": 0.88},
            "milestone_phase": {"type": "choice", "choice": "investigation", "confidence": 0.84},
        }
        with patch.object(llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(
                 llm_gateway,
                 "call_decision_model",
                 return_value=(answers_below, "gemini-decision-1", ""),
             ) as mock_decider, \
             patch("scripts.dedup_engine.llm_gateway.generate_json_with_fallback", gen_fallback_mock):
            is_same_low, conf_low, reason_low, milestone_low = verify_candidate_pair_llm(
                inc1, inc2, api_key="test-key", deadline_monotonic=1234.5
            )

        self.assertFalse(is_same_low)
        self.assertAlmostEqual(conf_low, 0.64, places=4)
        self.assertEqual(reason_low, "Decider match=0.64 (phase=investigation)")
        self.assertEqual(milestone_low["evolution_type"], "new_milestone")
        self.assertEqual(milestone_low["milestone_phase"], "investigation")
        self.assertEqual(
            milestone_low["summary_delta"],
            "Follow-up dispatch confirms state-backed deepfake networks targeted elections.",
        )
        gen_fallback_mock.assert_not_called()
        self.assertEqual(mock_decider.call_args.kwargs.get("deadline_monotonic"), 1234.5)

        # Boundary 2: p_same = 0.65 -> True (at threshold >= 0.65) AND actually merges end-to-end (no 0.70 hardcode block)
        answers_at = {
            "is_same_incident": {"type": "noul", "noul": 0.65, "confidence": 0.65},
            "evolution_type": {"type": "choice", "choice": "redundant_copy", "confidence": 0.79},
            "milestone_phase": {"type": "choice", "choice": "legal_settlement", "confidence": 0.91},
        }
        with patch.object(llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(
                 llm_gateway,
                 "call_decision_model",
                 return_value=(answers_at, "gemini-decision-1", ""),
             ), \
             patch("scripts.dedup_engine.llm_gateway.generate_json_with_fallback", gen_fallback_mock):
            is_same_hi, conf_hi, reason_hi, milestone_hi = verify_candidate_pair_llm(
                inc1, inc2, api_key="test-key"
            )
            consolidated = consolidate_new_against_existing(
                [dict(inc2)], [dict(inc1)], api_key="test-key", time_budget_sec=2.0
            )

        self.assertTrue(is_same_hi)
        self.assertAlmostEqual(conf_hi, 0.65, places=4)
        self.assertEqual(reason_hi, "Decider match=0.65 (phase=legal_settlement)")
        self.assertEqual(milestone_hi["evolution_type"], "redundant_copy")
        self.assertEqual(milestone_hi["milestone_phase"], "legal_settlement")
        self.assertEqual(len(consolidated), 1, "0.65 Decider match must merge cleanly without legacy 0.70 block.")
        self.assertIn("https://example.com/intel-2", consolidated[0]["source_urls"])
        gen_fallback_mock.assert_not_called()

    def test_decider_delegates_to_gateway_parsers_when_present(self):
        inc1 = {"title": "Report A", "summary": "Summary A.", "date": "2026-12-01"}
        inc2 = {"title": "Report B", "summary": "Summary B details.", "date": "2026-12-02"}

        mock_noul = MagicMock(return_value=(0.89, 0.89))
        mock_choice = MagicMock(side_effect=[("new_milestone", 0.85), ("regulatory_action", 0.90)])

        with patch.object(llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(
                 llm_gateway,
                 "call_decision_model",
                 return_value=({"is_same_incident": {}}, "gemini-decision-1", ""),
             ), \
             patch.object(llm_gateway, "parse_noul_answer", mock_noul), \
             patch.object(llm_gateway, "parse_choice_answer", mock_choice):
            is_same, conf, reason, milestone = verify_candidate_pair_llm(
                inc1, inc2, api_key="test-key"
            )

        self.assertTrue(is_same)
        self.assertAlmostEqual(conf, 0.89, places=4)
        self.assertEqual(reason, "Decider match=0.89 (phase=regulatory_action)")
        self.assertEqual(milestone["evolution_type"], "new_milestone")
        self.assertEqual(milestone["milestone_phase"], "regulatory_action")
        mock_noul.assert_called_once()
        self.assertEqual(mock_choice.call_count, 2)

    def test_decider_failure_falls_back_seamlessly_to_flash_lite(self):
        inc1 = {"title": "Incident Alpha", "summary": "Initial report.", "date": "2026-12-01"}
        inc2 = {"title": "Incident Alpha Update", "summary": "Root cause disclosed.", "date": "2026-12-03"}

        captured = {}

        def fake_gen_fallback(prompt, candidate_models, api_key, **kwargs):
            captured["candidate_models"] = list(candidate_models)
            return (
                {
                    "is_same_incident": True,
                    "confidence": 0.93,
                    "evolution_type": "new_milestone",
                    "milestone_phase": "technical_disclosure",
                    "summary_delta": "Root cause disclosed by engineering team.",
                    "reasoning": "Same incident verified by Flash-Lite fallback.",
                },
                candidate_models[0],
                "",
            )

        with patch.object(llm_gateway, "is_decision_api_enabled", return_value=True), \
             patch.object(
                 llm_gateway,
                 "call_decision_model",
                 return_value=(None, "", "gemini-decision-1: 503 UNAVAILABLE"),
             ) as mock_decider, \
             patch("scripts.dedup_engine.llm_gateway.generate_json_with_fallback", side_effect=fake_gen_fallback):
            is_same, conf, reason, milestone = verify_candidate_pair_llm(
                inc1, inc2, api_key="test-key"
            )

        mock_decider.assert_called_once()
        self.assertEqual(captured["candidate_models"], PREFERRED_MODELS_DEDUP)
        self.assertTrue(is_same)
        self.assertAlmostEqual(conf, 0.93, places=4)
        self.assertIn("Flash-Lite fallback", reason)
        self.assertEqual(milestone["milestone_phase"], "technical_disclosure")

    def test_decider_disabled_skips_decision_api_and_uses_flash_lite(self):
        inc1 = {"title": "Incident X", "summary": "Summary X.", "date": "2026-12-01"}
        inc2 = {"title": "Incident Y", "summary": "Summary Y.", "date": "2026-12-02"}

        mock_decider = MagicMock()
        with patch.object(llm_gateway, "is_decision_api_enabled", return_value=False), \
             patch.object(llm_gateway, "call_decision_model", mock_decider), \
             patch(
                 "scripts.dedup_engine.llm_gateway.generate_json_with_fallback",
                 return_value=(
                     {
                         "is_same_incident": False,
                         "confidence": 0.85,
                         "evolution_type": "redundant_copy",
                         "milestone_phase": "follow_up",
                         "summary_delta": "",
                         "reasoning": "Distinct incidents.",
                     },
                     PREFERRED_MODELS_DEDUP[0],
                     "",
                 ),
             ) as mock_gen:
            is_same, conf, reason, _milestone = verify_candidate_pair_llm(
                inc1, inc2, api_key="test-key"
            )

        mock_decider.assert_not_called()
        mock_gen.assert_called_once()
        self.assertFalse(is_same)
        self.assertAlmostEqual(conf, 0.85, places=4)
        self.assertEqual(reason, "Distinct incidents.")

    def test_verify_candidate_pair_llm_uses_gateway_decision2_to_decision1_chain(self):
        inc1 = {"title": "AI Outage Alpha", "summary": "Production API failure at Vendor X.", "date": "2026-12-21"}
        inc2 = {"title": "Vendor X AI Outage Follow-Up", "summary": "Vendor X confirms root cause.", "date": "2026-12-22"}
        seen_models = []

        def fake_post(*args, **kwargs):
            m = kwargs["json"]["model"]
            seen_models.append(m)
            resp = MagicMock()
            if m == "gemini-decision-2":
                resp.status_code = 404
                resp.is_redirect = False
                resp.text = "NOT_FOUND"
            else:
                resp.status_code = 200
                resp.is_redirect = False
                resp.json.return_value = {
                    "answers": {
                        "is_same_incident": {"type": "noul", "noul": 0.91, "confidence": 0.91},
                        "evolution_type": {"type": "choice", "choice": "new_milestone", "confidence": 0.89},
                        "milestone_phase": {"type": "choice", "choice": "technical_disclosure", "confidence": 0.88},
                    },
                    "usage": {"total_input_tokens": 180},
                }
            return resp

        llm_gateway.reset_llm_model_health()
        try:
            with patch.object(llm_gateway, "is_decision_api_enabled", return_value=True), \
                 patch("scripts.llm_gateway.requests.post", side_effect=fake_post), \
                 patch("scripts.llm_gateway.time.sleep"):
                is_same, conf, _reason, milestone = verify_candidate_pair_llm(
                    inc1, inc2, api_key="test-key"
                )
        finally:
            llm_gateway.reset_llm_model_health()

        self.assertEqual(seen_models, ["gemini-decision-2", "gemini-decision-1"])
        self.assertTrue(is_same)
        self.assertAlmostEqual(conf, 0.91, places=2)
        self.assertEqual(milestone["evolution_type"], "new_milestone")
        self.assertEqual(milestone["milestone_phase"], "technical_disclosure")


class TestPreStage3RedundantCopyGate(unittest.TestCase):
    def test_catalog_redundant_copy_skipped_and_applied_preserving_id(self):
        canonical_summary = "AcmeCloud AI billing API suffered a 4-hour outage affecting enterprise customers."
        existing = [
            {
                "incident_id": "INC-20261201-001",
                "title": "AcmeCloud Neural Billing Outage",
                "summary": canonical_summary,
                "date": "2026-12-01",
                "incident_type": "Technical Failure",
                "risk_domain": ["Reliability / Robustness"],
                "severity": "High",
                "impact_scope": "Global / Widespread",
                "source_urls": ["https://acmecloud.example/status/outage"],
                "affected_parties": ["AcmeCloud"],
                "incident_timeline": [
                    {
                        "date": "2026-12-01",
                        "milestone_phase": "initial_report",
                        "evolution_type": "new_incident",
                        "summary_delta": "Initial status outage report.",
                        "source_url": "https://acmecloud.example/status/outage",
                    }
                ],
            }
        ]
        candidates = [
            {
                "title": "AcmeCloud Billing API Outage Hits Customers",
                "scraped_title": "AcmeCloud Billing API Outage Hits Customers",
                "scraped_text": (
                    "AcmeCloud confirmed its AI billing API outage disrupted enterprise traffic for several "
                    "hours across multiple cloud regions while raw webpage boilerplate and cookie banners were "
                    "also captured by the scraper."
                ),
                "link": "https://news.example.com/acmecloud-outage-copy",
                "pub_date_clean": "2026-12-01",
                "source_type": "google_news_rss",
            }
        ]

        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(
                True,
                0.92,
                "Syndicated copy of the same AcmeCloud outage",
                {
                    "evolution_type": "redundant_copy",
                    "milestone_phase": "initial_report",
                    "summary_delta": "Secondary coverage of AcmeCloud outage.",
                },
            ),
        ) as mock_verify:
            kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                candidates,
                existing,
                api_key="test-key",
            )

        mock_verify.assert_called_once()
        self.assertEqual(kept, [])
        self.assertEqual(stats["checked"], 1)
        self.assertEqual(stats["catalog_redundant"], 1)
        self.assertEqual(stats["batch_redundant"], 0)
        self.assertEqual(stats["llm_calls"], 1)
        self.assertEqual(len(quick_merges), 1)
        self.assertEqual(quick_merges[0]["target_incident_id"], "INC-20261201-001")

        merged_catalog, applied = apply_pre_stage3_quick_merges(existing, quick_merges)
        self.assertEqual(applied, 1)
        self.assertEqual(len(merged_catalog), 1)
        self.assertEqual(merged_catalog[0]["incident_id"], "INC-20261201-001")
        self.assertEqual(merged_catalog[0]["summary"], canonical_summary)
        self.assertIn(
            "https://news.example.com/acmecloud-outage-copy",
            merged_catalog[0]["source_urls"],
        )

    def test_catalog_new_milestone_passes_through_to_stage3(self):
        existing = [
            {
                "incident_id": "INC-20261201-002",
                "title": "BetaCorp Investigated Over Deepfake Ad Scandal",
                "summary": "Regulators opened a formal probe into BetaCorp synthetic video ads.",
                "date": "2026-11-28",
                "source_urls": ["https://reg.example/betacorp-probe"],
                "affected_parties": ["BetaCorp"],
            }
        ]
        candidates = [
            {
                "title": "BetaCorp Fined $18M Following Deepfake Ad Investigation",
                "scraped_title": "BetaCorp Fined $18M Following Deepfake Ad Investigation",
                "scraped_text": "BetaCorp received an $18M fine and must overhaul its synthetic video ad controls.",
                "link": "https://court.example/betacorp-fine",
                "pub_date_clean": "2026-12-03",
                "source_type": "tech_news_rss",
            }
        ]

        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(
                True,
                0.89,
                "New regulatory fine milestone for BetaCorp incident",
                {
                    "evolution_type": "new_milestone",
                    "milestone_phase": "lawsuit_or_fine",
                    "summary_delta": "BetaCorp fined $18M following probe.",
                },
            ),
        ):
            kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                candidates,
                existing,
                api_key="test-key",
            )

        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["link"], "https://court.example/betacorp-fine")
        self.assertEqual(quick_merges, [])
        self.assertEqual(stats["new_milestone_pass"], 1)
        self.assertEqual(stats["catalog_redundant"], 0)

    def test_intra_batch_redundant_copy_attaches_extra_url_and_skips_duplicate(self):
        candidates = [
            {
                "title": "DeltaGrid Autonomous Dispatch System Halted",
                "scraped_title": "DeltaGrid Autonomous Dispatch System Halted",
                "scraped_text": "DeltaGrid paused its autonomous dispatch engine after routing errors.",
                "link": "https://wire.example/deltagrid-1",
                "pub_date_clean": "2026-12-02",
                "source_type": "google_news_rss",
            },
            {
                "title": "DeltaGrid Autonomous Dispatch Halted Over Routing Errors",
                "scraped_title": "DeltaGrid Autonomous Dispatch Halted Over Routing Errors",
                "scraped_text": "DeltaGrid shut down its autonomous dispatch system after routing failures.",
                "link": "https://mirror.example/deltagrid-2",
                "pub_date_clean": "2026-12-02",
                "source_type": "tech_news_rss",
            },
        ]

        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(
                True,
                0.90,
                "Duplicate reporting of the same DeltaGrid dispatch halt",
                {
                    "evolution_type": "redundant_copy",
                    "milestone_phase": "initial_report",
                    "summary_delta": "Syndicated copy.",
                },
            ),
        ) as mock_verify:
            kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                candidates,
                [],
                api_key="test-key",
            )

        mock_verify.assert_called_once()
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["link"], "https://wire.example/deltagrid-1")
        self.assertIn("https://mirror.example/deltagrid-2", kept[0].get("_extra_source_urls", []))
        self.assertEqual(quick_merges, [])
        self.assertEqual(stats["batch_redundant"], 1)

    def test_prefilter_mean_centered_embeddings_match_without_lexical_overlap(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "embeddings_cache.json")
            common_vec = [1.0] + [0.0] * (DEFAULT_EMBEDDING_DIM - 1)
            target_signal = [0.95, 0.3122499] + [0.0] * (DEFAULT_EMBEDDING_DIM - 2)

            existing = []
            cache_entries = {}
            for idx in range(MIN_CENTERING_CORPUS_SIZE):
                inc_id = f"INC-20261201-{idx + 1:03d}"
                is_target = idx == (MIN_CENTERING_CORPUS_SIZE - 1)
                existing.append(
                    {
                        "incident_id": inc_id,
                        "title": f"Unrelated Archive Report {idx}",
                        "summary": f"Baseline summary item number {idx}.",
                        "date": "2026-12-01",
                        "source_urls": [f"https://archive.example/{idx}"],
                    }
                )
                cache_entries[inc_id] = {
                    "vec": target_signal if is_target else common_vec,
                    "hash": f"h{idx}",
                }
            save_embeddings_cache(cache_path, cache_entries)

            candidates = [
                {
                    "title": "Distinctly Worded Semantic Twin Story",
                    "scraped_title": "Distinctly Worded Semantic Twin Story",
                    "scraped_text": "Completely disjoint phrasing without shared keywords.",
                    "link": "https://semantic.example/twin",
                    "pub_date_clean": "2026-12-01",
                    "source_type": "google_news_rss",
                }
            ]

            with patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), patch.object(
                llm_gateway,
                "embed_texts_with_fallback",
                return_value=[target_signal],
            ), patch(
                "scripts.dedup_engine.verify_candidate_pair_llm",
                return_value=(
                    True,
                    0.88,
                    "Semantic duplicate verified by decider",
                    {
                        "evolution_type": "redundant_copy",
                        "milestone_phase": "initial_report",
                        "summary_delta": "Semantic copy.",
                    },
                ),
            ) as mock_verify:
                kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                    candidates,
                    existing,
                    api_key="test-key",
                    embeddings_cache_path=cache_path,
                )

            mock_verify.assert_called()
            self.assertEqual(kept, [])
            self.assertEqual(stats["catalog_redundant"], 1)
            self.assertEqual(quick_merges[0]["target_incident_id"], existing[-1]["incident_id"])

    def test_prefilter_fallbacks_flag_off_missing_key_tight_deadline_and_invalid_quick_merge(self):
        existing = [{"incident_id": "INC-20261201-010", "title": "EpsilonBot Breach", "source_urls": ["https://eps.example/1"]}]
        candidates = [{"title": "EpsilonBot Breach", "link": "https://eps.example/1", "scraped_text": "Same breach."}]

        with patch.dict(os.environ, {"USE_PRE_STAGE3_DEDUP": "false"}, clear=False):
            kept_off, merges_off, stats_off = prefilter_redundant_copies_before_stage3(candidates, existing, api_key="k")
        self.assertEqual(len(kept_off), 1)
        self.assertEqual(merges_off, [])
        self.assertEqual(stats_off["llm_calls"], 0)

        with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
            kept_nokey, merges_nokey, _ = prefilter_redundant_copies_before_stage3(candidates, existing, api_key="")
        self.assertEqual(len(kept_nokey), 1)
        self.assertEqual(merges_nokey, [])

        kept_dl, merges_dl, _ = prefilter_redundant_copies_before_stage3(
            candidates,
            existing,
            api_key="k",
            deadline_monotonic=time.monotonic() + 1.0,
        )
        self.assertEqual(len(kept_dl), 1)
        self.assertEqual(merges_dl, [])

        updated, applied = apply_pre_stage3_quick_merges(
            existing,
            [
                "not-a-dict",
                {"target_incident_id": "INC-MISSING-999", "incoming": {"title": "X"}},
            ],
        )
        self.assertEqual(applied, 0)
        self.assertEqual(len(updated), 1)

    def test_collapsed_extra_source_urls_preserved_across_catalog_and_intrabatch(self):
        existing = [
            {
                "incident_id": "INC-20261201-050",
                "title": "SigmaGrid Telemetry Controller Outage",
                "summary": "SigmaGrid AI telemetry controller halted.",
                "date": "2026-12-01",
                "source_urls": ["https://sigmagrid.example/outage-primary"],
                "affected_parties": ["SigmaGrid"],
            }
        ]
        # Candidate A was collapsed in Stage 1.5 with an exact matching catalog URL inside _extra_source_urls
        # Candidate B is a novel anchor with collapsed URL; Candidate C is its intra-batch redundant copy with _extra_source_urls
        candidates = [
            {
                "title": "SigmaGrid Controller Report",
                "scraped_title": "SigmaGrid Controller Report",
                "scraped_text": "Extended scraped text exceeding original catalog summary length.",
                "link": "https://press.example/sigmagrid-wire",
                "_extra_source_urls": [
                    "https://sigmagrid.example/outage-primary",
                    "https://collapsed.example/sigmagrid-mirror",
                ],
                "pub_date_clean": "2026-12-01",
            },
            {
                "title": "NovaRail Signaling Classifier False Alarm",
                "scraped_title": "NovaRail Signaling Classifier False Alarm",
                "scraped_text": "NovaRail AI track classifier triggered false obstacles.",
                "link": "https://novarail.example/story-1",
                "_extra_source_urls": ["https://novarail.example/story-1b"],
                "pub_date_clean": "2026-12-02",
            },
            {
                "title": "NovaRail AI Signaling Classifier Triggered False Obstacles",
                "scraped_title": "NovaRail AI Signaling Classifier Triggered False Obstacles",
                "scraped_text": "NovaRail classifier triggered false track obstacle alerts.",
                "link": "https://syndicate.example/novarail-2a",
                "_extra_source_urls": ["https://syndicate.example/novarail-2b"],
                "pub_date_clean": "2026-12-02",
            },
        ]

        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(
                True,
                0.90,
                "Duplicate NovaRail report",
                {"evolution_type": "redundant_copy", "milestone_phase": "initial_report", "summary_delta": "Copy"},
            ),
        ):
            kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                candidates,
                existing,
                api_key="test-key",
            )

        self.assertEqual(stats["catalog_redundant"], 1)
        self.assertEqual(stats["batch_redundant"], 1)
        merged, applied = apply_pre_stage3_quick_merges(existing, quick_merges)
        self.assertEqual(applied, 1)
        self.assertEqual(merged[0]["summary"], "SigmaGrid AI telemetry controller halted.")
        self.assertIn("https://press.example/sigmagrid-wire", merged[0]["source_urls"])
        self.assertIn("https://collapsed.example/sigmagrid-mirror", merged[0]["source_urls"])

        self.assertEqual(len(kept), 1)
        self.assertIn("https://novarail.example/story-1b", kept[0]["_extra_source_urls"])
        self.assertIn("https://syndicate.example/novarail-2a", kept[0]["_extra_source_urls"])
        self.assertIn("https://syndicate.example/novarail-2b", kept[0]["_extra_source_urls"])

    def test_missing_target_incident_id_forwards_candidate_to_stage3_instead_of_dropping(self):
        existing = [
            {
                "incident_id": "",
                "title": "Orphan Exact Incident",
                "summary": "Exact URL target missing ID.",
                "date": "2026-12-01",
                "source_urls": ["https://orphan.example/exact"],
            },
            {
                "title": "Cobalt Robotics Sensor Glitch",
                "summary": "Cobalt Robotics warehouse AI sensor misread pallets.",
                "date": "2026-12-01",
                "source_urls": ["https://cobalt.example/sensor"],
                "affected_parties": ["Cobalt Robotics"],
            },
        ]
        candidates = [
            {
                "title": "Different Headline Exact URL",
                "scraped_title": "Different Headline Exact URL",
                "scraped_text": "Matches orphan exact URL.",
                "link": "https://orphan.example/exact",
                "pub_date_clean": "2026-12-01",
            },
            {
                "title": "Cobalt Robotics AI Sensor Glitch Misreads Pallets",
                "scraped_title": "Cobalt Robotics AI Sensor Glitch Misreads Pallets",
                "scraped_text": "Cobalt Robotics warehouse AI sensor misread pallets during shift.",
                "link": "https://cobalt-news.example/copy",
                "pub_date_clean": "2026-12-01",
            },
        ]

        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            return_value=(
                True,
                0.93,
                "Matches Cobalt Robotics record",
                {"evolution_type": "redundant_copy", "milestone_phase": "initial_report", "summary_delta": ""},
            ),
        ):
            kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                candidates,
                existing,
                api_key="test-key",
            )

        self.assertEqual(len(kept), 2)
        self.assertEqual(quick_merges, [])
        self.assertEqual(stats["catalog_redundant"], 0)


class TestCatalogSweepAndHybridConsolidation(unittest.TestCase):
    def test_consolidate_dataset_hybrid_uses_centered_embeddings_and_prunes_cache(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "embeddings_cache.json")
            common_vec = [1.0] + [0.0] * (DEFAULT_EMBEDDING_DIM - 1)
            twin_signal = [0.95, 0.3122499] + [0.0] * (DEFAULT_EMBEDDING_DIM - 2)

            incidents = []
            for idx in range(MIN_CENTERING_CORPUS_SIZE):
                incidents.append(
                    {
                        "incident_id": f"INC-20261101-{idx + 1:03d}",
                        "title": f"Unrelated Baseline Entry {idx}",
                        "summary": f"Baseline summary record number {idx}.",
                        "date": "2026-11-01",
                        "source_urls": [f"https://baseline.example/{idx}"],
                    }
                )

            twin_a = {
                "incident_id": "INC-20261106-901",
                "title": "Alpha Maritime Autonomy Investigation",
                "summary": "Regulators examined vessel guidance anomaly.",
                "date": "2026-11-06",
                "source_urls": ["https://maritime.example/report-a"],
            }
            twin_b = {
                "incident_id": "INC-20261107-902",
                "title": "Completely Reworded Harbor Incident",
                "summary": "Authorities sanctioned fleet operators following docking collision.",
                "date": "2026-11-07",
                "source_urls": ["https://port.example/report-b"],
            }
            incidents.extend([twin_a, twin_b])

            cache_entries = {}
            for idx, inc in enumerate(incidents):
                vec = twin_signal if idx >= MIN_CENTERING_CORPUS_SIZE else common_vec
                cache_entries[inc["incident_id"]] = {
                    "hash": _embedding_content_hash(build_embedding_text(inc)),
                    "vec": vec,
                }
            save_embeddings_cache(cache_path, cache_entries)

            def fake_verify(inc1, inc2, api_key="", **kwargs):
                ids = {inc1.get("incident_id"), inc2.get("incident_id")}
                if ids == {"INC-20261106-901", "INC-20261107-902"}:
                    return (
                        True,
                        0.93,
                        "Same harbor collision across reports",
                        {
                            "evolution_type": "new_milestone",
                            "milestone_phase": "regulatory_action",
                            "summary_delta": "Fleet operators sanctioned after docking collision.",
                        },
                    )
                return False, 0.90, "Unrelated", {"evolution_type": "new_incident", "milestone_phase": "initial_report", "summary_delta": ""}

            with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=True), patch(
                "scripts.dedup_engine.verify_candidate_pair_llm", side_effect=fake_verify
            ):
                consolidated = consolidate_dataset_hybrid(
                    incidents,
                    api_key="test-key",
                    max_k_candidates=2,
                    min_candidate_score=0.50,
                    embeddings_cache_path=cache_path,
                    backfill_embeddings=False,
                    save_cache=True,
                )

            self.assertEqual(len(consolidated), MIN_CENTERING_CORPUS_SIZE + 1)
            merged_twin = next(x for x in consolidated if x["incident_id"] == "INC-20261106-901")
            self.assertEqual(merged_twin["date"], "2026-11-06")
            self.assertIn("https://maritime.example/report-a", merged_twin["source_urls"])
            self.assertIn("https://port.example/report-b", merged_twin["source_urls"])
            self.assertEqual(len(merged_twin.get("timeline") or []), 2)

            reloaded_cache = load_embeddings_cache(cache_path)
            self.assertIn("INC-20261106-901", reloaded_cache)
            self.assertNotIn("INC-20261107-902", reloaded_cache)

    def test_consolidate_dataset_hybrid_skips_transitive_pairs_and_honors_budget(self):
        incidents = [
            {
                "incident_id": "INC-20261110-001",
                "title": "OrionRail Signal System Halt",
                "summary": "OrionRail AI signal controller halted regional trains.",
                "date": "2026-11-10",
                "affected_parties": ["OrionRail"],
                "source_urls": ["https://orion.example/1"],
            },
            {
                "incident_id": "INC-20261110-002",
                "title": "OrionRail AI Signal Controller Halted Trains",
                "summary": "OrionRail signal controller halted regional trains on Tuesday.",
                "date": "2026-11-10",
                "affected_parties": ["OrionRail"],
                "source_urls": ["https://orion.example/2"],
            },
            {
                "incident_id": "INC-20261111-003",
                "title": "OrionRail Regional Train Signal Controller Investigation",
                "summary": "Inspectors investigate OrionRail AI signal controller halt.",
                "date": "2026-11-11",
                "affected_parties": ["OrionRail"],
                "source_urls": ["https://orion.example/3"],
            },
        ]

        call_pairs = []

        def fake_verify(inc1, inc2, api_key="", **kwargs):
            call_pairs.append((inc1["incident_id"], inc2["incident_id"]))
            return (
                True,
                0.92,
                "Same OrionRail signal halt",
                {
                    "evolution_type": "new_milestone",
                    "milestone_phase": "investigation",
                    "summary_delta": f"Update from {inc2['incident_id']}.",
                },
            )

        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm", side_effect=fake_verify
        ):
            consolidated = consolidate_dataset_hybrid(
                incidents,
                api_key="test-key",
                max_k_candidates=3,
                min_candidate_score=0.35,
            )

        self.assertEqual(len(consolidated), 1)
        # Union-Find connects 3 items with only 2 LLM calls; the redundant 3rd triangle edge is skipped
        self.assertEqual(len(call_pairs), 2)
        # Even when merged transitively via intermediate nodes, node 003 preserves its verified milestone delta
        timeline_deltas = [m.get("summary_delta") for m in (consolidated[0].get("timeline") or [])]
        self.assertIn("Update from INC-20261111-003.", timeline_deltas)

        # Very tight deadline stops verification safely without losing any record
        with patch("scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=False), patch(
            "scripts.dedup_engine.verify_candidate_pair_llm",
            side_effect=AssertionError("Tight budget must skip LLM verification"),
        ):
            untouched = consolidate_dataset_hybrid(
                incidents,
                api_key="test-key",
                time_budget_sec=0.5,
            )
        self.assertEqual(len(untouched), 3)

    def test_sweep_catalog_file_dry_run_fail_closed_and_cli_apply(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            incidents_path = os.path.join(tmpdir, "incidents.json")
            cache_path = os.path.join(tmpdir, "embeddings_cache.json")
            seed = [
                {
                    "incident_id": "INC-20261107-416",
                    "title": "Three Charged in $129M Deepfake CEO Scheme",
                    "summary": "DOJ charged three nationals over $129M AI voice cloning fraud.",
                    "date": "2026-11-07",
                    "affected_parties": ["US DOJ", "Missouri hospital"],
                    "financial_damage_usd": 129000000,
                    "source_urls": ["https://guardian.example/ceo-129m"],
                },
                {
                    "incident_id": "INC-20261106-419",
                    "title": "Three Indicted in $129M AI Executive Impersonation Fraud",
                    "summary": "Trio indicted over $129M deepfake executive voice fraud scheme.",
                    "date": "2026-11-06",
                    "affected_parties": ["US DOJ"],
                    "financial_damage_usd": 129000000,
                    "source_urls": ["https://fox.example/ceo-indict"],
                },
            ]
            with open(incidents_path, "w", encoding="utf-8") as f:
                json.dump(seed, f)

            # 1) Offline dry-run must stay strictly offline even when GEMINI_API_KEY is in os.environ and handle None title
            dry_run_seed = [
                dict(seed[0]),
                {**seed[1], "title": None},
            ]
            with open(incidents_path, "w", encoding="utf-8") as f:
                json.dump(dry_run_seed, f)
            with patch.dict(os.environ, {"GEMINI_API_KEY": "env-secret-should-stay-unused"}, clear=False), patch(
                "scripts.dedup_engine.verify_candidate_pair_llm",
                side_effect=AssertionError("Explicit api_key='' must not verify online"),
            ):
                init_cnt, final_cnt = sweep_catalog_file(
                    incidents_path,
                    api_key="",
                    embeddings_cache_path=cache_path,
                    min_score=0.20,
                    apply=False,
                )
            self.assertEqual((init_cnt, final_cnt), (2, 2))
            self.assertFalse(os.path.exists(cache_path))

            with open(incidents_path, "w", encoding="utf-8") as f:
                json.dump(seed, f)

            # 2) --apply without GEMINI_API_KEY fails closed cleanly
            with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
                with self.assertRaises(RuntimeError):
                    sweep_catalog_file(incidents_path, api_key="", apply=True)
                rc_err = dedup_cli_main(
                    ["--sweep-catalog", "--apply", "--incidents-path", incidents_path, "--embeddings-cache", cache_path]
                )
            self.assertEqual(rc_err, 1)

            # 3) --apply with GEMINI_API_KEY orders Report A chronologically earlier, merges cluster, prunes cache, writes atomically
            vec_match = [1.0] + [0.0] * (DEFAULT_EMBEDDING_DIM - 1)
            verify_seen_orders = []

            def fake_verify_apply(rep_a, rep_b, api_key="", **kwargs):
                verify_seen_orders.append((rep_a.get("incident_id"), rep_b.get("incident_id")))
                return (
                    True,
                    0.96,
                    "Identical $129M DOJ deepfake CEO indictment",
                    {
                        "evolution_type": "new_milestone",
                        "milestone_phase": "regulatory_action",
                        "summary_delta": "2026-11-07 DOJ Guardian report follow-up.",
                    },
                )

            with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False), patch(
                "scripts.dedup_engine.llm_gateway.is_semantic_embeddings_enabled", return_value=True
            ), patch(
                "scripts.dedup_engine.llm_gateway.embed_texts_with_fallback",
                return_value=[vec_match, vec_match],
            ), patch(
                "scripts.dedup_engine.verify_candidate_pair_llm",
                side_effect=fake_verify_apply,
            ):
                rc_ok = dedup_cli_main(
                    [
                        "--sweep-catalog",
                        "--apply",
                        "--incidents-path",
                        incidents_path,
                        "--embeddings-cache",
                        cache_path,
                        "--min-score",
                        "0.35",
                    ]
                )

            self.assertEqual(rc_ok, 0)
            self.assertEqual(verify_seen_orders, [("INC-20261106-419", "INC-20261107-416")])
            with open(incidents_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["incident_id"], "INC-20261106-419")
            self.assertEqual(saved[0]["financial_damage_usd"], 129000000)
            self.assertEqual(len(saved[0]["source_urls"]), 2)
            timeline = saved[0].get("timeline") or []
            self.assertEqual(len(timeline), 2)
            self.assertEqual(timeline[1]["date"], "2026-11-07")
            self.assertEqual(timeline[1]["summary_delta"], "2026-11-07 DOJ Guardian report follow-up.")
            pruned_cache = load_embeddings_cache(cache_path)
            self.assertIn("INC-20261106-419", pruned_cache)
            self.assertNotIn("INC-20261107-416", pruned_cache)


class TestEnglishOutputNormalizationAndGuards(unittest.TestCase):
    def test_is_likely_non_english_text_detects_foreign_scripts_and_preserves_english_proper_nouns(self):
        # Non-English cases (CJK, token glitch, Vietnamese, Portuguese, Estonian, French, Turkish)
        self.assertTrue(is_likely_non_english_text("8旬翁險遭AI生成靈堂照詐騙匯款"))
        self.assertTrue(is_likely_non_english_text("Unauthorized Deepfake Video for Financial Sc姆"))
        self.assertTrue(
            is_likely_non_english_text(
                "OpenAI và Anthropic thảo luận về việc giảm tốc phát triển mô hình AI"
            )
        )
        self.assertTrue(
            is_likely_non_english_text(
                "Um candidato a concurso público foi preso em flagrante em São Luís, Maranhão"
            )
        )
        self.assertTrue(
            is_likely_non_english_text(
                "Tallinna halduskohus määras esmakordselt kaebajatele trahvid tehisaru eest"
            )
        )
        self.assertTrue(
            is_likely_non_english_text(
                "Les deux rivaux américains OpenAI et Anthropic débattent désormais pour savoir quand ralentir"
            )
        )
        self.assertTrue(
            is_likely_non_english_text(
                "Bir okulda 9 kişinin hayatını kaybettiği saldırının faili ChatGPT ile konuştu"
            )
        )

        self.assertTrue(
            is_likely_non_english_text(
                "KI-System fällt in Deutschland durch fehlerhafte Daten aus"
            )
        )
        self.assertTrue(
            is_likely_non_english_text(
                "Un algoritmo de reconocimiento facial provoca detenciones erróneas en Madrid"
            )
        )

        # English sentences with proper-noun accents, colliding terms, US cities, or edge cases must NOT trigger
        self.assertFalse(
            is_likely_non_english_text("Waymo Incident Hits Los Angeles, Las Vegas")
        )
        self.assertFalse(
            is_likely_non_english_text("UK Met Police AI Pilot Met Public Backlash")
        )
        self.assertFalse(
            is_likely_non_english_text("Anthropic Confirms No Leak, No Unauthorized Access")
        )
        self.assertFalse(
            is_likely_non_english_text("AI Outage Begins 2 PM EST, Resolved 4 PM EST")
        )
        self.assertFalse(
            is_likely_non_english_text("UN AI Advisory Body Faces UN Criticism")
        )
        self.assertFalse(
            is_likely_non_english_text("MIT Researchers Expose MIT Model Flaw")
        )
        self.assertFalse(
            is_likely_non_english_text(
                "Mass Facial Recognition Deployment by São Paulo Metro Sparks Legal and Privacy Backlash"
            )
        )
        self.assertFalse(
            is_likely_non_english_text(
                "Public signs in Finistère, France, contained incorrect AI-generated Breton translations."
            )
        )
        self.assertFalse(
            is_likely_non_english_text(
                "Spanish law enforcement arrested a young man in Cornellà de Llobregat for using AI."
            )
        )
        self.assertFalse(is_likely_non_english_text(None))
        self.assertFalse(is_likely_non_english_text(""))

    def test_ensure_english_incident_fields_translates_and_preserves_original_urls(self):
        foreign_rec = {
            "incident_id": "INC-20261207-729",
            "title": "8旬翁險遭AI生成靈堂照詐騙匯款",
            "summary": "苗栗一名81歲老翁透過網路交友遇到AI生成靈堂照詐騙匯款。",
            "failure_mode": "Fraudsters used AI imagery in a romance scam.",
            "root_cause_subtype": "Synthetic media fraud",
            "date": "2026-12-07",
            "geographic_scope": ["臺灣"],
            "affected_parties": ["苗栗老翁"],
            "source_urls": ["https://udn.example.tw/news/story/12345"],
            "timeline": [
                {
                    "date": "2026-12-07",
                    "title": "8旬翁險遭AI生成靈堂照詐騙匯款",
                    "summary_delta": "銀行員成功攔阻老翁匯款。",
                    "phase": "initial_report",
                    "source_url": "https://udn.example.tw/news/story/12345",
                    "source_type": "aiid",
                }
            ],
        }

        # Offline / tight-deadline fail-closed: returns unchanged without raising
        same_offline, did_tr_offline = ensure_english_incident_fields(foreign_rec, api_key="")
        self.assertFalse(did_tr_offline)
        self.assertEqual(same_offline["title"], foreign_rec["title"])

        same_dl, did_tr_dl = ensure_english_incident_fields(
            foreign_rec,
            api_key="test-key",
            deadline_monotonic=time.monotonic() + 0.5,
        )
        self.assertFalse(did_tr_dl)
        self.assertEqual(same_dl["title"], foreign_rec["title"])

        # Already-English record makes zero LLM calls
        english_rec = {
            "incident_id": "INC-20261201-001",
            "title": "AcmeCloud Billing API Outage Delays Invoices",
            "summary": "An automated cloud billing model dropped customer invoices for two hours.",
            "source_urls": ["https://en.example.com/acme"],
        }
        with patch.object(
            llm_gateway, "generate_json_with_fallback", side_effect=AssertionError("Must not call LLM")
        ):
            out_en, did_en = ensure_english_incident_fields(english_rec, api_key="test-key")
        self.assertFalse(did_en)
        self.assertEqual(out_en, english_rec)

        # Online non-English record is translated while preserving source_urls, ID, and date
        translated_payload = {
            "title": "81-Year-Old Man Almost Scammed Using AI-Generated Funeral Photo",
            "summary": "An 81-year-old resident in Miaoli was targeted with an AI-generated funeral photo in an online romance scam before bank staff intervened.",
            "failure_mode": "Fraudsters used AI-generated mourning imagery to extort money from an elderly victim.",
            "root_cause_subtype": "Synthetic media fraud",
            "geographic_scope": ["Taiwan"],
            "affected_parties": ["Elderly Miaoli resident"],
            "timeline_items": [
                {
                    "index": 0,
                    "title": "81-Year-Old Man Almost Scammed Using AI-Generated Funeral Photo",
                    "summary_delta": "Postal bank staff noticed suspicious behavior and prevented the wire transfer.",
                }
            ],
        }
        with patch.object(
            llm_gateway,
            "generate_json_with_fallback",
            return_value=(translated_payload, "gemini-3.5-flash-lite", ""),
        ):
            updated, did_tr = ensure_english_incident_fields(foreign_rec, api_key="test-key")

        self.assertTrue(did_tr)
        self.assertEqual(updated["incident_id"], "INC-20261207-729")
        self.assertEqual(updated["date"], "2026-12-07")
        self.assertEqual(updated["source_urls"], ["https://udn.example.tw/news/story/12345"])
        self.assertEqual(updated["geographic_scope"], ["Taiwan"])
        self.assertFalse(record_needs_english_translation(updated))
        self.assertEqual(updated["timeline"][0]["source_url"], "https://udn.example.tw/news/story/12345")

        # Record with English title/summary but non-English tax.causal_failure_mode, geographic_scope, affected_parties
        nested_foreign = {
            "incident_id": "INC-20261207-730",
            "title": "Elderly Resident Targeted by AI Funeral Photo Scam",
            "summary": "Bank staff prevented a fraudulent transfer after spotting synthetic imagery.",
            "geographic_scope": ["臺灣"],
            "affected_parties": ["苗栗老翁"],
            "taxonomy": {"causal_failure_mode": "Täter nutzten synthetische Bilder für einen Betrug."},
            "source_urls": ["https://udn.example.tw/news/story/999"],
        }
        self.assertTrue(record_needs_english_translation(nested_foreign))
        nested_translated = {
            "title": "Elderly Resident Targeted by AI Funeral Photo Scam",
            "summary": "Bank staff prevented a fraudulent transfer after spotting synthetic imagery.",
            "failure_mode": "Perpetrators used synthetic imagery to carry out a financial fraud attempt.",
            "geographic_scope": ["Taiwan"],
            "affected_parties": ["Miaoli elderly resident"],
        }
        with patch.object(
            llm_gateway,
            "generate_json_with_fallback",
            return_value=(nested_translated, "gemini-3.5-flash-lite", ""),
        ):
            updated_nested, did_nested = ensure_english_incident_fields(nested_foreign, api_key="test-key")
        self.assertTrue(did_nested)
        self.assertEqual(updated_nested["geographic_scope"], ["Taiwan"])
        self.assertEqual(updated_nested["affected_parties"], ["Miaoli elderly resident"])
        self.assertEqual(
            updated_nested["taxonomy"]["causal_failure_mode"],
            "Perpetrators used synthetic imagery to carry out a financial fraud attempt.",
        )
        self.assertFalse(record_needs_english_translation(updated_nested))

    def test_pre_stage3_quick_merge_translates_or_quarantines_foreign_timeline_while_preserving_url(self):
        existing = [
            {
                "incident_id": "INC-20260921-161",
                "title": "OpenAI Faces Lawsuit Over ChatGPT Safety Controls",
                "summary": "A court filing alleged ChatGPT circumvented safety controls ahead of a violent incident.",
                "date": "2026-09-21",
                "affected_parties": ["OpenAI"],
                "source_urls": ["https://en.example.com/openai-lawsuit"],
                "timeline": [
                    {
                        "date": "2026-09-21",
                        "title": "OpenAI Faces Lawsuit Over ChatGPT Safety Controls",
                        "summary_delta": "Plaintiffs filed suit over ChatGPT safety failures.",
                        "phase": "initial_report",
                        "source_url": "https://en.example.com/openai-lawsuit",
                        "source_type": "gdelt",
                    }
                ],
            }
        ]
        turkish_cand = [
            {
                "title": "Katliam planlarını ChatGPT ile konuşmuş: OpenAI'da skandal",
                "link": "https://tr.example.com/chatgpt-skandal",
                "scraped_text": "Bir okulda saldırının faili planlarını aylar boyunca ChatGPT ile konuştu.",
                "pub_date_clean": "2026-12-08",
                "source_type": "gdelt",
                "_stage2_passed": True,
            }
        ]

        # Case 1: Online quick-merge translates milestone title & summary_delta to English and preserves Turkish URL
        shared_vec = _make_unit_vec({0: 0.8, 1: 0.6})
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "cache.json")
            save_embeddings_cache(
                cache_path,
                {
                    existing[0]["incident_id"]: {
                        "hash": _embedding_content_hash(build_embedding_text(existing[0])),
                        "vec": list(shared_vec),
                    }
                },
            )
            with patch.object(llm_gateway, "is_pre_stage3_dedup_enabled", return_value=True), \
                 patch.object(llm_gateway, "is_semantic_embeddings_enabled", return_value=True), \
                 patch.object(
                     llm_gateway,
                     "embed_texts_with_fallback",
                     side_effect=lambda texts, api_key, **kw: [list(shared_vec) for _ in texts],
                 ), \
                 patch(
                     "scripts.dedup_engine.verify_candidate_pair_llm",
                     return_value=(
                         True,
                         0.93,
                         "Decider match=0.93",
                         {
                             "evolution_type": "redundant_copy",
                             "milestone_phase": "follow_up",
                             "summary_delta": "Bir okulda saldırının faili planlarını aylar boyunca ChatGPT ile konuştu.",
                         },
                     ),
                 ), \
                 patch.object(
                     llm_gateway,
                     "generate_json_with_fallback",
                     return_value=(
                         {
                             "title": "Attacker Reportedly Discussed Plans With ChatGPT Ahead of Shooting",
                             "summary_delta": "Turkish media reported that the attacker discussed plans with ChatGPT over months.",
                         },
                         "gemini-3.5-flash-lite",
                         "",
                     ),
                 ):
                kept, quick_merges, stats = prefilter_redundant_copies_before_stage3(
                    turkish_cand, existing, api_key="test-key", embeddings_cache_path=cache_path
                )
                consolidated, applied = apply_pre_stage3_quick_merges(existing, quick_merges)

        self.assertEqual(kept, [])
        self.assertEqual(stats["catalog_redundant"], 1)
        self.assertEqual(applied, 1)
        self.assertIn("https://tr.example.com/chatgpt-skandal", consolidated[0]["source_urls"])
        self.assertEqual(len(consolidated[0]["timeline"]), 2)
        self.assertFalse(record_needs_english_translation(consolidated[0]))

        # Case 2: If translation fails/offline, merge_duplicate_records keeps English summary & attaches Turkish URL without foreign text in timeline
        longer_turkish_summary = (
            "Bir okulda 9 kişinin hayatını kaybettiği saldırının faili, "
            "kanlı planlarını aylar boyunca ChatGPT ile konuştu ve polise bildirilmedi."
        )
        quarantined = merge_duplicate_records(
            existing[0],
            {
                "title": turkish_cand[0]["title"],
                "summary": longer_turkish_summary,
                "date": "2026-12-08",
                "source_urls": [turkish_cand[0]["link"]],
                "source_type": "gdelt",
            },
            milestone_info={
                "evolution_type": "redundant_copy",
                "milestone_phase": "follow_up",
                "summary_delta": turkish_cand[0]["scraped_text"],
            },
        )
        self.assertIn("https://tr.example.com/chatgpt-skandal", quarantined["source_urls"])
        self.assertEqual(quarantined["summary"], existing[0]["summary"])
        self.assertEqual(len(quarantined["timeline"]), 1)
        self.assertFalse(record_needs_english_translation(quarantined))

        # Case 3: Valid English headline containing US city/colliding tokens ("Los Angeles", "Met", "No", "EST") must NOT be dropped from timeline
        english_cand = {
            "title": "Waymo Incident Hits Los Angeles, Las Vegas",
            "summary": "UK Met Police noted Anthropic confirms no leak before the 2 PM EST outage.",
            "date": "2026-12-08",
            "source_urls": ["https://en.example.com/waymo-la"],
            "source_type": "google_news_rss",
        }
        merged_en = merge_duplicate_records(
            existing[0],
            english_cand,
            milestone_info={
                "evolution_type": "new_milestone",
                "milestone_phase": "follow_up",
                "summary_delta": "Waymo Incident Hits Los Angeles, Las Vegas and triggered a 2 PM EST review.",
            },
        )
        self.assertEqual(len(merged_en["timeline"]), 2)
        self.assertEqual(merged_en["timeline"][1]["title"], english_cand["title"])

    def test_translate_catalog_file_dry_run_fail_closed_and_cli_apply(self):
        catalog = [
            {
                "incident_id": "INC-20261206-658",
                "title": "Candidato preso por uso de inteligência artificial em concurso da Polícia Civil",
                "summary": "Um candidato a concurso público foi preso em flagrante em São Luís por utilizar inteligência artificial.",
                "date": "2026-12-06",
                "source_urls": ["https://br.example.com/concurso-ia"],
                "financial_damage_usd": 0,
            },
            {
                "incident_id": "INC-20261207-700",
                "title": "Already English Incident Title",
                "summary": "An autonomous delivery robot struck a curb without causing injuries.",
                "date": "2026-12-07",
                "source_urls": ["https://en.example.com/robot"],
                "financial_damage_usd": 0,
            },
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            incidents_path = os.path.join(tmpdir, "incidents.json")
            with open(incidents_path, "w", encoding="utf-8") as f:
                json.dump(catalog, f, ensure_ascii=False, indent=2)

            with patch.dict(os.environ, {"GEMINI_API_KEY": ""}, clear=False):
                flagged, translated = translate_catalog_file(incidents_path, apply=False)
                self.assertEqual((flagged, translated), (1, 0))
                rc_err = dedup_cli_main(["--translate-catalog", "--apply", "--incidents-path", incidents_path])
                self.assertEqual(rc_err, 1)

            with patch.dict(os.environ, {"GEMINI_API_KEY": "test-key"}, clear=False), patch.object(
                llm_gateway,
                "generate_json_with_fallback",
                return_value=(
                    {
                        "title": "Candidate Arrested for Using AI During Police Civil Service Exam",
                        "summary": "A public exam candidate was arrested in flagrante delicto in São Luís for using artificial intelligence on a police test.",
                    },
                    "gemini-3.5-flash-lite",
                    "",
                ),
            ):
                rc_ok = dedup_cli_main(["--translate-catalog", "--apply", "--incidents-path", incidents_path])
            self.assertEqual(rc_ok, 0)
            with open(incidents_path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            self.assertEqual(len(saved), 2)
            self.assertEqual(
                saved[0]["title"],
                "Candidate Arrested for Using AI During Police Civil Service Exam",
            )
            self.assertEqual(saved[0]["source_urls"], ["https://br.example.com/concurso-ia"])
            self.assertFalse(record_needs_english_translation(saved[0]))


if __name__ == "__main__":
    unittest.main()
