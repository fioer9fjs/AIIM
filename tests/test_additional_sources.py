"""
Deterministic Offline Unit Tests for Option B Additional AI Incident Harvesters
(scripts/additional_sources.py & config/additional_sources.json).
Following the strict Arrange - Act - Assert (AAA) pattern.
100% self-contained: 0 outbound network requests, 0 live DNS lookups, 0 API tokens required.
"""

import contextlib
import inspect
import io
import socket
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import requests

from scripts import additional_sources


def _make_mock_response(
    status_code: int = 200,
    body: bytes = b"",
    headers: dict = None,
    is_redirect: bool = False,
    chunks: list = None,
):
    """Creates a mock requests.Response compatible with _read_bounded_bytes and safe_requests_get."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.is_redirect = is_redirect
    resp.content = body
    resp.text = body.decode("utf-8", errors="replace")
    if chunks is not None:
        resp.iter_content.return_value = iter(chunks)
    else:
        resp.iter_content.return_value = iter([body] if body else [])
    resp.close = MagicMock()
    return resp


def _recent_rfc2822(days_ago: int = 1) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%a, %d %b %Y %H:%M:%S GMT")


def _recent_iso(days_ago: int = 1) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


class TestAdditionalSourcesConfig(unittest.TestCase):
    """Validates Option B config/additional_sources.json schema, single source of truth, and filters."""

    def test_config_loads_option_b_feeds_and_removes_legacy_cve_sources(self):
        cfg = additional_sources._load_config()
        self.assertIn("http", cfg)
        self.assertIn("ai_keywords", cfg)
        self.assertIn("incident_keywords", cfg)
        self.assertIn("vendor_status_filter", cfg)
        self.assertIn("feeds", cfg)

        # Legacy CVE / advisory / dead sources must be completely removed
        for removed_key in ("nist_nvd", "mitre_atlas", "ohmyai_feed", "github_advisories", "advisory_filter"):
            self.assertNotIn(removed_key, cfg)

        for removed_fn in (
            "fetch_nist_nvd_ai_cves",
            "fetch_mitre_atlas_cases",
            "fetch_mitre_atlas_case_studies",
            "fetch_ohmyai_feed",
            "fetch_github_ai_advisories",
            "_DEFAULT_AI_KEYWORDS",
            "_DEFAULT_ATTRIBUTION_PHRASES",
            "_DEFAULT_ATTRIBUTION_REGEXES",
        ):
            self.assertFalse(hasattr(additional_sources, removed_fn), f"Legacy symbol still present: {removed_fn}")

        # Bounded HTTP security settings
        self.assertLessEqual(float(cfg["http"]["timeout_connect_sec"]), 8.0)
        self.assertLessEqual(float(cfg["http"]["timeout_read_sec"]), 8.0)
        self.assertLessEqual(int(cfg["http"]["max_xml_bytes"]), 1048576)

        feeds = cfg["feeds"]
        self.assertEqual(len(feeds), 20)
        source_types = {f["source_type"] for f in feeds}
        self.assertEqual(
            source_types,
            {"tech_news_rss", "security_rss", "regulatory_rss", "vendor_status"},
        )

        by_name = {f["name"]: f for f in feeds}
        # Verify required feeds & filter flags
        self.assertTrue(by_name["TechCrunch AI"]["require_ai_filter"])
        self.assertTrue(by_name["TechCrunch AI"]["require_incident_filter"])
        self.assertTrue(by_name["heise online"]["require_ai_filter"])
        self.assertTrue(by_name["heise online"]["require_incident_filter"])
        self.assertTrue(by_name["Golem.de"]["require_ai_filter"])
        self.assertTrue(by_name["BleepingComputer"]["require_ai_filter"])
        self.assertTrue(by_name["BleepingComputer"]["require_incident_filter"])
        self.assertTrue(by_name["EU EDPB News"]["require_ai_filter"])
        self.assertFalse(by_name["EU EDPB News"]["require_incident_filter"])
        self.assertTrue(by_name["EU Digital Strategy"]["require_ai_filter"])
        self.assertTrue(by_name["EU Digital Strategy"]["require_incident_filter"])
        self.assertTrue(by_name["CNIL News (EN)"]["require_ai_filter"])
        self.assertFalse(by_name["CNIL News (EN)"]["require_incident_filter"])
        self.assertTrue(by_name["US DOJ Press Releases"]["require_ai_filter"])
        self.assertFalse(by_name["US DOJ Press Releases"]["require_incident_filter"])
        self.assertTrue(by_name["CISA News"]["require_ai_filter"])
        self.assertFalse(by_name["CISA News"]["require_incident_filter"])
        self.assertNotIn("US FTC Press Releases", by_name)
        self.assertNotIn("UK ICO News", by_name)
        self.assertTrue(by_name["OpenAI Status"]["require_outage_filter"])
        self.assertFalse(by_name["OpenAI Status"]["require_ai_filter"])
        self.assertTrue(by_name["GitHub Status"]["require_outage_filter"])
        self.assertTrue(by_name["GitHub Status"]["require_ai_filter"])

    def test_ai_keywords_reject_ambiguous_false_positives_and_match_qualified_en_de_terms(self):
        cfg = additional_sources._load_config()
        ai_keywords = cfg["ai_keywords"]

        false_positives = [
            "SQL cursor overflow in legacy banking database",
            "Stray X-ray leak in hospital radiology wing",
            "Rag & Bone retailer breach exposes customer emails",
            "Triton ICS malware targets industrial safety controllers",
            "Airline copilot arrested after cockpit dispute",
            "Kinder spielen im Park am Nachmittag",
        ]
        for text in false_positives:
            with self.subTest(false_positive=text):
                self.assertFalse(additional_sources._matches_keywords(text, ai_keywords))

        qualified_matches = [
            "Critical RCE vulnerability in NVIDIA Triton Inference Server",
            "Supply-chain compromise targeting Cursor IDE extensions",
            "Arbitrary code execution in Hugging Face Transformers model loader",
            "Authentication bypass in Anyscale Ray Serve cluster dashboard",
            "Data leak traced to GitHub Copilot workspace prompt injection",
            "Datenleck bei KI-Systemen legt Kundendaten offen",
            "Klage gegen Anbieter von Künstlicher Intelligenz wegen Urheberrecht",
        ]
        for text in qualified_matches:
            with self.subTest(qualified_match=text):
                self.assertTrue(additional_sources._matches_keywords(text, ai_keywords))

    def test_incident_keywords_match_en_and_de_incidents_and_reject_product_fluff(self):
        cfg = additional_sources._load_config()
        incident_keywords = cfg["incident_keywords"]

        real_incidents = [
            "OpenAI API outage disrupts enterprise apps worldwide",
            "Waymo robotaxi crash prompts federal safety recall",
            "Police facial recognition error leads to wrongful arrest",
            "Deepfake voice scam defrauds finance director of $25M",
            "Kritische Sicherheitslücke in Sprachmodell-Framework entdeckt",
            "Datenleck bei KI-Chatbot nach Fehlkonfiguration",
            "Sammelklage wegen Betrug mit KI-generierten Stimmen",
        ]
        for text in real_incidents:
            with self.subTest(incident=text):
                self.assertTrue(additional_sources._matches_keywords(text, incident_keywords))

        fluff_headlines = [
            "OpenAI announces faster developer pricing tiers for GPT-5",
            "How generative AI tools are changing software design workflows",
            "Anthropic opens new research office in Zurich",
            "Neues KI-Update bringt schnellere Antworten im Browser",
        ]
        for text in fluff_headlines:
            with self.subTest(fluff=text):
                self.assertFalse(additional_sources._matches_keywords(text, incident_keywords))


class TestAdditionalSourcesSSRFGuard(unittest.TestCase):
    """Tests fail-closed SSRF validation and hop-by-hop redirect protection offline."""

    def test_blocks_loopback_rfc1918_metadata_and_non_http_schemes(self):
        unsafe_urls = [
            "",
            None,
            "http://localhost/",
            "http://localhost:8080/admin",
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://0.0.0.0/",
            "http://10.0.0.1/internal",
            "http://172.16.0.1/internal",
            "http://192.168.1.1/router",
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://metadata/computeMetadata/v1/",
            "file:///etc/passwd",
            "ftp://example.com/feed.xml",
            "gopher://example.com/",
            "javascript:alert(1)",
        ]
        for url in unsafe_urls:
            with self.subTest(url=url):
                self.assertFalse(additional_sources.is_safe_public_url(url))
                self.assertFalse(additional_sources._local_is_safe_public_url(url))

    def test_local_ssrf_guard_allows_public_ip_and_blocks_private_dns_resolution(self):
        with patch(
            "scripts.additional_sources.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
        ):
            self.assertTrue(additional_sources._local_is_safe_public_url("https://techcrunch.com/feed/"))

        with patch(
            "scripts.additional_sources.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 0))],
        ):
            self.assertFalse(additional_sources._local_is_safe_public_url("https://rebind.example.com/feed.xml"))

        with patch(
            "scripts.additional_sources.socket.getaddrinfo",
            side_effect=socket.gaierror("DNS lookup failed"),
        ):
            self.assertFalse(additional_sources._local_is_safe_public_url("https://unresolvable.invalid/feed.xml"))

    def test_safe_requests_get_blocks_unsafe_url_and_redirect_to_metadata(self):
        with patch("scripts.additional_sources.requests.Session") as mock_session_cls:
            res = additional_sources.safe_requests_get("http://169.254.169.254/latest/meta-data/")
            self.assertIsNone(res)
            mock_session_cls.return_value.get.assert_not_called()

        redirect_resp = _make_mock_response(
            status_code=302,
            headers={"Location": "http://169.254.169.254/latest/meta-data/"},
            is_redirect=True,
        )
        mock_session = MagicMock()
        mock_session.get.return_value = redirect_resp

        def fake_safe_url(u: str) -> bool:
            return u.startswith("https://public.example.com/")

        with patch("scripts.additional_sources.requests.Session", return_value=mock_session), patch(
            "scripts.additional_sources.is_safe_public_url", side_effect=fake_safe_url
        ):
            res = additional_sources.safe_requests_get("https://public.example.com/feed.xml", max_redirects=2)

        self.assertIsNone(res)
        self.assertEqual(mock_session.get.call_count, 1)
        redirect_resp.close.assert_called_once()

    def test_safe_requests_get_handles_timeout_and_enforces_tls_and_bounded_timeout(self):
        mock_session = MagicMock()
        mock_session.get.side_effect = requests.exceptions.Timeout("Read timed out")

        with patch("scripts.additional_sources.requests.Session", return_value=mock_session), patch(
            "scripts.additional_sources.is_safe_public_url", return_value=True
        ):
            res = additional_sources.safe_requests_get(
                "https://techcrunch.com/feed/", timeout=(20.0, 30.0)
            )

        self.assertIsNone(res)
        _, kwargs = mock_session.get.call_args
        self.assertTrue(kwargs["verify"])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["timeout"], (8.0, 8.0))

    def test_safe_requests_get_strips_auth_headers_on_cross_host_and_https_downgrade_redirects(self):
        seen_headers_cross = []

        def fake_get_cross(url, **kwargs):
            seen_headers_cross.append((url, dict(kwargs["headers"])))
            if len(seen_headers_cross) == 1:
                return _make_mock_response(
                    302, headers={"Location": "https://cdn.other-host.example/feed.xml"}, is_redirect=True
                )
            return _make_mock_response(200, b"<rss/>")

        mock_session_cross = MagicMock()
        mock_session_cross.get.side_effect = fake_get_cross
        initial_headers = {
            "User-Agent": "AIIM-Test/1.0",
            "Accept": "application/xml",
            "authorization": "Bearer secret-token",
            "APIKEY": "secret-key",
            "CoOkIe": "session=xyz",
        }
        with patch("scripts.additional_sources.requests.Session", return_value=mock_session_cross), patch(
            "scripts.additional_sources.is_safe_public_url", return_value=True
        ):
            resp = additional_sources.safe_requests_get(
                "https://feeds.example.com/rss", headers=initial_headers, max_redirects=2
            )

        self.assertIsNotNone(resp)
        self.assertEqual(len(seen_headers_cross), 2)
        hop2_headers = seen_headers_cross[1][1]
        self.assertNotIn("authorization", hop2_headers)
        self.assertNotIn("APIKEY", hop2_headers)
        self.assertNotIn("CoOkIe", hop2_headers)
        self.assertEqual(hop2_headers.get("User-Agent"), "AIIM-Test/1.0")

        seen_headers_downgrade = []

        def fake_get_downgrade(url, **kwargs):
            seen_headers_downgrade.append((url, dict(kwargs["headers"])))
            if len(seen_headers_downgrade) == 1:
                return _make_mock_response(
                    301, headers={"Location": "http://feeds.example.com/rss"}, is_redirect=True
                )
            return _make_mock_response(200, b"<rss/>")

        mock_session_downgrade = MagicMock()
        mock_session_downgrade.get.side_effect = fake_get_downgrade
        with patch("scripts.additional_sources.requests.Session", return_value=mock_session_downgrade), patch(
            "scripts.additional_sources.is_safe_public_url", return_value=True
        ):
            resp2 = additional_sources.safe_requests_get(
                "https://feeds.example.com/rss",
                headers={
                    "User-Agent": "AIIM-Test/1.0",
                    "Authorization": "Bearer token",
                    "apiKey": "key",
                    "Cookie": "sid=1",
                },
                max_redirects=2,
            )

        self.assertIsNotNone(resp2)
        downgrade_hop2 = seen_headers_downgrade[1][1]
        self.assertNotIn("Authorization", downgrade_hop2)
        self.assertNotIn("apiKey", downgrade_hop2)
        self.assertNotIn("Cookie", downgrade_hop2)
        self.assertEqual(downgrade_hop2.get("User-Agent"), "AIIM-Test/1.0")


class TestXmlSecurityAndMojibakeGuards(unittest.TestCase):
    """Tests XXE blocking, 1MB cap enforcement, Atom/RSS parsing, and UTF-8 mojibake cleanup."""

    def test_rejects_xxe_doctype_and_entity_payloads(self):
        xxe_payloads = [
            b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "http://169.254.169.254/">]><rss><channel><item><title>&xxe;</title><link>https://x.com</link></item></channel></rss>',
            b'<?xml version="1.0"?><!DOCTYPE rss SYSTEM "http://evil.example/dtd"><rss><channel></channel></rss>',
        ]
        for payload in xxe_payloads:
            with self.subTest(payload=payload[:40]):
                self.assertEqual(
                    additional_sources._parse_feed_xml(payload, "tech_news_rss", "Test Feed"),
                    [],
                )

    def test_rejects_payloads_exceeding_1mb_cap(self):
        oversized_chunks = [b"x" * 600000, b"y" * 500000]  # 1,100,000 bytes > 1,048,576
        mock_resp = _make_mock_response(200, b"", chunks=oversized_chunks)
        self.assertIsNone(additional_sources._read_bounded_bytes(mock_resp, 1048576))
        mock_resp.close.assert_called_once()

    def test_repair_mojibake_preserves_valid_utf8_and_fixes_double_encoded_sequences(self):
        valid_utf8_samples = [
            "Er sagte \u201eGro\u00df\u201c und ging weiter.",
            "The model \u201cGro\u00df\u201d leaked keys.",
            "Ma\u00df\u2014nahme ohne Leerzeichen",
            "Gro\u00df\u2026 sehr gro\u00df!",
            "L\u2019\u00c9T\u00c9\u2019s AI Outage",
            "\u201cLe caf\u00e9\u201d\u2026 un incident IA",
            "Gr\u00f6\u00dfere Sicherheitsl\u00fccke bei KI-Systemen: \u00e4\u00f6\u00fc\u00df \u00c4\u00d6\u00dc \U0001f916",
        ]
        for sample in valid_utf8_samples:
            with self.subTest(valid_utf8=sample):
                self.assertEqual(additional_sources._repair_mojibake(sample), sample)

        mojibake_pairs = [
            ("AI Alert \u00c2\u00b7 Report", "AI Alert \u00b7 Report"),
            ("Model \u00e2\u20ac\u201d Outage \u00e2\u20ac\u2122s impact", "Model \u2014 Outage \u2019s impact"),
            ("Sicherheitsl\u00c3\u00bccke bei KI-Modellen: \u00c3\u00a4\u00c3\u00b6\u00c3\u00bc", "Sicherheitsl\u00fccke bei KI-Modellen: \u00e4\u00f6\u00fc"),
            ("\u00f0\u0178\u00a4\u0096", "\U0001f916"),
        ]
        for broken, expected in mojibake_pairs:
            with self.subTest(mojibake=broken):
                self.assertEqual(additional_sources._repair_mojibake(broken), expected)


class TestOptionBFeedHarvesters(unittest.TestCase):
    """Tests Option B tech_news_rss (EN + DACH), security_rss, regulatory_rss, and vendor_status feeds."""

    def test_tech_news_rss_filters_en_and_dach_incidents_and_rejects_product_fluff(self):
        recent_rss = _recent_rfc2822(1)
        recent_atom = _recent_iso(1)

        techcrunch_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>TechCrunch AI</title>
          <item>
            <title>OpenAI ChatGPT data breach exposes enterprise workspace prompts</title>
            <link>https://techcrunch.com/2026/12/05/openai-prompt-breach/</link>
            <pubDate>{recent_rss}</pubDate>
            <description>An API misconfiguration caused a data leak across enterprise accounts.</description>
          </item>
          <item>
            <title>OpenAI launches faster developer dashboard for API customers</title>
            <link>https://techcrunch.com/2026/12/05/openai-dashboard-launch/</link>
            <pubDate>{recent_rss}</pubDate>
            <description>New UI metrics make tracking model latency easier for teams.</description>
          </item>
        </channel></rss>""".encode("utf-8")

        heise_atom = f"""<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>heise online</title>
          <entry>
            <title>Kritische Sicherheitslücke bei KI-Agenten ermöglicht Datenleck</title>
            <link rel="alternate" href="https://www.heise.de/news/ki-agent-datenleck-12345.html" />
            <updated>{recent_atom}</updated>
            <summary>Forscher demonstrierten einen Angriff auf Sprachmodelle mit aktivierten Werkzeugen.</summary>
          </entry>
          <entry>
            <title>Neues Smartphone im Test: Gute Kamera und lange Laufzeit</title>
            <link rel="alternate" href="https://www.heise.de/news/smartphone-test-99999.html" />
            <updated>{recent_atom}</updated>
            <summary>Ein ausführlicher Testbericht zur neuen Hardware-Generation.</summary>
          </entry>
          <entry>
            <title>Künstliche Intelligenz: Neuer Benchmark für schnellere Übersetzungen vorgestellt</title>
            <link rel="alternate" href="https://www.heise.de/news/ki-benchmark-88888.html" />
            <updated>{recent_atom}</updated>
            <summary>Ein Forschungsteam präsentiert ein neues Trainingsverfahren für Sprachmodelle.</summary>
          </entry>
        </feed>""".encode("utf-8")

        def fake_get(url, **kwargs):
            if "techcrunch.com" in url:
                return _make_mock_response(200, techcrunch_rss)
            if "heise.de" in url:
                return _make_mock_response(200, heise_atom)
            return None

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_configured_rss_feeds(
                source_type_filter="tech_news_rss", max_items=10, days_back=14
            )

        self.assertEqual(len(results), 2)
        by_source = {r["source_name"]: r for r in results}
        self.assertIn("TechCrunch AI", by_source)
        self.assertIn("heise online", by_source)
        self.assertEqual(by_source["TechCrunch AI"]["source_type"], "tech_news_rss")
        self.assertIn("breach", by_source["TechCrunch AI"]["title"].lower())
        self.assertNotIn("pre_scraped_text", by_source["TechCrunch AI"])
        self.assertEqual(by_source["heise online"]["source_type"], "tech_news_rss")
        self.assertIn("Sicherheitslücke", by_source["heise online"]["title"])

    def test_security_rss_requires_both_ai_and_incident_keywords(self):
        recent_rss = _recent_rfc2822(1)
        bleeping_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>BleepingComputer</title>
          <item>
            <title>Critical Prompt Injection Exploit Hits Popular LLM Agent Framework</title>
            <link>https://www.bleepingcomputer.com/news/security/llm-agent-exploit/</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Attackers abused a jailbreak vulnerability to steal API keys.</description>
          </item>
          <item>
            <title>Router Firmware Patch Fixes Legacy SNMP Buffer Overflow</title>
            <link>https://www.bleepingcomputer.com/news/security/router-snmp-patch/</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Enterprise network switches received a routine firmware update.</description>
          </item>
          <item>
            <title>How CISOs Are Budgeting for Generative AI Governance Tools</title>
            <link>https://www.bleepingcomputer.com/news/security/ciso-genai-budgets/</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Survey tracks enterprise software purchasing plans for next year.</description>
          </item>
        </channel></rss>""".encode("utf-8")

        def fake_get(url, **kwargs):
            if "bleepingcomputer.com" in url:
                return _make_mock_response(200, bleeping_rss)
            return None

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_configured_rss_feeds(
                source_type_filter="security_rss", max_items=10, days_back=14
            )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["source_type"], "security_rss")
        self.assertEqual(results[0]["source_name"], "BleepingComputer")
        self.assertIn("Prompt Injection", results[0]["title"])
        self.assertNotIn("pre_scraped_text", results[0])

    def test_regulatory_rss_requires_ai_only_and_bypasses_incident_keyword_gate(self):
        recent_rss = _recent_rfc2822(1)
        edpb_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>EU EDPB News</title>
          <item>
            <title>EDPB Orders AI Chatbot Maker to Delete Unlawfully Collected Data</title>
            <link>https://www.edpb.europa.eu/news/2026/12/edpb-ai-chatbot-order_en</link>
            <pubDate>{recent_rss}</pubDate>
            <description>The Board finalized a binding decision against an artificial intelligence vendor.</description>
          </item>
          <item>
            <title>EDPB Adopts Annual Administrative Budget Overview</title>
            <link>https://www.edpb.europa.eu/news/2026/12/edpb-budget-overview_en</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Routine administrative budget review concluded for European supervisory authorities.</description>
          </item>
        </channel></rss>""".encode("utf-8")

        def fake_get(url, **kwargs):
            if "edpb.europa.eu" in url:
                return _make_mock_response(200, edpb_rss)
            return None

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_configured_rss_feeds(
                source_type_filter="regulatory_rss", max_items=10, days_back=14
            )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["source_type"], "regulatory_rss")
        self.assertEqual(results[0]["source_name"], "EU EDPB News")
        self.assertIn("EDPB Orders AI Chatbot Maker", results[0]["title"])

    def test_vendor_status_handles_openai_github_copilot_maintenance_and_recency(self):
        recent_rss = _recent_rfc2822(1)
        stale_rss = _recent_rfc2822(45)

        openai_status_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>OpenAI Status</title>
          <item>
            <title>Elevated Error Rates on ChatGPT and Responses API</title>
            <link>https://status.openai.com/incidents/inc123</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Investigating degraded performance and 503 errors across API endpoints.</description>
          </item>
          <item>
            <title>Scheduled Maintenance for Billing Portal</title>
            <link>https://status.openai.com/incidents/maint456</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Routine maintenance window completed with zero customer impact.</description>
          </item>
          <item>
            <title>Historical API Outage From Last Quarter</title>
            <link>https://status.openai.com/incidents/old789</link>
            <pubDate>{stale_rss}</pubDate>
            <description>Major outage resolved weeks ago.</description>
          </item>
        </channel></rss>""".encode("utf-8")

        github_status_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>GitHub Status</title>
          <item>
            <title>Incident with Copilot</title>
            <link>https://www.githubstatus.com/incidents/copilot-outage-1</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Investigating elevated error rates and degraded availability for Copilot completions.</description>
          </item>
          <item>
            <title>Incident with GitHub Actions</title>
            <link>https://www.githubstatus.com/incidents/actions-outage-2</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Degraded performance for Actions workflow runners.</description>
          </item>
        </channel></rss>""".encode("utf-8")

        def fake_get(url, **kwargs):
            if "status.openai.com" in url:
                return _make_mock_response(200, openai_status_xml)
            if "githubstatus.com" in url:
                return _make_mock_response(200, github_status_xml)
            if "status.anthropic.com" in url:
                raise RuntimeError("Transient parser failure")
            return None

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_configured_rss_feeds(
                source_type_filter="vendor_status", max_items=10, days_back=14
            )

        self.assertEqual(len(results), 2)
        by_name = {r["source_name"]: r for r in results}
        self.assertIn("OpenAI Status", by_name)
        self.assertIn("GitHub Status", by_name)

        self.assertIn("Elevated Error Rates", by_name["OpenAI Status"]["title"])
        self.assertIn("Vendor Status Source: OpenAI Status", by_name["OpenAI Status"]["pre_scraped_text"])
        self.assertEqual(by_name["GitHub Status"]["title"], "Incident with Copilot")
        self.assertIn("Vendor Status Source: GitHub Status", by_name["GitHub Status"]["pre_scraped_text"])


