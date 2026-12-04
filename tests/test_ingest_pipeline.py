"""
Unit Tests for Ingestion Pipeline Core Deterministic Functions (scripts/ingest.py)
Following the strict Arrange - Act - Assert (AAA) pattern.
100% self-contained: 0 external network requests, 0 API tokens required.
"""

import unittest
from datetime import datetime, timedelta
import os
import json
import time
from unittest.mock import patch, MagicMock

from scripts.ingest import (
    sanitize_incident_date,
    extract_key_entities,
    _load_harvest_keywords,
    fetch_arxiv,
    fetch_aiid_rss,
    fetch_google_news,
    fetch_google_news_multilane,
    filter_known_candidate_urls,
    unwrap_google_news_link,
    batch_scrape_candidates,
    safe_requests_get,
    _URL_DECODE_CACHE,
    _URL_DECODE_LOCK,
)
from scripts.clean_and_enrich_incidents import estimate_financial_damage


class TestDateSanitization(unittest.TestCase):
    """
    Unit Tests focusing on date boundary guardrails and invalid format resilience.
    """

    def test_valid_past_date_is_preserved(self):
        # --- ARRANGE ---
        valid_date = "2026-08-15"

        # --- ACT ---
        result = sanitize_incident_date(valid_date)

        # --- ASSERT ---
        self.assertEqual(result, "2026-08-15")

    def test_future_date_corrected_to_publication_date(self):
        """
        Guarantees that hallucinations with future dates are clamped to the publication date.
        """
        # --- ARRANGE ---
        future_date = (datetime.now() + timedelta(days=90)).strftime("%Y-%m-%d")
        pub_date = "2026-09-10"

        # --- ACT ---
        result = sanitize_incident_date(future_date, pub_date_clean=pub_date)

        # --- ASSERT ---
        self.assertEqual(result, pub_date)

    def test_future_date_corrected_to_today_when_no_pub_date(self):
        # --- ARRANGE ---
        future_date = (datetime.now() + timedelta(days=365)).strftime("%Y-%m-%d")
        today = datetime.now().strftime("%Y-%m-%d")

        # --- ACT ---
        result = sanitize_incident_date(future_date, pub_date_clean="")

        # --- ASSERT ---
        self.assertEqual(result, today)

    def test_corrupted_or_non_iso_date_returns_fallback(self):
        # --- ARRANGE ---
        corrupt_inputs = [
            "N/A",
            "yesterday",
            "2026/08/15",
            "invalid-date-string",
            "",
            None
        ]
        pub_date = "2026-09-01"

        # --- ACT & ASSERT ---
        for raw in corrupt_inputs:
            with self.subTest(raw=raw):
                res = sanitize_incident_date(raw, pub_date_clean=pub_date)
                self.assertEqual(res, pub_date)


class TestHarvestKeywordsConfiguration(unittest.TestCase):
    """
    Unit Tests for config/harvest_keywords.json integrity and loader resilience.
    """

    def test_harvest_keywords_json_has_all_required_sections(self):
        # --- ARRANGE & ACT ---
        keywords = _load_harvest_keywords()

        # --- ASSERT ---
        self.assertIn("rss", keywords)
        self.assertIn("gdelt", keywords)
        self.assertIn("subjects", keywords["rss"])
        self.assertIn("incidents", keywords["rss"])
        self.assertIn("url_entities", keywords["gdelt"])
        self.assertIn("organizations", keywords["gdelt"])
        self.assertIn("incident_keywords", keywords["gdelt"])
        self.assertIn("exclude_url_terms", keywords["gdelt"])

        self.assertIn("arxiv", keywords)
        self.assertIn("categories", keywords["arxiv"])
        self.assertIn("keywords", keywords["arxiv"])

    def test_keywords_contain_no_empty_strings(self):
        # --- ARRANGE ---
        keywords = _load_harvest_keywords()

        # --- ACT & ASSERT ---
        for section, sub in [
            ("rss", "subjects"),
            ("rss", "incidents"),
            ("gdelt", "url_entities"),
            ("gdelt", "organizations"),
            ("gdelt", "incident_keywords"),
            ("arxiv", "categories"),
            ("arxiv", "keywords")
        ]:
            items = keywords[section][sub]
            self.assertGreater(len(items), 0, f"{section}.{sub} must not be empty.")
            for item in items:
                self.assertTrue(bool(item.strip()), f"Empty item found in {section}.{sub}")


class TestKeyEntityExtraction(unittest.TestCase):
    """
    Unit Tests for extract_key_entities.
    """

    def test_extracts_significant_words_ignoring_stopwords(self):
        # --- ARRANGE ---
        text = "The Anthropic and OpenAI models were used for unauthorized intrusion"

        # --- ACT ---
        entities = extract_key_entities(text)

        # --- ASSERT ---
        self.assertIn("anthropic", entities)
        self.assertIn("openai", entities)
        self.assertIn("unauthorized", entities)
        self.assertIn("intrusion", entities)
        # Stopwords must be filtered out
        self.assertNotIn("the", entities)
        self.assertNotIn("and", entities)
        self.assertNotIn("were", entities)
        self.assertNotIn("for", entities)

    def test_handles_empty_or_none_safely(self):
        # --- ARRANGE / ACT / ASSERT ---
        self.assertEqual(extract_key_entities(""), set())
        self.assertEqual(extract_key_entities(None), set())


class TestArXivHarvester(unittest.TestCase):
    """
    Unit Tests for ArXiv multi-category recent harvester HTML parsing, tagging, and resilience.
    """

    MOCK_RECENT_HTML = """
    <dl>
      <dt><a href="/abs/2609.12345" title="Abstract">arXiv:2609.12345</a></dt>
      <dd>
        <div class="list-title"><span class="descriptor">Title:</span>Jailbreak Attacks on LLM Autonomous Frontier Models</div>
        <div class="list-subjects"><span class="primary-subject">Cryptography and Security (cs.CR)</span></div>
        <p class="mathjax">Comprehensive empirical evaluation of prompt injection vectors.</p>
      </dd>
    </dl>
    """

    @patch("scripts.ingest.safe_requests_get")
    def test_fetch_arxiv_extracts_and_tags_correctly(self, mock_safe_get):
        # --- ARRANGE ---
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = self.MOCK_RECENT_HTML
        mock_safe_get.return_value = mock_resp

        # --- ACT ---
        results = fetch_arxiv(max_items=5)

        # --- ASSERT ---
        self.assertGreaterEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["source_type"], "arxiv")
        self.assertIn("Jailbreak Attacks", item["title"])
        self.assertEqual(item["link"], "https://arxiv.org/abs/2609.12345")
        self.assertEqual(item["pub_date_clean"], datetime.now().strftime("%Y-%m-%d"))
        self.assertIn("prompt injection", item["description"])

    @patch("scripts.ingest.safe_requests_get", return_value=None)
    @patch("urllib.request.urlopen", side_effect=Exception("Network timeout"))
    def test_fetch_arxiv_handles_total_network_failure_cleanly(self, mock_urlopen, mock_safe_get):
        # --- ARRANGE / ACT ---
        results = fetch_arxiv(max_items=5)

        # --- ASSERT ---
        self.assertEqual(results, [])


