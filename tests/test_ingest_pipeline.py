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


if __name__ == "__main__":
    unittest.main()