class TestZeroYieldDiagnosticsAndAggregator(unittest.TestCase):
    """Tests 0-yield diagnostic logging, error isolation, deduplication, and public API signature."""

    def test_zero_yield_diagnostics_log_http_status_bytes_parsed_and_filtered_counts(self):
        recent_rss = _recent_rfc2822(1)
        filtered_only_rss = f"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>TechCrunch AI</title>
          <item>
            <title>AI Startup Raises Series B Funding Round</title>
            <link>https://techcrunch.com/2026/12/05/funding-round/</link>
            <pubDate>{recent_rss}</pubDate>
            <description>Venture capital investors back new enterprise startup.</description>
          </item>
        </channel></rss>""".encode("utf-8")

        def fake_get(url, **kwargs):
            if "techcrunch.com" in url:
                return _make_mock_response(200, filtered_only_rss)
            if "theverge.com" in url:
                return _make_mock_response(403, b"Forbidden")
            if "arstechnica.com" in url:
                return _make_mock_response(200, b"", chunks=[b"a" * 600000, b"b" * 600000])
            if "404media.co" in url:
                return _make_mock_response(200, b"<broken-xml")
            return None

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), patch(
            "scripts.additional_sources.safe_requests_get", side_effect=fake_get
        ):
            results = additional_sources.fetch_configured_rss_feeds(
                source_type_filter="tech_news_rss", max_items=10, days_back=14
            )

        self.assertEqual(results, [])
        logs = buf.getvalue()
        self.assertIn("[ADDITIONAL SOURCE 0-YIELD] TechCrunch AI (tech_news_rss):", logs)
        self.assertIn(f"http_status=200 bytes={len(filtered_only_rss)} parsed=1 filtered=1", logs)
        self.assertIn("[ADDITIONAL SOURCE 0-YIELD] The Verge AI (tech_news_rss): http_status=403 bytes=0 parsed=0 filtered=0", logs)
        self.assertIn("[ADDITIONAL SOURCE 0-YIELD] Ars Technica (tech_news_rss):", logs)
        self.assertIn("reason=exceeded_max_xml_bytes", logs)
        self.assertIn("[ADDITIONAL SOURCE 0-YIELD] 404 Media (tech_news_rss):", logs)
        self.assertIn("reason=xml_parse_empty_or_blocked", logs)
        self.assertIn("[ADDITIONAL SOURCE 0-YIELD] heise online (tech_news_rss): http_status=None bytes=0 parsed=0 filtered=0", logs)

    def test_fetch_all_additional_sources_preserves_signature_isolates_errors_and_deduplicates(self):
        sig = inspect.signature(additional_sources.fetch_all_additional_sources)
        self.assertEqual(list(sig.parameters.keys()), ["max_per_source", "days_back"])
        self.assertEqual(sig.parameters["max_per_source"].default, 15)
        self.assertEqual(sig.parameters["days_back"].default, 14)

        tech_item = {
            "title": "Shared AI Outage Story",
            "link": "https://www.example.com/shared-story?utm_source=rss",
            "pub_date": "2026-12-06",
            "pub_date_clean": "2026-12-06",
            "description": "Primary tech news report.",
            "source_type": "tech_news_rss",
            "source_name": "TechCrunch AI",
        }
        sec_url_dup = {
            "title": "Different Headline Same URL",
            "link": "http://example.com/shared-story/",
            "pub_date": "2026-12-06",
            "pub_date_clean": "2026-12-06",
            "description": "Duplicate URL.",
            "source_type": "security_rss",
            "source_name": "BleepingComputer",
        }
        reg_title_dup = {
            "title": "shared ai outage story",
            "link": "https://www.edpb.europa.eu/unique-url",
            "pub_date": "2026-12-06",
            "pub_date_clean": "2026-12-06",
            "description": "Duplicate title.",
            "source_type": "regulatory_rss",
            "source_name": "EU EDPB News",
        }
        status_unique = {
            "title": "Anthropic Claude API Degraded Performance",
            "link": "https://status.anthropic.com/incidents/999",
            "pub_date": "2026-12-06",
            "pub_date_clean": "2026-12-06",
            "description": "Elevated 503 errors.",
            "source_type": "vendor_status",
            "source_name": "Anthropic Status",
            "pre_scraped_text": "Vendor Status Source: Anthropic Status",
        }

        def fake_group_fetch(source_type_filter=None, max_items=15, days_back=14):
            if source_type_filter == "tech_news_rss":
                return [tech_item]
            if source_type_filter == "security_rss":
                return [sec_url_dup]
            if source_type_filter == "regulatory_rss":
                raise RuntimeError("Isolated regulatory feed error")
            if source_type_filter == "vendor_status":
                return [reg_title_dup, status_unique]
            return []

        with patch(
            "scripts.additional_sources.fetch_configured_rss_feeds", side_effect=fake_group_fetch
        ):
            results = additional_sources.fetch_all_additional_sources(max_per_source=10, days_back=14)

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["source_type"], "tech_news_rss")
        self.assertEqual(results[1]["source_type"], "vendor_status")
        self.assertEqual(results[1]["title"], "Anthropic Claude API Degraded Performance")


if __name__ == "__main__":
    unittest.main()