class TestAIIDHarvester(unittest.TestCase):
    """
    Unit Tests for AI Incident Database (AIID) RSS parsing, tagging, and error resilience.
    """

    MOCK_RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>AI Incident Database</title>
        <item>
          <title>Autonomous Delivery Robot Collides With Pedestrian</title>
          <link>https://example.com/news/delivery-robot-accident</link>
          <pubDate>Thu, 10 Sep 2026 00:00:00 GMT</pubDate>
          <description>&lt;p&gt;A self-driving delivery unit failed to yield at crosswalk.&lt;/p&gt;</description>
        </item>
      </channel>
    </rss>
    """

    @patch("urllib.request.urlopen")
    def test_fetch_aiid_rss_extracts_and_tags_correctly(self, mock_urlopen):
        # --- ARRANGE ---
        mock_resp = MagicMock()
        mock_resp.read.return_value = self.MOCK_RSS_XML
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        # --- ACT ---
        results = fetch_aiid_rss(max_items=5)

        # --- ASSERT ---
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["source_type"], "aiid")
        self.assertEqual(item["title"], "Autonomous Delivery Robot Collides With Pedestrian")
        self.assertEqual(item["link"], "https://example.com/news/delivery-robot-accident")
        self.assertEqual(item["pub_date_clean"], "2026-09-10")
        self.assertIn("self-driving delivery unit", item["description"])
        self.assertNotIn("<p>", item["description"])

    @patch("urllib.request.urlopen", side_effect=Exception("Connection refused"))
    def test_fetch_aiid_rss_handles_network_failure_cleanly(self, mock_urlopen):
        # --- ARRANGE / ACT ---
        results = fetch_aiid_rss(max_items=5)

        # --- ASSERT ---
        self.assertEqual(results, [])


class TestMultiLaneHarvester(unittest.TestCase):
    """
    Unit Tests for Multi-Lane Topic-Partitioned Harvester and Lane Keyword Completeness.
    """

    def test_all_subjects_and_incidents_covered_in_lanes(self):
        kw = _load_harvest_keywords()
        all_subjects = set(kw.get("rss", {}).get("subjects", []))
        all_incidents = set(kw.get("rss", {}).get("incidents", []))
        lanes = kw.get("rss", {}).get("lanes", {})

        self.assertGreaterEqual(len(lanes), 5, "Must have at least 5 structured topic lanes.")

        covered_subjects = set()
        covered_incidents = set()
        for lane_cfg in lanes.values():
            covered_subjects.update(lane_cfg.get("subjects", []))
            covered_incidents.update(lane_cfg.get("incidents", []))

        # 100% Keyword Retention Check
        missing_subjects = all_subjects - covered_subjects
        missing_incidents = all_incidents - covered_incidents
        self.assertEqual(missing_subjects, set(), f"Missing subjects from lanes: {missing_subjects}")
        self.assertEqual(missing_incidents, set(), f"Missing incident terms from lanes: {missing_incidents}")

    @patch("scripts.ingest.fetch_google_news")
    def test_fetch_google_news_multilane_aggregates_and_deduplicates(self, mock_fetch_gnews):
        # Mock sub-query responses with duplicate URLs
        mock_fetch_gnews.return_value = [
            {"title": "OpenAI Agent Data Leak", "link": "https://example.com/openai-leak", "pub_date_clean": "2026-09-25"},
            {"title": "Anthropic Prompt Injection", "link": "https://example.com/anthropic-pi", "pub_date_clean": "2026-09-25"}
        ]

        results = fetch_google_news_multilane(max_per_lane=2, max_total_items=10)

        self.assertGreaterEqual(len(results), 2)
        urls = [r["link"] for r in results]
        self.assertEqual(len(urls), len(set(urls)), "Multilane results must be strictly deduplicated by URL.")




    def test_filter_known_candidate_urls_skips_existing_and_deduplicates_batch(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
            json.dump([
                {
                    "incident_id": "INC-20261019-335",
                    "source_urls": ["https://g1.globo.com/mg/noticia/case.ghtml"],
                    "timeline": [
                        {"source_url": "https://tribunademinas.com.br/noticias/case2.html"}
                    ]
                }
            ], tmp)
            tmp_path = tmp.name

        try:
            candidates = [
                {"title": "Already in source_urls", "link": "https://www.g1.globo.com/mg/noticia/case.ghtml?utm_source=rss"},
                {"title": "Already in timeline", "link": "http://tribunademinas.com.br/noticias/case2.html/"},
                {"title": "Brand new article", "link": "https://reuters.com/tech/new-incident"},
                {"title": "Duplicate in same batch", "link": "https://www.reuters.com/tech/new-incident?ref=tw"}
            ]
            filtered = filter_known_candidate_urls(candidates, incidents_path=tmp_path)
            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0]["title"], "Brand new article")
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)



class TestArXivResearchGuardrails(unittest.TestCase):
    """
    Guarantees that ArXiv research papers/benchmarks are classified with $0 financial damage
    and theoretical/potential attributes to avoid distorting real-world incident metrics.
    """

    def test_arxiv_paper_financial_damage_is_strictly_zero(self):
        # --- ARRANGE ---
        # ArXiv record containing breach/lawsuit words that would otherwise trigger empirical damage rules
        arxiv_paper = {
            "title": "[ArXiv] Jailbreaking Frontier LLMs via Autonomous Agent Exploit and Breach",
            "summary": "This research analyzes vulnerability exploits and potential data breach vectors.",
            "severity": "critical",
            "source_type": "arxiv"
        }

        # --- ACT ---
        usd, methodology = estimate_financial_damage(arxiv_paper)

        # --- ASSERT ---
        self.assertEqual(usd, 0, "ArXiv academic papers must strictly evaluate to $0 financial damage.")
        self.assertEqual(methodology, "theoretical_academic")

    def test_operational_incident_evaluates_damage_normally(self):
        # --- ARRANGE ---
        # Real-world incident with an explicit damages claim
        real_incident = {
            "title": "Major AI Company Sued for $12.5 Million in Class Action Lawsuit",
            "summary": "Lawsuit filed in federal court demanding $12.5 million in damages for copyright infringement.",
            "severity": "critical",
            "source_type": "google_news_rss"
        }

        # --- ACT ---
        usd, methodology = estimate_financial_damage(real_incident)

        # --- ASSERT ---
        self.assertEqual(usd, 12_500_000)
        self.assertEqual(methodology, "explicit_confirmed")


class TestIngestionHarvesterInvariants(unittest.TestCase):
    """
    Guarantees compliance with Harvester query boundaries, XML entity security, and URL unwrapping.
    """

    def test_google_news_rss_queries_strictly_under_160_chars(self):
        """
        ARCHITECTURAL INVARIANT 1:
        Search engines (Google News RSS) silently drop results on Boolean queries exceeding 160 characters.
        Verifies that every generated chunk across all lanes remains <= 160 characters.
        """
        kw = _load_harvest_keywords()
        lanes = kw.get("rss", {}).get("lanes", {})
        self.assertTrue(len(lanes) > 0, "At least one RSS lane must be configured.")

        for lane_key, lane_cfg in lanes.items():
            subjects = lane_cfg.get("subjects", [])
            incidents = lane_cfg.get("incidents", [])

            s_chunks = [subjects[i:i+4] for i in range(0, len(subjects), 4)]
            i_chunks = [incidents[i:i+4] for i in range(0, len(incidents), 4)]

            for s_c in s_chunks:
                for i_c in i_chunks:
                    s_str = " OR ".join(f'"{s}"' for s in s_c)
                    i_str = " OR ".join(f'"{i}"' for i in i_c)
                    sub_query = f"({s_str}) AND ({i_str})"
                    self.assertLessEqual(
                        len(sub_query),
                        160,
                        f"Sub-query in lane '{lane_key}' exceeds 160 chars ({len(sub_query)} chars): '{sub_query}'"
                    )

    @patch("urllib.request.urlopen")
    def test_xml_entity_injection_xxe_payload_rejected(self, mock_urlopen):
        """
        Guarantees that XML Entity Injection (XXE) payloads with DOCTYPE/ENTITY are discarded
        prior to parsing, preventing external entity inclusion and SSRF.
        """
        # --- ARRANGE ---
        malicious_xml = b"""<?xml version="1.0"?>
        <!DOCTYPE data [
          <!ENTITY xxe SYSTEM "http://169.254.169.254/latest/meta-data/">
        ]>
        <rss version="2.0"><channel><title>&xxe;</title></channel></rss>"""

        mock_resp = MagicMock()
        mock_resp.read.return_value = malicious_xml
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        # --- ACT ---
        gnews_results = fetch_google_news("test query", max_items=5)
        aiid_results = fetch_aiid_rss(max_items=5)

        # --- ASSERT ---
        self.assertEqual(gnews_results, [], "fetch_google_news must reject XML with DOCTYPE/ENTITY payloads.")
        self.assertEqual(aiid_results, [], "fetch_aiid_rss must reject XML with DOCTYPE/ENTITY payloads.")

    def test_unwrap_google_news_link_returns_original_if_not_google_news(self):
        # --- ARRANGE ---
        direct_url = "https://www.reuters.com/technology/ai-investigation-2026"

        # --- ACT ---
        unwrapped = unwrap_google_news_link(direct_url)

        # --- ASSERT ---
        self.assertEqual(unwrapped, direct_url)

    def test_unwrap_google_news_link_graceful_fallback_on_decoder_exception(self):
        wrapped_url = "https://news.google.com/rss/articles/CBMiMWh0dHBzOi8vd3d3LmJlcmxpbjI0LmRlL25ld3MvcHJvdGVzdC1haS1kcm9uZXMuaHRtbNIBAA?oc=5"
        mock_decoder = MagicMock()
        mock_decoder.new_decoderv1.side_effect = RuntimeError("Decoder crash")

        with patch.dict("sys.modules", {"googlenewsdecoder": mock_decoder}):
            result = unwrap_google_news_link(wrapped_url)
            self.assertEqual(result, wrapped_url, "Must gracefully fallback to wrapped URL if decoder raises an exception.")


class TestConcurrentScrapingAndSafeHttp(unittest.TestCase):
    """
    Unit Tests for Stage 1.5 concurrent batch scraping, bounded unwrap_google_news_link,
    and safe_requests_get redirect/timeout guardrails.
    100% self-contained: 0 network requests, 0 external dependencies.
    """

    def test_batch_scrape_candidates_populates_scraped_fields(self):
        # --- ARRANGE ---
        candidates = [
            {"id": f"c_{i}", "link": f"https://example.com/art-{i}", "title": f"Title {i}"}
            for i in range(5)
        ]

        def mock_fetch(url, reported_by_samples=None, search_title=""):
            return {
                "title": f"Scraped {search_title}",
                "full_text": f"Scraped full body text for {url} with sufficient length to qualify."
            }

        # --- ACT ---
        with patch("scripts.ingest.fetch_full_text_and_title", side_effect=mock_fetch):
            results = batch_scrape_candidates(candidates, max_workers=4)

        # --- ASSERT ---
        self.assertEqual(len(results), 5)
        for cand in results:
            self.assertTrue(cand["scraped_title"].startswith("Scraped Title"))
            self.assertIn("Scraped full body text", cand["scraped_text"])

    def test_batch_scrape_candidates_skips_already_scraped(self):
        # --- ARRANGE ---
        candidates = [
            {"id": "c_pre", "link": "https://example.com/pre", "scraped_text": "Already scraped body."}
        ]

        # --- ACT ---
        with patch("scripts.ingest.fetch_full_text_and_title") as mock_fetch:
            results = batch_scrape_candidates(candidates, max_workers=2)

        # --- ASSERT ---
        mock_fetch.assert_not_called()
        self.assertEqual(results[0]["scraped_text"], "Already scraped body.")

    def test_batch_scrape_candidates_handles_exceptions_gracefully(self):
        # --- ARRANGE ---
        candidates = [
            {"id": "c_err", "link": "https://example.com/error", "title": "Error article"}
        ]

        # --- ACT ---
        with patch("scripts.ingest.fetch_full_text_and_title", side_effect=RuntimeError("Scrape exploded")):
            results = batch_scrape_candidates(candidates, max_workers=2)

        # --- ASSERT ---
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].get("scraped_title"), "")
        self.assertEqual(results[0].get("scraped_text"), "")

    def test_unwrap_google_news_link_timeout_returns_original_url(self):
        # --- ARRANGE ---
        test_url = "https://news.google.com/rss/articles/CBMiTimeoutArticleTest"
        with _URL_DECODE_LOCK:
            _URL_DECODE_CACHE.pop(test_url, None)

        def hanging_decoder(url):
            time.sleep(1.0)
            return {"status": True, "decoded_url": "https://example.com/decoded"}

        mock_decoder = MagicMock(new_decoderv1=hanging_decoder)

        # --- ACT ---
        with patch.dict("sys.modules", {"googlenewsdecoder": mock_decoder}):
            t0 = time.time()
            res = unwrap_google_news_link(test_url, timeout=0.1)
            elapsed = time.time() - t0

        # --- ASSERT ---
        self.assertEqual(res, test_url, "Must fallback to original URL on timeout.")
        self.assertLess(elapsed, 0.6, f"Timeout took too long: {elapsed:.2f}s")

    def test_unwrap_google_news_link_cache_hit(self):
        # --- ARRANGE ---
        cached_url = "https://news.google.com/rss/articles/CBMiCachedArticleTest"
        decoded_url = "https://example.com/already-decoded"
        with _URL_DECODE_LOCK:
            _URL_DECODE_CACHE[cached_url] = decoded_url

        # --- ACT ---
        res = unwrap_google_news_link(cached_url)

        # --- ASSERT ---
        self.assertEqual(res, decoded_url, "Must return cached decoded URL immediately without calling decoder.")

    def test_safe_requests_get_redirect_limit_and_close(self):
        # --- ARRANGE ---
        mock_resp = MagicMock()
        mock_resp.is_redirect = True
        mock_resp.status_code = 302
        mock_resp.headers = {"Location": "http://example.com/loop"}
        mock_resp.close = MagicMock()

        # --- ACT ---
        with patch("scripts.ingest.is_safe_public_url", return_value=True), \
             patch("requests.get", return_value=mock_resp):
            res = safe_requests_get("http://example.com/start", headers={}, max_redirects=2)

        # --- ASSERT ---
        self.assertIsNone(res, "Infinite redirect loop must return None when max_redirects exceeded.")
        self.assertGreaterEqual(mock_resp.close.call_count, 2, "Stream close() must be invoked on redirect hops.")

    def test_safe_requests_get_timeout_returns_none(self):
        # --- ARRANGE ---
        import requests
        with patch("scripts.ingest.is_safe_public_url", return_value=True), \
             patch("requests.get", side_effect=requests.exceptions.Timeout("Connection timed out")):
            # --- ACT ---
            res = safe_requests_get("http://example.com/timeout", headers={})

            # --- ASSERT ---
            self.assertIsNone(res, "Timeout must be caught safely and return None.")


class TestRecallOptimizationsAndAdditionalSourcesWiring(unittest.TestCase):
    """
    Regression tests for Stage 1 recall optimizations (recency windowing, evergreen skip
    before quota, strided chunk traversal + dynamic keyword weaving, <=160 char query bound),
    Stage 1.5/2 pre_scraped_text & blocked-scrape fallback, and Stage 1 additional sources wiring.
    100% deterministic and offline.
    """

    @patch("urllib.request.urlopen")
    def test_fetch_google_news_appends_recency_when_and_respects_160_char_limit(self, mock_urlopen):
        import urllib.parse

        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>OpenAI API Leak - Reuters</title>
            <link>https://example.com/openai-leak</link>
            <pubDate>Thu, 03 Dec 2026 08:00:00 GMT</pubDate>
            <description>Summary of leak.</description>
          </item>
        </channel></rss>"""
        mock_resp = MagicMock()
        mock_resp.read.return_value = rss_xml
        mock_resp.__enter__.return_value = mock_resp
        mock_urlopen.return_value = mock_resp

        # Normal query with recency_days=7 appends when:7d
        results = fetch_google_news('("OpenAI" OR "ChatGPT") AND ("leak" OR "breach")', max_items=5, recency_days=7)
        self.assertEqual(len(results), 1)
        req_arg = mock_urlopen.call_args[0][0]
        decoded_q = urllib.parse.parse_qs(urllib.parse.urlparse(req_arg.full_url).query)["q"][0]
        self.assertIn("when:7d", decoded_q)
        self.assertLessEqual(len(decoded_q), 160)

        # Near-limit query (158 chars) must NOT exceed 160 chars even with recency_days=7
        mock_urlopen.reset_mock()
        long_query = "a" * 158
        fetch_google_news(long_query, max_items=5, recency_days=7)
        req_arg_long = mock_urlopen.call_args[0][0]
        decoded_q_long = urllib.parse.parse_qs(urllib.parse.urlparse(req_arg_long.full_url).query)["q"][0]
        self.assertLessEqual(len(decoded_q_long), 160)
        self.assertNotIn("when:7d", decoded_q_long)

        # Over-limit query (>160 chars) must be truncated to <=160 chars
        mock_urlopen.reset_mock()
        fetch_google_news("b" * 210, max_items=5, recency_days=7)
        req_arg_over = mock_urlopen.call_args[0][0]
        decoded_q_over = urllib.parse.parse_qs(urllib.parse.urlparse(req_arg_over.full_url).query)["q"][0]
        self.assertLessEqual(len(decoded_q_over), 160)

    @patch("scripts.ingest.get_top_dynamic_keywords_for_lane", return_value={"subjects": [], "incidents": []})
    @patch("scripts.ingest.fetch_google_news")
    def test_multilane_skips_known_evergreen_articles_before_consuming_lane_quota(
        self, mock_fetch_gnews, mock_dyn_kw
    ):
        known_url = "https://example.com/evergreen-known-incident"
        known_title = "Evergreen Known AI Incident"
        call_counts = {}

        def fake_fetch(query, max_items=5, recency_days=7):
            call_counts[query] = call_counts.get(query, 0) + 1
            total_calls = sum(call_counts.values())
            # First wave of queries returns only already-known evergreen articles
            if total_calls <= 7:
                return [
                    {"title": known_title, "link": known_url, "pub_date_clean": "2026-11-01"},
                    {"title": "Another Known Title", "link": "https://example.com/other-known", "pub_date_clean": "2026-11-02"},
                ]
            # Subsequent chunks return novel articles
            return [
                {
                    "title": f"Novel Incident Chunk {total_calls}",
                    "link": f"https://example.com/novel-{total_calls}",
                    "pub_date_clean": "2026-12-03",
                }
            ]

        mock_fetch_gnews.side_effect = fake_fetch

        results = fetch_google_news_multilane(
            max_per_lane=2,
            max_total_items=14,
            recency_days=7,
            known_urls={known_url},
            known_titles={"another known title"},
        )

        # Known articles must be skipped before consuming max_per_lane, allowing later chunks to yield novel hits
        self.assertGreaterEqual(len(results), 7)
        returned_links = {r["link"] for r in results}
        self.assertNotIn(known_url, returned_links)
        self.assertNotIn("https://example.com/other-known", returned_links)
        for r in results:
            self.assertTrue(r["link"].startswith("https://example.com/novel-"))

    def test_multilane_strided_traversal_dynamic_weaving_and_all_subqueries_under_160_chars(self):
        from scripts.ingest import (
            _pack_query_chunks,
            _format_bounded_rss_subquery,
            _weave_dynamic_terms,
        )

        # 1) Every packed & formatted sub-query across ALL lanes in config/harvest_keywords.json stays <= 160 chars with when:7d
        kw = _load_harvest_keywords()
        lanes = kw.get("rss", {}).get("lanes", {})
        when_len = len(" when:7d")
        max_base_chars = 160 - when_len
        s_part_budget = max(35, (max_base_chars - 9) // 2 + 4)
        i_part_budget = max(35, max_base_chars - 9 - s_part_budget)

        for lane_key, lane_cfg in lanes.items():
            s_chunks = _pack_query_chunks(lane_cfg["subjects"], max_terms=4, max_part_chars=s_part_budget)
            i_chunks = _pack_query_chunks(lane_cfg["incidents"], max_terms=4, max_part_chars=i_part_budget)
            for s_c in s_chunks:
                for i_c in i_chunks:
                    sub_query = _format_bounded_rss_subquery(s_c, i_c, max_base_chars=max_base_chars)
                    self.assertLessEqual(
                        len(f"{sub_query} when:7d"),
                        160,
                        f"Lane '{lane_key}' produced oversized sub-query: {sub_query}",
                    )

        # 2) Dynamic keyword weaving places learned keywords into early positions and strided traversal advances across subject chunks
        woven = _weave_dynamic_terms(["S1", "S2", "S3", "S4", "S5"], ["DynSub1", "DynSub2"])
        self.assertEqual(woven[:5], ["DynSub1", "S1", "S2", "S3", "DynSub2"])

        recorded_queries = []

        def fake_fetch(query, max_items=5, recency_days=7):
            recorded_queries.append((query, recency_days))
            idx = len(recorded_queries)
            return [
                {
                    "title": f"Unique Story {idx}",
                    "link": f"https://example.com/story-{idx}",
                    "pub_date_clean": "2026-12-03",
                }
            ]

        with patch(
            "scripts.ingest.get_top_dynamic_keywords_for_lane",
            return_value={"subjects": ["DynamicAgentXYZ"], "incidents": ["DynamicExploitABC"]},
        ), patch("scripts.ingest.fetch_google_news", side_effect=fake_fetch):
            results = fetch_google_news_multilane(
                max_per_lane=2,
                max_total_items=14,
                recency_days=7,
                known_urls=set(),
                known_titles=set(),
            )

        self.assertEqual(len(results), 14)
        # All 7 configured lanes should be represented under round-robin traversal
        lanes_hit = {r["harvest_lane"] for r in results}
        self.assertEqual(lanes_hit, set(lanes.keys()))
        # Dynamic keywords woven into early queries
        self.assertTrue(any("DynamicAgentXYZ" in q for q, _ in recorded_queries[:7]))
        self.assertTrue(any("DynamicExploitABC" in q for q, _ in recorded_queries[:7]))
        # Every query + when:7d fits within 160 chars
        for q, rec in recorded_queries:
            self.assertEqual(rec, 7)
            self.assertLessEqual(len(f"{q} when:7d"), 160)
        # Strided traversal moves to a different subject chunk on the second pass for multi-chunk lanes
        first_lane_q1_subjects = recorded_queries[0][0].split(" AND ")[0]
        first_lane_q2_subjects = recorded_queries[len(lanes)][0].split(" AND ")[0]
        self.assertNotEqual(first_lane_q1_subjects, first_lane_q2_subjects)

    def test_batch_scrape_preserves_pre_scraped_text_and_falls_back_on_blocked_scrape(self):
        candidates = [
            {
                "title": "CVE-2026-9999 (CVSS 9.8 CRITICAL): MCP Server RCE",
                "link": "https://nvd.nist.gov/vuln/detail/CVE-2026-9999",
                "pre_scraped_text": "CVE ID: CVE-2026-9999\nCVSS Score: 9.8\nDescription: Remote code execution in MCP server.",
                "source_type": "nist_nvd",
            },
            {
                "title": "OpenAI API Degraded Performance",
                "link": "https://example.com/blocked-article",
                "description": "<p>Elevated error rates observed across ChatGPT and API completions.</p>",
                "source_name": "OpenAI Status",
                "source_type": "vendor_status",
            },
            {
                "title": "Scrape Exception Fallback Article",
                "link": "https://example.com/raises-403",
                "description": "<p>Anthropic Claude experienced elevated error rate across endpoints.</p>",
                "source_name": "Anthropic Status",
                "source_type": "vendor_status",
            },
        ]

        called_urls = []

        def fake_scrape(url, reported_by_samples=None, search_title=""):
            called_urls.append(url)
            if "raises-403" in url:
                raise RuntimeError("403 Forbidden")
            return {"title": "", "full_text": ""}

        with patch("scripts.ingest.fetch_full_text_and_title", side_effect=fake_scrape):
            out = batch_scrape_candidates(candidates, max_workers=3)

        self.assertNotIn("https://nvd.nist.gov/vuln/detail/CVE-2026-9999", called_urls)
        self.assertEqual(out[0]["scraped_text"], candidates[0]["pre_scraped_text"])
        self.assertEqual(out[0]["scraped_title"], candidates[0]["title"])

        self.assertIn("OpenAI API Degraded Performance", out[1]["scraped_text"])
        self.assertIn("Elevated error rates observed", out[1]["scraped_text"])
        self.assertNotIn("<p>", out[1]["scraped_text"])

        self.assertIn("Scrape Exception Fallback Article", out[2]["scraped_text"])
        self.assertIn("Anthropic Claude experienced elevated error rate", out[2]["scraped_text"])

    def test_process_article_3stage_pipeline_uses_pre_scraped_and_fallback_text_for_stage2(self):
        from scripts.ingest import process_article_3stage_pipeline

        gatekeeper_inputs = []

        def fake_gatekeeper(title, text, api_key):
            gatekeeper_inputs.append((title, text))
            return {"is_ai_incident": True, "rejection_reason": ""}

        def fake_extract(title, text, api_key):
            return {
                "title": title,
                "summary": "Structured incident summary.",
                "severity": "high",
                "incident_type": "cybersecurity",
                "affected_parties": ["OpenAI"],
                "geographic_scope": ["Global"],
            }

        # Case 1: pre_scraped_text bypasses web scraping and feeds Stage 2 directly
        pre_scraped_article = {
            "title": "CVE-2026-4444 (CVSS 9.1): LangChain RCE",
            "link": "https://nvd.nist.gov/vuln/detail/CVE-2026-4444",
            "pub_date_clean": "2026-12-03",
            "source_type": "nist_nvd",
            "pre_scraped_text": "CVE ID: CVE-2026-4444. Critical remote code execution vulnerability affecting LangChain agent executor.",
        }

        # Case 2: Blocked scrape (empty full_text) falls back to title + description for Stage 2
        blocked_article = {
            "title": "Paywalled AI Chatbot Data Breach Report",
            "link": "https://example.com/paywalled-breach",
            "pub_date_clean": "2026-12-03",
            "source_type": "security_rss",
            "source_name": "BleepingComputer",
            "description": "<p>Over 100,000 customer chat transcripts were exposed due to a misconfigured AI vector database.</p>",
        }

        with patch("scripts.ingest.fetch_full_text_and_title", return_value={"title": "", "full_text": ""}) as mock_scrape, patch(
            "scripts.ingest.stage2_binary_gatekeeper", side_effect=fake_gatekeeper
        ), patch("scripts.ingest.stage3_extract_taxonomy", side_effect=fake_extract), patch(
            "scripts.ingest.assign_compliance_frameworks"
        ), patch("scripts.ingest.assign_impact_scope"), patch(
            "scripts.ingest.estimate_financial_damage", return_value=(0, "unspecified")
        ):
            res1 = process_article_3stage_pipeline(pre_scraped_article, api_key="test-key")
            mock_scrape.assert_not_called()
            res2 = process_article_3stage_pipeline(blocked_article, api_key="test-key")
            mock_scrape.assert_called_once()

        self.assertIsNotNone(res1)
        self.assertEqual(res1["source_type"], "nist_nvd")
        self.assertIn("CVE-2026-4444", gatekeeper_inputs[0][1])

        self.assertIsNotNone(res2)
        self.assertEqual(res2["source_type"], "security_rss")
        self.assertIn("100,000 customer chat transcripts", gatekeeper_inputs[1][1])

    def test_run_ingestion_wires_additional_sources_into_stage1_pool_and_isolates_errors(self):
        import sys
        from scripts.ingest import run_ingestion

        captured_pools = []

        def capture_filter(cands):
            captured_pools.append(list(cands))
            return cands

        mock_supabase_mod = MagicMock()

        with patch("scripts.ingest.load_env_file"), patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-key", "LLM_WORKER_CONCURRENCY": "2"}
        ), patch(
            "scripts.ingest._load_known_urls_and_titles", return_value=(set(), set())
        ), patch(
            "scripts.ingest.fetch_google_news_multilane",
            return_value=[{"title": "GNews Item", "link": "https://example.com/gnews"}],
        ), patch(
            "scripts.ingest.fetch_gdelt_bigquery",
            return_value=[{"title": "GDELT Item", "link": "https://example.com/gdelt"}],
        ), patch(
            "scripts.ingest.fetch_arxiv",
            return_value=[{"title": "ArXiv Item", "link": "https://arxiv.org/abs/2612.0001"}],
        ), patch(
            "scripts.ingest.fetch_aiid_rss",
            return_value=[{"title": "AIID Item", "link": "https://example.com/aiid"}],
        ), patch(
            "scripts.ingest.fetch_all_additional_sources",
            return_value=[{"title": "NVD CVE Item", "link": "https://nvd.nist.gov/vuln/detail/CVE-2026-1234", "source_type": "nist_nvd"}],
        ) as mock_add_sources, patch(
            "scripts.ingest.filter_known_candidate_urls", side_effect=capture_filter
        ), patch(
            "scripts.ingest.batch_scrape_candidates", side_effect=lambda cands, max_workers=16: cands
        ), patch(
            "scripts.ingest.process_candidates_concurrently", return_value=[]
        ) as mock_process, patch(
            "scripts.ingest.save_to_incidents_json"
        ), patch(
            "scripts.ingest.learn_and_update_keywords"
        ), patch.dict(
            sys.modules, {"migrate_json_to_supabase": mock_supabase_mod}
        ):
            run_ingestion()

        mock_add_sources.assert_called_once_with(max_per_source=15, days_back=14)
        self.assertEqual(len(captured_pools), 1)
        pool_links = {c["link"] for c in captured_pools[0]}
        self.assertEqual(
            pool_links,
            {
                "https://example.com/gnews",
                "https://example.com/gdelt",
                "https://arxiv.org/abs/2612.0001",
                "https://example.com/aiid",
                "https://nvd.nist.gov/vuln/detail/CVE-2026-1234",
            },
        )
        self.assertEqual(len(mock_process.call_args[0][0]), 5)

        # Verify exception in fetch_all_additional_sources does not crash run_ingestion
        captured_pools.clear()
        with patch("scripts.ingest.load_env_file"), patch.dict(
            os.environ, {"GEMINI_API_KEY": "test-key", "LLM_WORKER_CONCURRENCY": "2"}
        ), patch(
            "scripts.ingest._load_known_urls_and_titles", return_value=(set(), set())
        ), patch(
            "scripts.ingest.fetch_google_news_multilane",
            return_value=[{"title": "GNews Item", "link": "https://example.com/gnews"}],
        ), patch("scripts.ingest.fetch_gdelt_bigquery", return_value=[]), patch(
            "scripts.ingest.fetch_arxiv", return_value=[]
        ), patch("scripts.ingest.fetch_aiid_rss", return_value=[]), patch(
            "scripts.ingest.fetch_all_additional_sources", side_effect=RuntimeError("Source module error")
        ), patch(
            "scripts.ingest.filter_known_candidate_urls", side_effect=capture_filter
        ), patch(
            "scripts.ingest.batch_scrape_candidates", side_effect=lambda cands, max_workers=16: cands
        ), patch(
            "scripts.ingest.process_candidates_concurrently", return_value=[]
        ), patch("scripts.ingest.save_to_incidents_json"), patch(
            "scripts.ingest.learn_and_update_keywords"
        ), patch.dict(sys.modules, {"migrate_json_to_supabase": mock_supabase_mod}):
            run_ingestion()

        self.assertEqual(len(captured_pools), 1)
        self.assertEqual(captured_pools[0][0]["link"], "https://example.com/gnews")


class TestPipelineReliabilityFixes(unittest.TestCase):
    """
    Regression tests for live CI Fixes 1, 2, and 3:
    1. Stage 2/3 error reason capture, API-key scrubbing, Stage 3 failure logging,
       shared cross-thread cooldown/pacing, 2-worker default, and Stage 2/3 summary log.
    2. Google News RSS error capture + multilane circuit breaker & wall-clock cap.
    3. ArXiv pre_scraped_text preservation + HTML UTF-8 decoding without ISO-8859-1 mojibake.
    """

    def setUp(self):
        import scripts.ingest as ingest_mod
        with ingest_mod._WORKING_MODEL_LOCK:
            ingest_mod._WORKING_MODEL_STAGE2 = None
            ingest_mod._WORKING_MODEL_STAGE3 = None
        ingest_mod._reset_llm_model_health()
        with ingest_mod._LLM_RATE_LIMIT_LOCK:
            ingest_mod._LLM_COOLDOWN_UNTIL = 0.0
            ingest_mod._LLM_LAST_REQUEST_AT = 0.0
        ingest_mod._THREAD_LOCAL_RATE_LIMIT.cooldown_ack_until = 0.0
        ingest_mod._THREAD_LOCAL_RATE_LIMIT.last_stage3_error = ""
        ingest_mod._THREAD_LOCAL_RATE_LIMIT.last_pipeline_outcome = None
        ingest_mod._THREAD_LOCAL_GNEWS_ERROR.last_error = None
        ingest_mod._LAST_STAGE2_REJECTED_URLS.clear()

    def tearDown(self):
        import scripts.ingest as ingest_mod
        self.setUp()
        ingest_mod._reset_llm_model_health()

    def test_stage2_and_stage3_capture_scrubbed_error_reasons(self):
        from scripts.ingest import stage2_binary_gatekeeper, stage3_extract_taxonomy

        secret_key = "AIzaSyFakeSecretKeyValue99999999"
        mock_client = MagicMock()
        mock_client.models.generate_content.side_effect = RuntimeError(
            f"503 Service Unavailable for ?key={secret_key}&api_key=anotherSecret123"
        )

        with patch("scripts.ingest.get_thread_genai_client", return_value=mock_client), \
             patch("scripts.ingest.HAS_GENAI", True):
            s2_res = stage2_binary_gatekeeper("Test Title", "Test incident text body.", api_key=secret_key)
            s3_errors = []
            s3_res = stage3_extract_taxonomy(
                "Test Title",
                "Test incident text body.",
                api_key=secret_key,
                error_out=s3_errors,
            )

        self.assertFalse(s2_res["is_ai_incident"])
        self.assertTrue(s2_res.get("is_error"))
        self.assertIn("LLM Gatekeeper execution error (", s2_res["rejection_reason"])
        self.assertIn("503 Service Unavailable", s2_res["rejection_reason"])
        self.assertNotIn(secret_key, s2_res["rejection_reason"])
        self.assertNotIn("anotherSecret123", s2_res["rejection_reason"])

        self.assertIsNone(s3_res)
        self.assertEqual(len(s3_errors), 1)
        self.assertIn("503 Service Unavailable", s3_errors[0])
        self.assertNotIn(secret_key, s3_errors[0])
        self.assertNotIn("anotherSecret123", s3_errors[0])

    def test_process_candidates_logs_stage3_failure_and_summary_counts(self):
        import io
        from contextlib import redirect_stdout
        from scripts.ingest import process_candidates_concurrently
        import scripts.ingest as ingest_mod

        candidates = [
            {"title": "Pass Candidate", "link": "https://example.com/pass", "scraped_title": "Pass Candidate", "scraped_text": "Detailed AI breach incident report exceeding forty characters."},
            {"title": "Rejected Candidate", "link": "https://example.com/rej", "scraped_title": "Rejected Candidate", "scraped_text": "Stock earnings report unrelated to AI operational incident."},
            {"title": "S2 Error Candidate", "link": "https://example.com/s2err", "scraped_title": "S2 Error Candidate", "scraped_text": "Another detailed report exceeding forty characters in body."},
            {"title": "S3 Fail Candidate", "link": "https://example.com/s3fail", "scraped_title": "S3 Fail Candidate", "scraped_text": "Confirmed AI outage report exceeding forty characters in body."},
        ]

        def fake_gatekeeper(title, text, api_key):
            if "Rejected" in title:
                return {"is_ai_incident": False, "confidence": 0.95, "rejection_reason": "Not an incident"}
            if "S2 Error" in title:
                return {"is_ai_incident": False, "confidence": 0.0, "rejection_reason": "LLM Gatekeeper execution error (429 RESOURCE_EXHAUSTED)", "is_error": True}
            return {"is_ai_incident": True, "confidence": 0.96, "rejection_reason": ""}

        def fake_stage3(title, text, api_key):
            if "S3 Fail" in title:
                ingest_mod._THREAD_LOCAL_RATE_LIMIT.last_stage3_error = "gemini-3.8-flash: JSONDecodeError: Expecting value"
                return None
            return {
                "title": title,
                "summary": "AI outage summary.",
                "severity": "high",
                "affected_parties": ["Acme AI"],
                "geographic_scope": ["Global"],
            }

        buf = io.StringIO()
        with patch("scripts.ingest._pace_llm_request"), \
             patch("scripts.ingest.stage2_binary_gatekeeper", side_effect=fake_gatekeeper), \
             patch("scripts.ingest.stage3_extract_taxonomy", side_effect=fake_stage3), \
             patch("scripts.ingest.assign_compliance_frameworks"), \
             patch("scripts.ingest.assign_impact_scope"), \
             patch("scripts.ingest.estimate_financial_damage", return_value=(0, "unspecified")):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(candidates, api_key="test-key", max_workers=2)

        output = buf.getvalue()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Pass Candidate")
        self.assertIn("[STAGE 3 FAILED] 'S3 Fail Candidate...' Reason: gemini-3.8-flash: JSONDecodeError: Expecting value", output)
        self.assertIn(
            "[STAGE 2/3 SUMMARY] Total: 4 | Passed: 1 | Stage 2 Rejected: 1 | Stage 2 Errors: 1 | Stage 3 Failed: 1",
            output,
        )

    def test_process_candidates_concurrently_defaults_to_2_workers(self):
        import inspect
        from scripts.ingest import process_candidates_concurrently

        default_workers = inspect.signature(process_candidates_concurrently).parameters["max_workers"].default
        self.assertEqual(default_workers, 2)

    def test_shared_llm_cooldown_and_pacing_across_threads(self):
        import threading
        import scripts.ingest as ingest_mod

        # Thread 1 triggers cooldown; Thread 2 must observe and sleep for remaining cooldown
        ingest_mod._record_llm_cooldown(2.0)

        thread2_sleeps = []

        def thread2_fn():
            with patch("time.sleep", side_effect=thread2_sleeps.append):
                ingest_mod._wait_for_llm_cooldown()

        t = threading.Thread(target=thread2_fn)
        t.start()
        t.join(timeout=2.0)

        self.assertEqual(len(thread2_sleeps), 1)
        self.assertGreater(thread2_sleeps[0], 0.5)
        self.assertLessEqual(thread2_sleeps[0], 2.0)

        # Pacing helper reserves non-overlapping slots
        pacing_sleeps = []
        with patch("time.sleep", side_effect=pacing_sleeps.append):
            ingest_mod._pace_llm_request(min_interval=0.2)
            ingest_mod._pace_llm_request(min_interval=0.2)
        self.assertEqual(len(pacing_sleeps), 1)
        self.assertGreater(pacing_sleeps[0], 0.0)
        self.assertLessEqual(pacing_sleeps[0], 0.25)

    def test_fetch_google_news_captures_http_timeout_and_xml_errors(self):
        import io
        import urllib.error
        from contextlib import redirect_stdout

        # 1) HTTP 429
        errs_http = []
        http_err = urllib.error.HTTPError(
            url="https://news.google.com/rss/search?q=ai",
            code=429,
            msg="Too Many Requests",
            hdrs={},
            fp=None,
        )
        buf = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=http_err), redirect_stdout(buf):
            res_http = fetch_google_news("AI incident", max_items=5, error_out=errs_http)
        self.assertEqual(res_http, [])
        self.assertEqual(len(errs_http), 1)
        self.assertIn("HTTP 429", errs_http[0])
        self.assertIn("[GOOGLE NEWS WARN]", buf.getvalue())

        # 2) Timeout
        errs_to = []
        with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")), redirect_stdout(io.StringIO()):
            res_to = fetch_google_news("AI incident", max_items=5, error_out=errs_to)
        self.assertEqual(res_to, [])
        self.assertIn("Timeout:", errs_to[0])

        # 3) Malformed XML
        errs_xml = []
        mock_resp = MagicMock()
        mock_resp.read.return_value = b"<rss><channel><unclosed></rss>"
        mock_resp.__enter__.return_value = mock_resp
        with patch("urllib.request.urlopen", return_value=mock_resp), redirect_stdout(io.StringIO()):
            res_xml = fetch_google_news("AI incident", max_items=5, error_out=errs_xml)
        self.assertEqual(res_xml, [])
        self.assertIn("XMLParseError:", errs_xml[0])

    def test_fetch_google_news_multilane_circuit_breaker_trips_on_consecutive_errors(self):
        import io
        import urllib.error
        from contextlib import redirect_stdout

        http_503 = urllib.error.HTTPError(
            url="https://news.google.com/rss/search?q=ai",
            code=503,
            msg="Service Unavailable",
            hdrs={},
            fp=None,
        )
        buf = io.StringIO()
        with patch("scripts.ingest.get_top_dynamic_keywords_for_lane", return_value={"subjects": [], "incidents": []}), \
             patch("urllib.request.urlopen", side_effect=http_503) as mock_open, \
             redirect_stdout(buf):
            results = fetch_google_news_multilane(
                max_per_lane=5,
                max_total_items=30,
                recency_days=7,
                known_urls=set(),
                known_titles=set(),
                max_consecutive_errors=5,
            )

        self.assertEqual(results, [])
        self.assertEqual(mock_open.call_count, 5, "Circuit breaker must stop issuing queries at 5 consecutive errors.")
        self.assertIn("[GOOGLE NEWS CIRCUIT BREAKER]", buf.getvalue())
        self.assertIn("HTTP 503", buf.getvalue())

    def test_fetch_google_news_multilane_resets_breaker_on_empty_200_ok_feeds(self):
        import io
        import urllib.error
        from contextlib import redirect_stdout

        empty_rss = b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel></channel></rss>'
        valid_rss = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><item>
          <title>AI Agent Outage Hits Enterprise Customers - Reuters</title>
          <link>https://example.com/ai-outage-hit</link>
          <pubDate>Thu, 03 Dec 2026 09:00:00 GMT</pubDate>
          <description>Widespread outage affected API endpoints.</description>
        </item></channel></rss>"""

        call_idx = 0

        def fake_urlopen(req, timeout=8):
            nonlocal call_idx
            call_idx += 1
            # 3 errors, then 1 empty 200-OK feed (resets counter), then 3 errors, then valid feed
            if call_idx in (1, 2, 3, 5, 6, 7):
                raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
            resp = MagicMock()
            resp.read.return_value = empty_rss if call_idx == 4 else valid_rss
            resp.__enter__.return_value = resp
            return resp

        with patch("scripts.ingest.get_top_dynamic_keywords_for_lane", return_value={"subjects": [], "incidents": []}), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             redirect_stdout(io.StringIO()):
            results = fetch_google_news_multilane(
                max_per_lane=1,
                max_total_items=1,
                recency_days=7,
                known_urls=set(),
                known_titles=set(),
                max_consecutive_errors=5,
            )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["link"], "https://example.com/ai-outage-hit")
        self.assertEqual(call_idx, 8)

    def test_fetch_google_news_multilane_wall_clock_cap_stops_early(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        # Return 0.0 on first monotonic() at function start, then 100.0 on loop check
        with patch("scripts.ingest.get_top_dynamic_keywords_for_lane", return_value={"subjects": [], "incidents": []}), \
             patch("scripts.ingest.fetch_google_news") as mock_fetch, \
             patch("time.monotonic", side_effect=[0.0, 100.0]), \
             redirect_stdout(buf):
            results = fetch_google_news_multilane(
                max_per_lane=2,
                max_total_items=10,
                max_wall_clock_sec=5.0,
            )

        self.assertEqual(results, [])
        mock_fetch.assert_not_called()
        self.assertIn("[GOOGLE NEWS CIRCUIT BREAKER] Wall-clock cap", buf.getvalue())

    def test_fetch_arxiv_populates_pre_scraped_text_and_bypasses_html_rescrape(self):
        # Case A: abstract already long in /list/<cat>/recent
        # Case B: short/missing abstract in /list/<cat>/recent triggers /abs/<id> enrichment
        list_html = """
        <dl>
          <dt><a href="/abs/2612.11111" title="Abstract">arXiv:2612.11111</a></dt>
          <dd>
            <div class="list-title"><span class="descriptor">Title:</span>Prompt Injection Exploits in LLM Autonomous Coding Agents</div>
            <div class="list-subjects"><span class="primary-subject">Cryptography and Security (cs.CR)</span></div>
            <p class="mathjax">We present a comprehensive empirical evaluation of indirect prompt injection exploits across LLM autonomous coding agents in production repositories.</p>
          </dd>
          <dt><a href="/abs/2612.22222" title="Abstract">arXiv:2612.22222</a></dt>
          <dd>
            <div class="list-title"><span class="descriptor">Title:</span>Jailbreak Vulnerability in Multimodal Models</div>
            <div class="list-subjects"><span class="primary-subject">Artificial Intelligence (cs.AI)</span></div>
          </dd>
        </dl>
        """
        abs_html = """
        <html><body>
          <blockquote class="abstract mathjax">
            <span class="descriptor">Abstract:</span> Detailed empirical study showing cross-modal jailbreak bypasses against safety guardrails.
          </blockquote>
        </body></html>
        """

        def fake_safe_get(url, headers=None, timeout=10, max_redirects=2):
            resp = MagicMock()
            resp.status_code = 200
            if "/list/cs.CR/recent" in url:
                resp.content = list_html.encode("utf-8")
                resp.headers = {"Content-Type": "text/html; charset=utf-8"}
                resp.encoding = "utf-8"
                resp.text = list_html
            elif "/abs/2612.22222" in url:
                resp.content = abs_html.encode("utf-8")
                resp.headers = {"Content-Type": "text/html"}
                resp.encoding = "ISO-8859-1"
                resp.text = abs_html
            else:
                resp.status_code = 404
                resp.content = b""
                resp.text = ""
            return resp

        with patch("scripts.ingest.safe_requests_get", side_effect=fake_safe_get), \
             patch("scripts.ingest.urllib.request.urlopen", side_effect=OSError("mocked offline fallback")):
            papers = fetch_arxiv(max_items=5)

        self.assertEqual(len(papers), 2)
        for p in papers:
            self.assertIn("pre_scraped_text", p)
            self.assertIn("Title:", p["pre_scraped_text"])
            self.assertIn("Subjects:", p["pre_scraped_text"])
            self.assertIn("Abstract:", p["pre_scraped_text"])
            self.assertNotIn("cat", p)
            self.assertNotIn("_raw_title", p)
            self.assertNotIn("_subjects", p)

        by_link = {p["link"]: p for p in papers}
        self.assertIn("indirect prompt injection exploits", by_link["https://arxiv.org/abs/2612.11111"]["pre_scraped_text"])
        self.assertIn("cross-modal jailbreak bypasses", by_link["https://arxiv.org/abs/2612.22222"]["pre_scraped_text"])

        # Stage 1.5 batch_scrape_candidates must preserve pre_scraped_text without scraping arXiv HTML
        with patch("scripts.ingest.fetch_full_text_and_title") as mock_scrape:
            scraped = batch_scrape_candidates(papers, max_workers=2)
        mock_scrape.assert_not_called()
        for item in scraped:
            self.assertEqual(item["scraped_text"], item["pre_scraped_text"])

    def test_fetch_full_text_and_title_decodes_utf8_without_iso8859_1_mojibake(self):
        from scripts.ingest import fetch_full_text_and_title

        utf8_html = (
            "<html><head><title>AI Safety Update · Oh My AI — Report</title></head>"
            "<body><p>A critical vulnerability was disclosed today · impacting AI agents’ execution "
            "pipelines across multiple enterprise deployments — read the full advisory.</p></body></html>"
        ).encode("utf-8")

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        # Simulate requests' default ISO-8859-1 encoding when Content-Type omits charset
        mock_resp.headers = {"Content-Type": "text/html"}
        mock_resp.encoding = "ISO-8859-1"
        mock_resp.iter_content.return_value = [utf8_html]

        with patch("scripts.ingest.safe_requests_get", return_value=mock_resp):
            res = fetch_full_text_and_title("https://example.com/utf8-no-charset")

        self.assertEqual(res["title"], "AI Safety Update · Oh My AI — Report")
        self.assertIn("today · impacting AI agents’ execution", res["full_text"])
        self.assertIn("deployments — read the full advisory.", res["full_text"])
        self.assertNotIn("Â·", res["title"])
        self.assertNotIn("Â·", res["full_text"])
        self.assertNotIn("â€”", res["full_text"])

        # Explicit charset=iso-8859-1 and genuine Latin-1 bytes must also decode cleanly
        latin1_html = (
            "<html><head><title>Störung bei KI-System</title></head>"
            "<body><p>Größere Sicherheitslücke in der KI-Steuerung führte zu einem schwerwiegenden Ausfall "
            "über mehrere Stunden bei zahlreichen europäischen Industriekunden und Behörden.</p></body></html>"
        ).encode("iso-8859-1")
        mock_latin_resp = MagicMock()
        mock_latin_resp.status_code = 200
        mock_latin_resp.headers = {"Content-Type": "text/html; charset=iso-8859-1"}
        mock_latin_resp.encoding = "iso-8859-1"
        mock_latin_resp.iter_content.return_value = [latin1_html]

        with patch("scripts.ingest.safe_requests_get", return_value=mock_latin_resp):
            res_latin = fetch_full_text_and_title("https://example.com/latin1")

        self.assertEqual(res_latin["title"], "Störung bei KI-System")
        self.assertIn("Größere Sicherheitslücke", res_latin["full_text"])

        # Missing charset header with genuine non-UTF-8 Latin-1 bytes falls back cleanly
        mock_latin_no_header = MagicMock()
        mock_latin_no_header.status_code = 200
        mock_latin_no_header.headers = {"Content-Type": "text/html"}
        mock_latin_no_header.encoding = "ISO-8859-1"
        mock_latin_no_header.iter_content.return_value = [latin1_html]

        with patch("scripts.ingest.safe_requests_get", return_value=mock_latin_no_header):
            res_latin_fallback = fetch_full_text_and_title("https://example.com/latin1-fallback")

        self.assertEqual(res_latin_fallback["title"], "Störung bei KI-System")
        self.assertIn("Größere Sicherheitslücke", res_latin_fallback["full_text"])

    def test_decode_html_bytes_meta_charset_and_whatwg_windows1252_probes(self):
        from scripts.ingest import _decode_html_bytes

        # 1) <meta charset="windows-1252"> without HTTP charset (requests sets ISO-8859-1)
        win1252_bytes = (
            '<html><head><meta charset="windows-1252"><title>“AI Outage” — €5M Loss · äöüß</title></head></html>'
        ).encode("cp1252")
        decoded_win1252 = _decode_html_bytes(
            win1252_bytes,
            content_type="text/html",
            resp_encoding="ISO-8859-1",
        )
        self.assertIn("“AI Outage” — €5M Loss · äöüß", decoded_win1252)
        for ctrl in ("\x93", "\x94", "\x97", "\x80"):
            self.assertNotIn(ctrl, decoded_win1252)

        # 2) <meta http-equiv="Content-Type" content="text/html; charset=iso-8859-2"> without HTTP charset
        iso2_bytes = (
            '<html><head><meta http-equiv="Content-Type" content="text/html; charset=iso-8859-2">'
            '<title>Błąd systemu AI: wyciek</title></head></html>'
        ).encode("iso-8859-2")
        decoded_iso2 = _decode_html_bytes(
            iso2_bytes,
            content_type="text/html",
            resp_encoding="ISO-8859-1",
        )
        self.assertIn("Błąd systemu AI: wyciek", decoded_iso2)

        # 3) <meta charset="utf-8"> without HTTP charset + 1 stray invalid byte 0xff in body
        utf8_with_bad_byte = (
            b'<html><head><meta charset="utf-8"><title>'
            + "AI Update · äöüß".encode("utf-8")
            + b'</title></head><body>bad\xffbyte</body></html>'
        )
        decoded_utf8_stray = _decode_html_bytes(
            utf8_with_bad_byte,
            content_type="text/html",
            resp_encoding="ISO-8859-1",
        )
        self.assertIn("AI Update · äöüß", decoded_utf8_stray)
        self.assertNotIn("Â·", decoded_utf8_stray)
        self.assertNotIn("Ã¤", decoded_utf8_stray)

        # 4) Explicit HTTP charset=iso-8859-1 serving Windows-1252 smart quotes (WHATWG HTML5 rule)
        explicit_iso1_cp1252 = (
            '<html><head><title>“Störung” — KI-Ausfall</title></head></html>'
        ).encode("cp1252")
        decoded_whatwg = _decode_html_bytes(
            explicit_iso1_cp1252,
            content_type="text/html; charset=iso-8859-1",
            resp_encoding="iso-8859-1",
        )
        self.assertIn("“Störung” — KI-Ausfall", decoded_whatwg)
        for ctrl in ("\x93", "\x94", "\x97"):
            self.assertNotIn(ctrl, decoded_whatwg)

    def test_bearer_scrubbing_direct_stage3_exception_and_summary_reconciliation(self):
        import io
        from contextlib import redirect_stdout
        from scripts.ingest import _format_concise_llm_error, process_candidates_concurrently

        # 1) Bearer token & short api_key scrubbing probes
        bearer_1 = _format_concise_llm_error(
            RuntimeError("HTTP 401 Authorization: Bearer ya29.a0AfH6SMBxSecretBearerToken999"),
            model_name="gemini-3.8-flash",
        )
        self.assertNotIn("ya29.a0AfH6SMBxSecretBearerToken999", bearer_1)
        self.assertIn("[REDACTED]", bearer_1)

        bearer_2 = _format_concise_llm_error(
            RuntimeError("Token rejected: Bearer sk-proj-SecretOpenAITokenValue12345"),
            model_name="gemini-3.8-flash",
        )
        self.assertNotIn("sk-proj-SecretOpenAITokenValue12345", bearer_2)
        self.assertIn("Bearer [REDACTED]", bearer_2)

        short_key_err = _format_concise_llm_error(
            RuntimeError("Failed with key k123 on endpoint"),
            api_key="k123",
        )
        self.assertNotIn("k123", short_key_err)
        self.assertIn("[REDACTED_KEY]", short_key_err)

        # 2) Direct stage3_extract_taxonomy exception + unhandled pipeline exception reconciliation
        candidates = [
            {
                "title": "Direct Stage3 Boom",
                "link": "https://example.com/s3boom",
                "scraped_title": "Direct Stage3 Boom",
                "scraped_text": "Detailed AI system outage report exceeding forty characters in body.",
            },
            {
                "title": "Unhandled Pipeline Boom",
                "link": "https://example.com/pipeboom",
                "scraped_title": "Unhandled Pipeline Boom",
                "scraped_text": "Another AI system failure report exceeding forty characters in body.",
            },
        ]

        def fake_gatekeeper(title, text, api_key):
            if "Unhandled Pipeline Boom" in title:
                raise RuntimeError("Crash with Bearer secretPipelineTokenXYZ")
            return {"is_ai_incident": True, "confidence": 0.95, "rejection_reason": ""}

        def fake_stage3_raises(title, text, api_key):
            raise RuntimeError("Stage 3 crash Authorization: Bearer ya29.SecretStage3Token")

        buf = io.StringIO()
        with patch("scripts.ingest._pace_llm_request"), \
             patch("scripts.ingest.stage2_binary_gatekeeper", side_effect=fake_gatekeeper), \
             patch("scripts.ingest.stage3_extract_taxonomy", side_effect=fake_stage3_raises):
            with redirect_stdout(buf):
                results = process_candidates_concurrently(candidates, api_key="k99", max_workers=2)

        output = buf.getvalue()
        self.assertEqual(results, [])
        self.assertIn("[STAGE 3 FAILED] 'Direct Stage3 Boom...' Reason:", output)
        self.assertNotIn("ya29.SecretStage3Token", output)
        self.assertNotIn("secretPipelineTokenXYZ", output)
        self.assertIn(
            "[STAGE 2/3 SUMMARY] Total: 2 | Passed: 0 | Stage 2 Rejected: 0 | Stage 2 Errors: 0 | Stage 3 Failed: 1 | Pipeline Errors: 1",
            output,
        )

    def test_prioritize_candidates_by_speed_orders_news_before_curated(self):
        from scripts.ingest import prioritize_candidates_by_speed

        # Boundary cases: empty list & single element
        self.assertEqual(prioritize_candidates_by_speed([]), [])
        single = [{"title": "Only", "source_type": "arxiv"}]
        self.assertEqual(prioritize_candidates_by_speed(single), single)

        # Mixed tiers with multiple items per tier to verify stable relative ordering
        candidates = [
            {"id": "arxiv-1", "source_type": "arxiv"},
            {"id": "gnews-1", "source_type": "google_news_rss"},
            {"id": "aiid-1", "source_type": "aiid"},
            {"id": "nvd-1", "source_type": "nist_nvd"},
            {"id": "vendor-1", "source_type": "vendor_status"},
            {"id": "gdelt-1", "source_type": "gdelt"},
            {"id": "atlas-1", "source_type": "mitre_atlas"},
            {"id": "unknown-1", "source_type": "custom_unknown_feed"},
            {"id": "missing-1"},  # missing source_type -> default tier 3
            {"id": "ghsa-1", "source_type": "github_advisory"},
            {"id": "secrss-1", "source_type": "security_rss"},
            {"id": "ohmyai-1", "source_type": "ohmyai_feed"},
            {"id": "gnews-2", "source_type": "google_news_rss"},
            {"id": "gdelt-2", "source_type": "gdelt"},
            {"id": "arxiv-2", "source_type": "arxiv"},
        ]

        ordered = prioritize_candidates_by_speed(candidates)
        ordered_ids = [c["id"] for c in ordered]

        self.assertEqual(
            ordered_ids,
            [
                # Tier 0: google_news_rss
                "gnews-1",
                "gnews-2",
                # Tier 1: gdelt
                "gdelt-1",
                "gdelt-2",
                # Tier 2: vendor_status / security_rss
                "vendor-1",
                "secrss-1",
                # Tier 3: nist_nvd / github_advisory / ohmyai_feed / unknown / missing
                "nvd-1",
                "unknown-1",
                "missing-1",
                "ghsa-1",
                "ohmyai-1",
                # Tier 4: aiid / mitre_atlas / arxiv
                "arxiv-1",
                "aiid-1",
                "atlas-1",
                "arxiv-2",
            ],
        )

    def test_collapse_duplicate_news_candidates_merges_urls_picks_richest_text_and_protects_cves(self):
        import io
        from contextlib import redirect_stdout
        from scripts.ingest import (
            collapse_duplicate_news_candidates,
            process_article_3stage_pipeline,
        )
        from scripts.dedup_engine import normalize_url

        # 1) Boundary cases: empty list, single candidate, short/stopword titles (< 3 content tokens), non-news sources
        self.assertEqual(collapse_duplicate_news_candidates([]), [])
        only_one = [{"title": "Single AI Outage", "link": "https://example.com/only", "source_type": "google_news_rss"}]
        self.assertEqual(len(collapse_duplicate_news_candidates(only_one)), 1)

        short_titles = [
            {"title": "AI News Update", "link": "https://example.com/short-1", "source_type": "google_news_rss", "scraped_text": "Body 1"},
            {"title": "AI Model Report", "link": "https://example.com/short-2", "source_type": "google_news_rss", "scraped_text": "Body 2"},
        ]
        self.assertEqual(len(collapse_duplicate_news_candidates(short_titles)), 2)

        arxiv_dups = [
            {"title": "Prompt Injection Exploits in Autonomous Coding Agents", "link": "https://arxiv.org/abs/2612.11111", "source_type": "arxiv", "scraped_text": "Short"},
            {"title": "Prompt Injection Exploits in Autonomous Coding Agents", "link": "https://arxiv.org/abs/2612.22222", "source_type": "arxiv", "scraped_text": "Longer text"},
        ]
        self.assertEqual(len(collapse_duplicate_news_candidates(arxiv_dups)), 2)

        # 2) 3 near-duplicate Google News articles on same Perplexity AI agent attack -> collapse to richest text & merge URLs
        cand_a = {
            "title": "Perplexity AI Comet Agent Exploited in Enterprise Data Breach",
            "scraped_title": "Perplexity AI Comet Agent Exploited in Enterprise Data Breach",
            "link": "https://news-a.example.com/perplexity?utm_source=rss",
            "source_type": "google_news_rss",
            "scraped_text": "Short snippet on Perplexity Comet breach.",
            "pub_date_clean": "2026-12-04",
        }
        cand_b = {
            "title": "Enterprise Data Breach: Perplexity AI Comet Agent Exploited",
            "scraped_title": "Enterprise Data Breach: Perplexity AI Comet Agent Exploited",
            "link": "https://news-b.example.com/perplexity-attack",
            "source_type": "google_news_rss",
            "scraped_text": (
                "Comprehensive technical report detailing how the Perplexity AI Comet browser agent "
                "was exploited via indirect prompt injection to exfiltrate enterprise credentials and customer records."
            ),
            "pub_date_clean": "2026-12-04",
        }
        cand_c = {
            "title": "Perplexity Comet Agent Exploited During Enterprise Data Breach",
            "scraped_title": "Perplexity Comet Agent Exploited During Enterprise Data Breach",
            "link": "https://news-c.example.com/perplexity-comet",
            "source_type": "google_news_rss",
            "scraped_text": "Medium length summary of the Perplexity Comet agent enterprise data breach.",
            "pub_date_clean": "2026-12-04",
        }

        buf = io.StringIO()
        with redirect_stdout(buf):
            collapsed = collapse_duplicate_news_candidates([cand_a, cand_b, cand_c])

        self.assertEqual(len(collapsed), 1)
        self.assertIn("[STAGE 1.5 STORY COLLAPSE] Collapsed 2 near-duplicate news candidate(s); 1 unique candidate(s)", buf.getvalue())
        winner = collapsed[0]
        self.assertEqual(winner["link"], cand_b["link"])
        self.assertEqual(winner["scraped_text"], cand_b["scraped_text"])
        combined_norm_urls = {normalize_url(u) for u in [winner["link"], *winner.get("_extra_source_urls", [])]}
        expected_norm_urls = {normalize_url(cand_a["link"]), normalize_url(cand_b["link"]), normalize_url(cand_c["link"])}
        self.assertEqual(combined_norm_urls, expected_norm_urls)

        # Verify _extra_source_urls flow into data["source_urls"] in process_article_3stage_pipeline
        with patch("scripts.ingest._pace_llm_request"), \
             patch("scripts.ingest.stage2_binary_gatekeeper", return_value={"is_ai_incident": True, "confidence": 0.97, "rejection_reason": ""}), \
             patch("scripts.ingest.stage3_extract_taxonomy", return_value={"title": "Perplexity Comet Agent Exploited", "summary": "Prompt injection data breach.", "severity": "high", "affected_parties": ["Perplexity"], "geographic_scope": ["Global"]}), \
             patch("scripts.ingest.assign_compliance_frameworks"), \
             patch("scripts.ingest.assign_impact_scope"), \
             patch("scripts.ingest.estimate_financial_damage", return_value=(0, "unspecified")):
            with redirect_stdout(io.StringIO()):
                enriched = process_article_3stage_pipeline(winner, api_key="test-key")

        self.assertIsNotNone(enriched)
        self.assertEqual(enriched["source_urls"][0], cand_b["link"])
        self.assertEqual(len(enriched["source_urls"]), 3)
        self.assertEqual({normalize_url(u) for u in enriched["source_urls"]}, expected_norm_urls)

        # 3) Distinct NVD CVEs with nearly identical titles must NOT collapse
        nvd_pair = [
            {"title": "CVE-2026-114494 Critical Remote Code Execution in AgentFlow Server", "link": "https://nvd.nist.gov/vuln/detail/CVE-2026-114494", "source_type": "nist_nvd", "scraped_text": "NVD advisory 1"},
            {"title": "CVE-2026-114495 Critical Remote Code Execution in AgentFlow Server", "link": "https://nvd.nist.gov/vuln/detail/CVE-2026-114495", "source_type": "nist_nvd", "scraped_text": "NVD advisory 2"},
        ]
        self.assertEqual(len(collapse_duplicate_news_candidates(nvd_pair)), 2)

        # 4) News articles mentioning different explicit CVE IDs must NOT collapse
        news_cve_pair = [
            {"title": "Critical Prompt Injection Vulnerability CVE-2026-114494 Disclosed in AgentFlow", "link": "https://news.example.com/cve-1", "source_type": "google_news_rss", "scraped_text": "Report 1"},
            {"title": "Critical Prompt Injection Vulnerability CVE-2026-114495 Disclosed in AgentFlow", "link": "https://news.example.com/cve-2", "source_type": "google_news_rss", "scraped_text": "Report 2"},
        ]
        self.assertEqual(len(collapse_duplicate_news_candidates(news_cve_pair)), 2)

    def test_run_ingestion_applies_speed_priority_story_collapse_and_deadline_budget(self):
        import io
        import sys
        from contextlib import redirect_stdout
        import scripts.ingest as ingest_mod

        def _make_sample_pool():
            return {
                "arxiv": [
                    {
                        "title": "Empirical Prompt Injection Study on Coding Agents",
                        "link": "https://arxiv.org/abs/2612.99999",
                        "source_type": "arxiv",
                        "pre_scraped_text": "Detailed academic study on prompt injection.",
                    }
                ],
                "gnews": [
                    {
                        "title": "Perplexity AI Comet Agent Exploited in Enterprise Data Breach",
                        "link": "https://news-1.example.com/perplexity-comet",
                        "source_type": "google_news_rss",
                        "description": "Short description",
                    },
                    {
                        "title": "Enterprise Data Breach: Perplexity AI Comet Agent Exploited",
                        "link": "https://news-2.example.com/perplexity-comet-full",
                        "source_type": "google_news_rss",
                        "description": "Longer description",
                    },
                ],
            }

        real_prioritize = ingest_mod.prioritize_candidates_by_speed
        real_collapse = ingest_mod.collapse_duplicate_news_candidates

        def _invoke_with_env(env_overrides):
            pool = _make_sample_pool()
            call_order = []
            captured = {}

            def spy_prioritize(cands):
                call_order.append("prioritize")
                res = real_prioritize(cands)
                captured["prioritized_types"] = [c.get("source_type") for c in res]
                return res

            def fake_scrape(cands, max_workers=16):
                call_order.append("batch_scrape")
                out = []
                for idx, c in enumerate(cands):
                    item = dict(c)
                    item["scraped_title"] = item["title"]
                    item["scraped_text"] = item.get("pre_scraped_text") or (
                        "Long detailed scraped investigation text for Perplexity Comet exploit."
                        if "news-2" in item["link"]
                        else f"Short text #{idx}."
                    )
                    out.append(item)
                return out

            def spy_collapse(cands):
                call_order.append("collapse")
                return real_collapse(cands)

            def fake_process_concurrently(cands, api_key, max_workers=2, max_wall_clock_sec=None):
                call_order.append("process_candidates_concurrently")
                captured["cands"] = list(cands)
                captured["max_workers"] = max_workers
                captured["max_wall_clock_sec"] = max_wall_clock_sec
                return []

            mock_migrate_mod = MagicMock()
            clean_env = dict(os.environ)
            clean_env.pop("STAGE23_MAX_WALL_CLOCK_SEC", None)
            clean_env["GEMINI_API_KEY"] = "test-gemini-key"
            clean_env.update(env_overrides)

            with patch.dict(os.environ, clean_env, clear=True), \
                 patch.dict(sys.modules, {"migrate_json_to_supabase": mock_migrate_mod}), \
                 patch("scripts.ingest.load_env_file"), \
                 patch("scripts.ingest._load_known_urls_and_titles", return_value=(set(), set())), \
                 patch("scripts.ingest.fetch_google_news_multilane", return_value=pool["gnews"]), \
                 patch("scripts.ingest.fetch_gdelt_bigquery", return_value=[]), \
                 patch("scripts.ingest.fetch_arxiv", return_value=pool["arxiv"]), \
                 patch("scripts.ingest.fetch_aiid_rss", return_value=[]), \
                 patch("scripts.ingest.fetch_all_additional_sources", return_value=[]), \
                 patch("scripts.ingest.filter_known_candidate_urls", side_effect=lambda c: list(c)), \
                 patch("scripts.ingest.prioritize_candidates_by_speed", side_effect=spy_prioritize), \
                 patch("scripts.ingest.batch_scrape_candidates", side_effect=fake_scrape), \
                 patch("scripts.ingest.collapse_duplicate_news_candidates", side_effect=spy_collapse), \
                 patch("scripts.ingest.process_candidates_concurrently", side_effect=fake_process_concurrently), \
                 patch("scripts.ingest.save_to_incidents_json"), \
                 patch("scripts.ingest.learn_and_update_keywords"):
                with redirect_stdout(io.StringIO()):
                    ingest_mod.run_ingestion()
            return call_order, captured

        # Case 1: Default budget (unset -> 1200.0), verify wiring order, priority sort, and story collapse
        order_default, cap_default = _invoke_with_env({})
        self.assertEqual(
            order_default,
            ["prioritize", "batch_scrape", "collapse", "process_candidates_concurrently"],
        )
        self.assertEqual(cap_default["prioritized_types"], ["google_news_rss", "google_news_rss", "arxiv"])
        self.assertEqual(len(cap_default["cands"]), 2, "2 near-duplicate news articles should collapse to 1 before Stage 2/3.")
        self.assertEqual(cap_default["cands"][0]["source_type"], "google_news_rss")
        self.assertEqual(cap_default["cands"][1]["source_type"], "arxiv")
        self.assertEqual(cap_default["max_wall_clock_sec"], 1200.0)

        # Case 2: Valid STAGE23_MAX_WALL_CLOCK_SEC env override
        _, cap_override = _invoke_with_env({"STAGE23_MAX_WALL_CLOCK_SEC": "450.5"})
        self.assertEqual(cap_override["max_wall_clock_sec"], 450.5)

        # Case 3: Invalid STAGE23_MAX_WALL_CLOCK_SEC falls back safely to 1200.0
        _, cap_invalid = _invoke_with_env({"STAGE23_MAX_WALL_CLOCK_SEC": "not-a-float"})
        self.assertEqual(cap_invalid["max_wall_clock_sec"], 1200.0)


class TestWave1BatchingCacheAndAtomicWrite(unittest.TestCase):
    def setUp(self):
        import scripts.ingest as ingest_mod

        ingest_mod._reset_llm_model_health()
        ingest_mod._LAST_STAGE2_REJECTED_URLS.clear()

    def tearDown(self):
        import scripts.ingest as ingest_mod

        ingest_mod._reset_llm_model_health()
        ingest_mod._LAST_STAGE2_REJECTED_URLS.clear()

    def test_stage2_batch_gatekeeper_and_stage3_fast_path_skip(self):
        import scripts.ingest as ingest_mod

        candidates = [
            {
                "title": "Waymo Robotaxi Collision Forces Street Closure",
                "link": "https://news.example.com/waymo-crash",
                "summary": "An autonomous taxi collided with a utility pole in downtown San Francisco.",
                "scraped_text": "An autonomous taxi operated by Waymo collided with a utility pole Tuesday, blocking traffic.",
            },
            {
                "title": "Startup Launches New AI Note-Taking Feature",
                "link": "https://news.example.com/startup-launch",
                "summary": "A SaaS productivity startup announced a new meeting summarization tool.",
                "scraped_text": "The startup launched its AI note-taking add-on for enterprise customers today.",
            },
        ]

        gateway_payload = [
            {"id": 0, "is_ai_incident": True, "rejection_reason": ""},
            {"id": 1, "is_ai_incident": False, "rejection_reason": "Product announcement, not an AI failure."},
        ]

        with patch("scripts.ingest.llm_gateway.generate_json_with_fallback", return_value=(gateway_payload, "gemma-4-26b-a4b-it", "")) as mock_gw:
            passed, rejected, err_count, deferred = ingest_mod.stage2_batch_gatekeeper(
                candidates, api_key="fake-key", batch_size=8
            )

        mock_gw.assert_called_once()
        self.assertEqual(len(passed), 1)
        self.assertTrue(passed[0].get("_stage2_passed"))
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["link"], "https://news.example.com/startup-launch")
        self.assertEqual(err_count, 0)
        self.assertEqual(deferred, 0)

        with patch("scripts.ingest.stage2_binary_gatekeeper") as mock_single_s2, \
             patch("scripts.ingest.stage3_extract_taxonomy", return_value={"title": "Waymo Crash", "severity": "medium", "taxonomy": {}, "date": "2026-12-01"}) as mock_s3:
            enriched = ingest_mod.process_article_3stage_pipeline(passed[0], "fake-key")

        mock_single_s2.assert_not_called()
        mock_s3.assert_called_once()
        self.assertIsNotNone(enriched)
        self.assertEqual(enriched["title"], "Waymo Crash")

    def test_stage2_batch_partial_fallback_and_api_errors_never_cached(self):
        import scripts.ingest as ingest_mod

        candidates = [
            {
                "title": "Hospital AI Triage Tool Misclassifies Patients",
                "link": "https://news.example.com/hospital-triage",
                "scraped_text": "Investigators found an emergency room AI triage model delayed care for acute cases.",
            },
            {
                "title": "Autonomous Ferry Grounds During Harbor Trial",
                "link": "https://news.example.com/ferry-grounding",
                "scraped_text": "Software navigation fault caused the automated harbor ferry to run aground.",
            },
        ]

        # Batch returns only id=0; id=1 must fall back to stage2_binary_gatekeeper.
        partial_payload = [{"id": 0, "is_ai_incident": True, "rejection_reason": ""}]
        with patch("scripts.ingest.llm_gateway.generate_json_with_fallback", return_value=(partial_payload, "gemma-4-26b-a4b-it", "")), \
             patch("scripts.ingest.stage2_binary_gatekeeper", return_value={"is_ai_incident": False, "is_error": True, "rejection_reason": "LLM Gatekeeper execution error: 429"}) as mock_fallback:
            passed, rejected, err_count, _deferred = ingest_mod.stage2_batch_gatekeeper(
                candidates, api_key="fake-key", batch_size=8
            )

        mock_fallback.assert_called_once()
        self.assertEqual(len(passed), 1)
        # Transient 429 error in fallback must count as error and MUST NOT be added to rejected cache list.
        self.assertEqual(err_count, 1)
        self.assertEqual(rejected, [])

        # Non-JSON gateway outage across concurrent run must leave _LAST_STAGE2_REJECTED_URLS empty.
        with patch("scripts.ingest.llm_gateway.generate_json_with_fallback", return_value=(None, "", "429 RESOURCE_EXHAUSTED")):
            res = ingest_mod.process_candidates_concurrently(candidates, api_key="fake-key", max_workers=1)
        self.assertEqual(res, [])
        self.assertEqual(ingest_mod._LAST_STAGE2_REJECTED_URLS, [])

    def test_seen_urls_cache_ttl_pruning_max_entries_and_corrupt_recovery(self):
        import tempfile
        import scripts.ingest as ingest_mod

        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = os.path.join(tmp_dir, "seen_urls_cache.json")
            incidents_path = os.path.join(tmp_dir, "incidents.json")
            with open(incidents_path, "w", encoding="utf-8") as f:
                json.dump([], f)

            added = ingest_mod.record_rejected_candidate_urls(
                [
                    "https://www.news.example.com/spam-post?utm_source=twitter",
                    "https://news.example.com/launch-promo",
                ],
                cache_path=cache_path,
            )
            self.assertEqual(added, 2)

            filtered = ingest_mod.filter_known_candidate_urls(
                [
                    {"title": "Repeat Spam", "link": "http://news.example.com/spam-post"},
                    {"title": "Fresh Incident", "link": "https://news.example.com/real-incident"},
                ],
                incidents_path=incidents_path,
                seen_cache_path=cache_path,
            )
            self.assertEqual([c["link"] for c in filtered], ["https://news.example.com/real-incident"])

            # Verify TTL expiry pruning and max_entries cap
            old_ts = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
            fresh_ts = datetime.now().isoformat(timespec="seconds")
            ingest_mod._save_seen_urls_cache(
                {
                    "https://expired.example.com/a": old_ts,
                    "https://keep.example.com/1": fresh_ts,
                    "https://keep.example.com/2": fresh_ts,
                    "https://keep.example.com/3": fresh_ts,
                },
                cache_path=cache_path,
                max_entries=3,
            )
            loaded = ingest_mod._load_seen_urls_cache(cache_path=cache_path, ttl_days=21)
            self.assertNotIn("https://expired.example.com/a", loaded)
            self.assertLessEqual(len(loaded), 3)

            # Corrupt JSON should degrade gracefully to {}
            with open(cache_path, "w", encoding="utf-8") as f:
                f.write("{corrupt-json")
            self.assertEqual(ingest_mod._load_seen_urls_cache(cache_path=cache_path), {})

    def test_atomic_write_json_replaces_cleanly_and_preserves_target_on_error(self):
        import tempfile
        import scripts.ingest as ingest_mod

        with tempfile.TemporaryDirectory() as tmp_dir:
            target = os.path.join(tmp_dir, "payload.json")
            ingest_mod._atomic_write_json(target, {"ok": [1, 2]})
            with open(target, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"ok": [1, 2]})
            self.assertEqual(os.listdir(tmp_dir), ["payload.json"])

            with self.assertRaises(TypeError):
                ingest_mod._atomic_write_json(target, {"bad": {1, 2}})
            # Original valid file intact and temp file cleaned up
            with open(target, "r", encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"ok": [1, 2]})
            self.assertEqual(os.listdir(tmp_dir), ["payload.json"])


if __name__ == "__main__":
    unittest.main()

