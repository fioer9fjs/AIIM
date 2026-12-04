"""
Deterministic Offline Unit Tests for Additional AI Incident Harvesters
(scripts/additional_sources.py & config/additional_sources.json).
Following the strict Arrange - Act - Assert (AAA) pattern.
100% self-contained: 0 outbound network requests, 0 live DNS lookups, 0 API tokens required.
"""

import json
import os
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


class TestAdditionalSourcesConfig(unittest.TestCase):
    """Validates config/additional_sources.json schema and security invariants."""

    def test_config_loads_with_required_sources_and_bounded_http(self):
        cfg = additional_sources._load_config()
        self.assertIn("http", cfg)
        self.assertIn("ai_keywords", cfg)
        self.assertIn("nist_nvd", cfg)
        self.assertIn("mitre_atlas", cfg)
        self.assertIn("ohmyai_feed", cfg)
        self.assertIn("security_rss_feeds", cfg)
        self.assertIn("vendor_status_filter", cfg)
        self.assertIn("github_advisories", cfg)

        self.assertLessEqual(float(cfg["http"]["timeout_connect_sec"]), 8.0)
        self.assertLessEqual(float(cfg["http"]["timeout_read_sec"]), 8.0)
        self.assertLessEqual(int(cfg["http"]["max_xml_bytes"]), 1048576)
        self.assertGreater(len(cfg["ai_keywords"]), 10)
        self.assertGreaterEqual(len(cfg["security_rss_feeds"]), 5)

    def test_ai_keywords_reject_ambiguous_false_positives_and_match_qualified_terms(self):
        cfg = additional_sources._load_config()
        ai_keywords = cfg["ai_keywords"]

        false_positives = [
            "SQL cursor overflow in legacy banking database",
            "Stray X-ray leak in hospital radiology wing",
            "Rag & Bone retailer breach exposes customer emails",
            "Triton ICS malware targets industrial safety controllers",
        ]
        for text in false_positives:
            with self.subTest(false_positive=text):
                self.assertFalse(additional_sources._matches_keywords(text, ai_keywords))

        qualified_matches = [
            "Critical RCE vulnerability in NVIDIA Triton Inference Server",
            "Supply-chain compromise targeting Cursor IDE extensions",
            "Arbitrary code execution in Hugging Face Transformers model loader",
            "Authentication bypass in Anyscale Ray Serve cluster dashboard",
        ]
        for text in qualified_matches:
            with self.subTest(qualified_match=text):
                self.assertTrue(additional_sources._matches_keywords(text, ai_keywords))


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
            self.assertTrue(additional_sources._local_is_safe_public_url("https://ohmyai.ai/feed.xml"))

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
                "https://ohmyai.ai/feed.xml", timeout=(20.0, 30.0)
            )

        self.assertIsNone(res)
        _, kwargs = mock_session.get.call_args
        self.assertTrue(kwargs["verify"])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["timeout"], (8.0, 8.0))

    def test_safe_requests_get_strips_auth_headers_on_cross_host_and_https_downgrade_redirects(self):
        # 1) Cross-host redirect strips Authorization, apiKey, Cookie (case-insensitive) while preserving User-Agent
        seen_headers_cross = []

        def fake_get_cross(url, **kwargs):
            seen_headers_cross.append((url, dict(kwargs["headers"])))
            if len(seen_headers_cross) == 1:
                return _make_mock_response(
                    302, headers={"Location": "https://cdn.other-host.example/file.json"}, is_redirect=True
                )
            return _make_mock_response(200, b"{}")

        mock_session_cross = MagicMock()
        mock_session_cross.get.side_effect = fake_get_cross
        initial_headers = {
            "User-Agent": "AIIM-Test/1.0",
            "Accept": "application/json",
            "authorization": "Bearer secret-gh-token",
            "APIKEY": "secret-nvd-key",
            "CoOkIe": "session=xyz",
        }
        with patch("scripts.additional_sources.requests.Session", return_value=mock_session_cross), patch(
            "scripts.additional_sources.is_safe_public_url", return_value=True
        ):
            resp = additional_sources.safe_requests_get(
                "https://api.github.com/advisories", headers=initial_headers, max_redirects=2
            )

        self.assertIsNotNone(resp)
        self.assertEqual(len(seen_headers_cross), 2)
        self.assertIn("authorization", seen_headers_cross[0][1])
        self.assertIn("APIKEY", seen_headers_cross[0][1])
        self.assertIn("CoOkIe", seen_headers_cross[0][1])
        hop2_headers = seen_headers_cross[1][1]
        self.assertNotIn("authorization", hop2_headers)
        self.assertNotIn("APIKEY", hop2_headers)
        self.assertNotIn("CoOkIe", hop2_headers)
        self.assertEqual(hop2_headers.get("User-Agent"), "AIIM-Test/1.0")
        self.assertEqual(hop2_headers.get("Accept"), "application/json")

        # 2) Same-host HTTPS -> HTTP downgrade redirect also strips Authorization, apiKey, Cookie
        seen_headers_downgrade = []

        def fake_get_downgrade(url, **kwargs):
            seen_headers_downgrade.append((url, dict(kwargs["headers"])))
            if len(seen_headers_downgrade) == 1:
                return _make_mock_response(
                    301, headers={"Location": "http://api.example.com/v2/cves"}, is_redirect=True
                )
            return _make_mock_response(200, b"{}")

        mock_session_downgrade = MagicMock()
        mock_session_downgrade.get.side_effect = fake_get_downgrade
        with patch("scripts.additional_sources.requests.Session", return_value=mock_session_downgrade), patch(
            "scripts.additional_sources.is_safe_public_url", return_value=True
        ):
            resp2 = additional_sources.safe_requests_get(
                "https://api.example.com/v1/cves",
                headers={
                    "User-Agent": "AIIM-Test/1.0",
                    "Authorization": "Bearer token",
                    "apiKey": "nvd-key",
                    "Cookie": "sid=1",
                },
                max_redirects=2,
            )

        self.assertIsNotNone(resp2)
        self.assertEqual(len(seen_headers_downgrade), 2)
        downgrade_hop2 = seen_headers_downgrade[1][1]
        self.assertNotIn("Authorization", downgrade_hop2)
        self.assertNotIn("apiKey", downgrade_hop2)
        self.assertNotIn("Cookie", downgrade_hop2)
        self.assertEqual(downgrade_hop2.get("User-Agent"), "AIIM-Test/1.0")


class TestNistNvdHarvester(unittest.TestCase):
    """Tests fetch_nist_nvd_ai_cves filtering, scoring, schema, and error handling."""

    def test_accepts_high_critical_ai_cves_and_rejects_low_cvss_or_non_ai(self):
        payload = {
            "vulnerabilities": [
                {
                    "cve": {
                        "id": "CVE-2026-1001",
                        "published": "2026-12-01T10:00:00.000Z",
                        "metrics": {
                            "cvssMetricV31": [
                                {"cvssData": {"baseScore": 8.1, "baseSeverity": "HIGH"}}
                            ]
                        },
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": "Remote code execution in LangChain experimental tool executor.",
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:langchain:langchain:0.2:*:*:*:*:*:*:*"}]}]}
                        ],
                        "references": [{"url": "https://example.com/advisory/1001"}],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-1002",
                        "published": "2026-12-02T12:00:00.000Z",
                        "metrics": {
                            "cvssMetricV31": [
                                {"cvssData": {"baseScore": 9.8, "baseSeverity": "CRITICAL"}}
                            ]
                        },
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": "Arbitrary file overwrite in Model Context Protocol (MCP) server.",
                            }
                        ],
                        "references": [{"url": "https://example.com/advisory/1002"}],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-1003",
                        "published": "2026-12-02T12:00:00.000Z",
                        "metrics": {
                            "cvssMetricV31": [
                                {"cvssData": {"baseScore": 5.3, "baseSeverity": "MEDIUM"}}
                            ]
                        },
                        "descriptions": [
                            {"lang": "en", "value": "Low impact info leak in LangChain logger."}
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-1004",
                        "published": "2026-12-02T12:00:00.000Z",
                        "metrics": {
                            "cvssMetricV31": [
                                {"cvssData": {"baseScore": 9.9, "baseSeverity": "CRITICAL"}}
                            ]
                        },
                        "descriptions": [
                            {"lang": "en", "value": "Buffer overflow in legacy printer spooler service."}
                        ],
                    }
                },
            ]
        }
        mock_resp = _make_mock_response(200, json.dumps(payload).encode("utf-8"))

        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            results = additional_sources.fetch_nist_nvd_ai_cves(max_items=10, days_back=14)

        self.assertEqual(len(results), 2)
        # Preferred (>= 9.0) CVE sorted before HIGH (8.1) CVE
        self.assertIn("CVE-2026-1002", results[0]["title"])
        self.assertIn("CVE-2026-1001", results[1]["title"])
        self.assertEqual(results[0]["source_type"], "nist_nvd")
        self.assertEqual(results[0]["source_name"], "NIST NVD")
        self.assertEqual(results[0]["link"], "https://nvd.nist.gov/vuln/detail/CVE-2026-1002")
        self.assertEqual(results[0]["pub_date_clean"], "2026-12-02")
        self.assertIn("CVE ID: CVE-2026-1002", results[0]["pre_scraped_text"])
        self.assertIn("CVSS Score: 9.8 (CRITICAL)", results[0]["pre_scraped_text"])
        self.assertIn("langchain:langchain", results[1]["pre_scraped_text"])

    def test_handles_http_errors_malformed_json_and_empty_payloads(self):
        for resp in [
            None,
            _make_mock_response(503, b"Service Unavailable"),
            _make_mock_response(200, b"{not-valid-json"),
            _make_mock_response(200, json.dumps({"vulnerabilities": []}).encode("utf-8")),
            _make_mock_response(200, b""),
        ]:
            with self.subTest(resp=resp), patch(
                "scripts.additional_sources.safe_requests_get", return_value=resp
            ):
                self.assertEqual(additional_sources.fetch_nist_nvd_ai_cves(), [])

    def test_paginates_tail_pages_newest_first_when_total_results_exceeds_page_size(self):
        requested_starts = []
        oldest_cve = {
            "cve": {
                "id": "CVE-2026-0001",
                "published": "2026-11-20T01:00:00.000Z",
                "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 8.0, "baseSeverity": "HIGH"}}]},
                "descriptions": [{"lang": "en", "value": "Older OpenAI SDK header issue."}],
            }
        }
        newest_tail_cve = {
            "cve": {
                "id": "CVE-2026-9999",
                "published": "2026-12-03T18:00:00.000Z",
                "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.8, "baseSeverity": "CRITICAL"}}]},
                "descriptions": [{"lang": "en", "value": "Critical RCE in Ollama model runner."}],
            }
        }

        def fake_get(url, params=None, **kwargs):
            start_idx = int((params or {}).get("startIndex", 0))
            requested_starts.append(start_idx)
            if start_idx == 0:
                body = {"totalResults": 1500, "vulnerabilities": [oldest_cve]}
            elif start_idx == 1300:
                body = {"totalResults": 1500, "vulnerabilities": [newest_tail_cve]}
            else:
                body = {"totalResults": 1500, "vulnerabilities": []}
            return _make_mock_response(200, json.dumps(body).encode("utf-8"))

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_nist_nvd_ai_cves(max_items=5, days_back=14)

        self.assertEqual(requested_starts, [0, 1300, 1100, 900])
        self.assertEqual(len(results), 2)
        self.assertIn("CVE-2026-9999", results[0]["title"])
        self.assertEqual(results[0]["pub_date_clean"], "2026-12-03")


class TestMitreAtlasHarvester(unittest.TestCase):
    """Tests pure-Python YAML MITRE ATLAS case study parsing and error resilience."""

    SAMPLE_YAML = """---
# MITRE ATLAS Case Studies
- id: AML.CS0025
  name: Prompt Injection Exfiltration on Enterprise Copilot
  incident-date: 2026-08
  case-study-type: incident
  target: Enterprise Copilot Assistant
  actor: External Threat Actor
  reporter: Security Research Team
  summary: |
    Attackers embedded hidden prompt injection instructions inside shared documents
    to exfiltrate sensitive workspace tokens.
  procedure:
    - tactic: Initial Access
      technique: Prompt Injection
      description: Crafted malicious Markdown link inside shared ticket.
    - tactic: Exfiltration
      technique: Exfiltration via AI Tool Invocation
      description: Triggered external image fetch with encoded session token.
  references:
    - title: Incident Advisory
      url: https://example.com/atlas-cs0025
- id: AML.CS0020
  name: Model Inversion Against Healthcare Classifier
  incident-date: 2025-11-04
  summary: >
    Repeated black-box confidence queries reconstructed sensitive training
    attributes from a clinical triage model.
"""

    def test_parses_yaml_case_studies_without_pyyaml(self):
        mock_resp = _make_mock_response(200, self.SAMPLE_YAML.encode("utf-8"))

        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            results = additional_sources.fetch_mitre_atlas_cases(max_items=5)

        self.assertEqual(len(results), 2)
        newest = results[0]
        self.assertEqual(newest["title"], "[MITRE ATLAS AML.CS0025] Prompt Injection Exfiltration on Enterprise Copilot")
        self.assertEqual(newest["link"], "https://atlas.mitre.org/studies/AML.CS0025")
        self.assertEqual(newest["pub_date_clean"], "2026-08-01")
        self.assertEqual(newest["source_type"], "mitre_atlas")
        self.assertEqual(newest["source_name"], "MITRE ATLAS")
        self.assertIn("Prompt Injection", newest["pre_scraped_text"])
        self.assertIn("Target: Enterprise Copilot Assistant", newest["pre_scraped_text"])
        self.assertIn("https://example.com/atlas-cs0025", newest["pre_scraped_text"])

        older = results[1]
        self.assertEqual(older["pub_date_clean"], "2025-11-04")
        self.assertIn("Repeated black-box confidence queries", older["description"])

    def test_uses_fallback_url_and_handles_empty_or_malformed_payloads(self):
        fallback_json = json.dumps(
            [{"id": "AML.CS0099", "name": "Fallback JSON Case", "incident-date": "2026", "summary": "Test summary."}]
        ).encode("utf-8")
        with patch(
            "scripts.additional_sources.safe_requests_get",
            side_effect=[None, _make_mock_response(200, fallback_json)],
        ):
            results = additional_sources.fetch_mitre_atlas_cases(max_items=5)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["pub_date_clean"], "2026-01-01")

        for bad_body in [b"", b"just a scalar string", b"not: [unclosed"]:
            with self.subTest(bad_body=bad_body), patch(
                "scripts.additional_sources.safe_requests_get",
                return_value=_make_mock_response(200, bad_body),
            ):
                self.assertEqual(additional_sources.fetch_mitre_atlas_cases(), [])

        with patch("scripts.additional_sources.safe_requests_get", return_value=None):
            self.assertEqual(additional_sources.fetch_mitre_atlas_cases(), [])

    def test_parses_wrapped_multiline_quoted_and_plain_yaml_scalars_across_items(self):
        pyyaml_wrapped_yaml = """id: atlas-data
name: ATLAS
case-studies:
- id: AML.CS0101
  name: Wrapped Single Quoted Case Study
  incident-date: '2026-09'
  summary: 'Attackers abused a multi-step RAG pipeline to bypass safety controls
    and exfiltrate internal credentials from enterprise connectors.'
  procedure:
  - tactic: Execution
    technique: Prompt Injection
    description: Embedded multi-line plain continuation text across line wrap
      boundaries without breaking subsequent keys.
- id: AML.CS0102
  name: Second Wrapped Double Quoted Case Study
  incident-date: "2026-10-15"
  summary: "Researchers demonstrated an autonomous agent sandbox escape that
    persisted across container restarts."
  procedure:
  - tactic: Persistence
    technique: Agent Tool Abuse
    description: Plain wrapped scalar on second item.
"""
        mock_resp = _make_mock_response(200, pyyaml_wrapped_yaml.encode("utf-8"))
        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            results = additional_sources.fetch_mitre_atlas_cases(max_items=10)

        self.assertEqual(len(results), 2)
        # Newest first: AML.CS0102 (2026-10-15), then AML.CS0101 (2026-09-01)
        second = results[0]
        first = results[1]

        self.assertEqual(second["title"], "[MITRE ATLAS AML.CS0102] Second Wrapped Double Quoted Case Study")
        self.assertEqual(second["pub_date_clean"], "2026-10-15")
        self.assertEqual(
            second["description"],
            "Researchers demonstrated an autonomous agent sandbox escape that persisted across container restarts.",
        )
        self.assertIn("Plain wrapped scalar on second item.", second["pre_scraped_text"])

        self.assertEqual(first["title"], "[MITRE ATLAS AML.CS0101] Wrapped Single Quoted Case Study")
        self.assertEqual(first["pub_date_clean"], "2026-09-01")
        self.assertFalse(first["description"].startswith("'"))
        self.assertEqual(
            first["description"],
            "Attackers abused a multi-step RAG pipeline to bypass safety controls and exfiltrate internal credentials from enterprise connectors.",
        )
        self.assertIn("boundaries without breaking subsequent keys.", first["pre_scraped_text"])

    def test_resolves_symlink_pointer_and_v6_keyed_case_studies_dict(self):
        v6_keyed_yaml = """id: atlas-data
version: 6.0.0
case-studies:
  AML.CS0201:
    name: Keyed V6 Case Study One
    incident-date: 2026-11
    summary: 'Keyed mapping summary wrapped across two lines to verify v6
      unwrapping and folding.'
  AML.CS0202:
    name: Keyed V6 Case Study Two
    incident-date: 2026-12-01
    summary: Direct keyed mapping entry.
"""
        requested_urls = []

        def fake_get(url, **kwargs):
            requested_urls.append(url)
            if url.endswith("/dist/ATLAS-latest.yaml"):
                return _make_mock_response(200, b"v6/ATLAS-2026.07.yaml\n")
            if url.endswith("/dist/v6/ATLAS-2026.07.yaml"):
                return _make_mock_response(200, v6_keyed_yaml.encode("utf-8"))
            return None

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_mitre_atlas_cases(max_items=10)

        self.assertEqual(
            requested_urls,
            [
                "https://raw.githubusercontent.com/mitre-atlas/atlas-data/main/dist/ATLAS-latest.yaml",
                "https://raw.githubusercontent.com/mitre-atlas/atlas-data/main/dist/v6/ATLAS-2026.07.yaml",
            ],
        )
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["title"], "[MITRE ATLAS AML.CS0202] Keyed V6 Case Study Two")
        self.assertEqual(results[0]["link"], "https://atlas.mitre.org/studies/AML.CS0202")
        self.assertEqual(results[1]["title"], "[MITRE ATLAS AML.CS0201] Keyed V6 Case Study One")
        self.assertIn("unwrapping and folding.", results[1]["description"])


class TestOhMyAiFeedHarvester(unittest.TestCase):
    """Tests fetch_ohmyai_feed RSS/Atom parsing, XXE rejection, 1MB cap, and timeout handling."""

    VALID_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Oh My AI Incidents</title>
        <item>
          <title>Autonomous Coding Agent Wipes Production Database</title>
          <link>https://ohmyai.ai/incidents/agent-db-wipe</link>
          <pubDate>Wed, 02 Dec 2026 14:30:00 GMT</pubDate>
          <description>&lt;p&gt;An AI coding assistant executed destructive migrations.&lt;/p&gt;</description>
        </item>
        <item>
          <title>Second Incident</title>
          <link>https://ohmyai.ai/incidents/second</link>
          <pubDate>Tue, 01 Dec 2026 09:00:00 GMT</pubDate>
          <description>Minor issue.</description>
        </item>
      </channel>
    </rss>"""

    def test_parses_rss_items_and_respects_max_items(self):
        mock_resp = _make_mock_response(200, self.VALID_RSS)
        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            results = additional_sources.fetch_ohmyai_feed(max_items=1)

        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["source_type"], "ohmyai_feed")
        self.assertEqual(item["source_name"], "Oh My AI")
        self.assertEqual(item["title"], "Autonomous Coding Agent Wipes Production Database")
        self.assertEqual(item["link"], "https://ohmyai.ai/incidents/agent-db-wipe")
        self.assertEqual(item["pub_date_clean"], "2026-12-02")
        self.assertEqual(item["description"], "An AI coding assistant executed destructive migrations.")

    def test_rejects_xxe_doctype_and_entity_payloads(self):
        xxe_payloads = [
            b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "http://169.254.169.254/">]><rss><channel><item><title>&xxe;</title><link>https://x.com</link></item></channel></rss>',
            b'<?xml version="1.0"?><!DOCTYPE rss SYSTEM "http://evil.example/dtd"><rss><channel></channel></rss>',
        ]
        for payload in xxe_payloads:
            with self.subTest(payload=payload[:40]), patch(
                "scripts.additional_sources.safe_requests_get",
                return_value=_make_mock_response(200, payload),
            ):
                self.assertEqual(additional_sources.fetch_ohmyai_feed(), [])

    def test_rejects_payloads_exceeding_1mb_cap(self):
        oversized_chunks = [b"x" * 600000, b"y" * 500000]  # 1,100,000 bytes > 1,048,576
        mock_resp = _make_mock_response(200, b"", chunks=oversized_chunks)

        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            self.assertEqual(additional_sources.fetch_ohmyai_feed(), [])

    def test_handles_timeout_http_error_and_malformed_xml(self):
        with patch("scripts.additional_sources.safe_requests_get", return_value=None):
            self.assertEqual(additional_sources.fetch_ohmyai_feed(), [])

        for resp in [
            _make_mock_response(500, b"Internal Server Error"),
            _make_mock_response(200, b"<rss><channel><item><title>Unclosed"),
        ]:
            with self.subTest(status=resp.status_code), patch(
                "scripts.additional_sources.safe_requests_get", return_value=resp
            ):
                self.assertEqual(additional_sources.fetch_ohmyai_feed(), [])


class TestSecurityAndVendorStatusRssFeeds(unittest.TestCase):
    """Tests fetch_security_rss_feeds AI filtering, vendor outage filtering, and isolation."""

    SECURITY_RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Critical Prompt Injection Flaw Found in Popular LLM Agent Framework</title>
          <link>https://www.bleepingcomputer.com/news/security/llm-agent-flaw/</link>
          <pubDate>Thu, 03 Dec 2026 08:00:00 GMT</pubDate>
          <description>Researchers disclosed a jailbreak vulnerability affecting MCP tool calls.</description>
        </item>
        <item>
          <title>Router Firmware Patch Fixes Legacy SNMP Buffer Overflow</title>
          <link>https://www.bleepingcomputer.com/news/security/router-snmp-patch/</link>
          <pubDate>Thu, 03 Dec 2026 07:00:00 GMT</pubDate>
          <description>Enterprise network switches received a routine firmware update.</description>
        </item>
      </channel>
    </rss>"""

    VENDOR_STATUS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Elevated Error Rates on ChatGPT and Responses API</title>
          <link>https://status.openai.com/incidents/inc123</link>
          <pubDate>Thu, 03 Dec 2026 11:00:00 GMT</pubDate>
          <description>Investigating degraded performance and 503 errors across API endpoints.</description>
        </item>
        <item>
          <title>Scheduled Maintenance for Billing Portal</title>
          <link>https://status.openai.com/incidents/maint456</link>
          <pubDate>Wed, 02 Dec 2026 03:00:00 GMT</pubDate>
          <description>Routine maintenance window completed with zero customer impact.</description>
        </item>
      </channel>
    </rss>"""

    def test_distinguishes_security_rss_and_vendor_status_and_isolates_feed_errors(self):
        def fake_get(url, **kwargs):
            if "bleepingcomputer.com" in url:
                return _make_mock_response(200, self.SECURITY_RSS_XML)
            if "feedburner.com" in url:
                return None  # Simulates timeout/network failure on The Hacker News
            if "microsoft.com" in url:
                return _make_mock_response(200, b"<broken xml")
            if "status.openai.com" in url:
                return _make_mock_response(200, self.VENDOR_STATUS_XML)
            if "status.anthropic.com" in url:
                raise RuntimeError("Unexpected feed parser exception")
            return None

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_security_rss_feeds(max_items=10)

        self.assertEqual(len(results), 2)
        by_type = {item["source_type"]: item for item in results}
        self.assertIn("security_rss", by_type)
        self.assertIn("vendor_status", by_type)

        sec_item = by_type["security_rss"]
        self.assertIn("Prompt Injection", sec_item["title"])
        self.assertNotIn("pre_scraped_text", sec_item)

        status_item = by_type["vendor_status"]
        self.assertEqual(status_item["source_name"], "OpenAI Status")
        self.assertIn("Elevated Error Rates", status_item["title"])
        self.assertIn("Vendor Status Source: OpenAI Status", status_item["pre_scraped_text"])
        self.assertIn("503 errors", status_item["pre_scraped_text"])


class TestGithubAiAdvisoriesHarvester(unittest.TestCase):
    """Tests fetch_github_ai_advisories filtering, schema, recency cutoff, and HTTP errors."""

    def test_extracts_ai_advisories_and_excludes_non_ai_or_stale(self):
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_iso = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%dT%H:%M:%SZ")

        crit_payload = [
            {
                "ghsa_id": "GHSA-aaaa-1111-2222",
                "cve_id": "CVE-2026-7777",
                "html_url": "https://github.com/advisories/GHSA-aaaa-1111-2222",
                "severity": "critical",
                "published_at": now_iso,
                "summary": "Command injection in mcp-server-git tool invocation",
                "description": "Unsanitized arguments in Model Context Protocol server allow RCE.",
                "cvss": {"score": 9.6},
                "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "mcp-server-git"}}],
            },
            {
                "ghsa_id": "GHSA-bbbb-3333-4444",
                "html_url": "https://github.com/advisories/GHSA-bbbb-3333-4444",
                "severity": "critical",
                "published_at": now_iso,
                "summary": "SQL injection in legacy PHP accounting plugin",
                "description": "Unrelated web CMS database flaw.",
                "vulnerabilities": [{"package": {"ecosystem": "composer", "name": "acme/cms"}}],
            },
            {
                "ghsa_id": "GHSA-cccc-5555-6666",
                "html_url": "https://github.com/advisories/GHSA-cccc-5555-6666",
                "severity": "critical",
                "published_at": stale_iso,
                "summary": "Old LLM advisory outside days_back window",
                "description": "Old Ollama issue.",
            },
        ]
        high_payload = [
            {
                "ghsa_id": "GHSA-dddd-7777-8888",
                "identifiers": [{"type": "CVE", "value": "CVE-2026-8888"}],
                "html_url": "https://github.com/advisories/GHSA-dddd-7777-8888",
                "severity": "high",
                "published_at": now_iso,
                "summary": "SSRF bypass in LiteLLM proxy",
                "description": "Server-side request forgery in LiteLLM gateway.",
                "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "litellm"}}],
            }
        ]

        def fake_get(url, params=None, **kwargs):
            sev = (params or {}).get("severity")
            if sev == "critical":
                return _make_mock_response(200, json.dumps(crit_payload).encode("utf-8"))
            if sev == "high":
                return _make_mock_response(200, json.dumps(high_payload).encode("utf-8"))
            return _make_mock_response(404, b"")

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_github_ai_advisories(max_items=10, days_back=14)

        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["source_type"], "github_advisories")
        self.assertIn("GHSA-aaaa-1111-2222/CVE-2026-7777", results[0]["title"])
        self.assertIn("GHSA ID: GHSA-aaaa-1111-2222", results[0]["pre_scraped_text"])
        self.assertIn("pip:mcp-server-git", results[0]["pre_scraped_text"])
        self.assertIn("GHSA-dddd-7777-8888/CVE-2026-8888", results[1]["title"])

    def test_handles_http_errors_and_invalid_json(self):
        for resp in [
            None,
            _make_mock_response(403, b'{"message": "rate limit"}'),
            _make_mock_response(200, b"not-json"),
            _make_mock_response(200, b'{"unexpected": "dict"}'),
        ]:
            with self.subTest(resp=resp), patch(
                "scripts.additional_sources.safe_requests_get", return_value=resp
            ):
                self.assertEqual(additional_sources.fetch_github_ai_advisories(), [])


class TestFetchAllAdditionalSourcesAggregator(unittest.TestCase):
    """Tests fetch_all_additional_sources error isolation, deduplication, and output schema."""

    def test_isolates_source_failures_deduplicates_and_preserves_schema(self):
        nvd_item = {
            "title": "Shared Incident Title",
            "link": "https://www.example.com/shared-case?utm_source=nvd",
            "pub_date": "2026-12-03",
            "pub_date_clean": "2026-12-03",
            "description": "NVD description.",
            "source_type": "nist_nvd",
            "source_name": "NIST NVD",
            "pre_scraped_text": "Detailed CVE body.",
        }
        ohmyai_url_dup = {
            "title": "Different Headline Same Canonical Link",
            "link": "http://example.com/shared-case/",
            "pub_date": "2026-12-03",
            "pub_date_clean": "2026-12-03",
            "description": "Duplicate URL with http/no-www/trailing slash.",
            "source_type": "ohmyai_feed",
            "source_name": "Oh My AI",
        }
        sec_title_dup = {
            "title": "shared incident title",
            "link": "https://other.example.com/unique-url",
            "pub_date": "2026-12-03",
            "pub_date_clean": "2026-12-03",
            "description": "Duplicate lowercased title.",
            "source_type": "security_rss",
            "source_name": "BleepingComputer",
        }
        gh_unique = {
            "title": "[GHSA-1234-5678-9012] (CRITICAL): Unique AI Advisory",
            "link": "https://github.com/advisories/GHSA-1234-5678-9012",
            "pub_date": "2026-12-03T00:00:00Z",
            "pub_date_clean": "2026-12-03",
            "description": "Unique advisory description.",
            "source_type": "github_advisories",
            "source_name": "GitHub Security Advisories",
            "pre_scraped_text": "Full advisory body.",
        }

        with patch("scripts.additional_sources.fetch_nist_nvd_ai_cves", return_value=[nvd_item]), patch(
            "scripts.additional_sources.fetch_mitre_atlas_cases", side_effect=RuntimeError("ATLAS crashed")
        ), patch(
            "scripts.additional_sources.fetch_ohmyai_feed", return_value=[ohmyai_url_dup]
        ), patch(
            "scripts.additional_sources.fetch_security_rss_feeds", return_value=[sec_title_dup]
        ), patch(
            "scripts.additional_sources.fetch_github_ai_advisories", return_value=[gh_unique]
        ):
            results = additional_sources.fetch_all_additional_sources(max_per_source=10, days_back=14)

        self.assertEqual(len(results), 2)
        required_keys = {"title", "link", "pub_date", "pub_date_clean", "description", "source_type", "source_name"}
        for item in results:
            self.assertTrue(required_keys.issubset(item.keys()))
        self.assertEqual(results[0]["source_type"], "nist_nvd")
        self.assertEqual(results[1]["source_type"], "github_advisories")


class TestFix4FalsePositiveAndOhMyAiFiltering(unittest.TestCase):
    """Regression tests for Fix 4: NVD/GHSA kernel & attribution filtering and Oh My AI cleanup."""

    def test_config_exposes_advisory_and_ohmyai_exclusion_filters(self):
        cfg = additional_sources._load_config()
        self.assertIn("linux:linux_kernel", cfg["nist_nvd"]["exclude_cpe_products"])
        self.assertIn("in the linux kernel,", cfg["nist_nvd"]["exclude_description_prefixes"])
        self.assertIn("/news/", cfg["ohmyai_feed"]["exclude_url_paths"])
        self.assertIn("ai news archive", cfg["ohmyai_feed"]["exclude_title_substrings"])
        self.assertIn("advisory_filter", cfg)
        self.assertIn("anthropic's oss scanner", cfg["advisory_filter"]["attribution_phrases"])

    def test_nvd_excludes_linux_kernel_and_scanner_attribution_but_retains_real_ai_cves(self):
        payload = {
            "vulnerabilities": [
                {
                    "cve": {
                        "id": "CVE-2026-99583",
                        "published": "2026-12-03T10:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 7.8, "baseSeverity": "HIGH"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "In the Linux kernel, the following vulnerability has been resolved: "
                                    "net/tcp: fix use-after-free in socket teardown. Note: this commit "
                                    "description was generated by an LLM."
                                ),
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:o:linux:linux_kernel:*:*:*:*:*:*:*:*"}]}]}
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99668",
                        "published": "2026-12-03T11:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 8.4, "baseSeverity": "HIGH"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "In the Linux kernel, the following vulnerability has been resolved: "
                                    "ext4: fix race condition. Patch summary written by an LLM during "
                                    "AI-assisted code review."
                                ),
                            }
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99700",
                        "published": "2026-12-03T12:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.1, "baseSeverity": "CRITICAL"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Heap buffer overflow in acme-xml-parser when parsing untrusted "
                                    "attributes. Discovered using Anthropic's OSS Scanner."
                                ),
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:acme:xml_parser:1.0:*:*:*:*:*:*:*"}]}]}
                        ],
                        "references": [{"url": "https://red.anthropic.com/2026/oss-scanner-xml"}],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99701",
                        "published": "2026-12-03T13:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.4, "baseSeverity": "CRITICAL"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Arbitrary code execution in PyTorch torch.load weights parser. "
                                    "Discovered using Anthropic's OSS Scanner."
                                ),
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:pytorch:pytorch:2.4:*:*:*:*:*:*:*"}]}]}
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99702",
                        "published": "2026-12-03T14:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 8.8, "baseSeverity": "HIGH"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Remote code execution in vLLM distributed worker deserialization. "
                                    "Found using an AI scanner."
                                ),
                            }
                        ],
                    }
                },
            ]
        }
        mock_resp = _make_mock_response(200, json.dumps(payload).encode("utf-8"))
        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            results = additional_sources.fetch_nist_nvd_ai_cves(max_items=10, days_back=14)

        ids = [r["link"].rsplit("/", 1)[-1] for r in results]
        self.assertEqual(ids, ["CVE-2026-99701", "CVE-2026-99702"])
        self.assertIn("Discovered using Anthropic's OSS Scanner", results[0]["pre_scraped_text"])

    def test_ghsa_excludes_pion_dtls_scanner_false_positive_and_retains_real_ai_packages(self):
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        crit_payload = [
            {
                "ghsa_id": "GHSA-hhpj-h56m-9f2p",
                "cve_id": "CVE-2026-50001",
                "html_url": "https://github.com/advisories/GHSA-hhpj-h56m-9f2p",
                "severity": "critical",
                "published_at": now_iso,
                "summary": "Improper certificate validation in pion/dtls handshake",
                "description": (
                    "A flaw in DTLS cookie handling allows spoofing. "
                    "Discovered using Anthropic's OSS Scanner (Claude)."
                ),
                "cvss": {"score": 9.1},
                "vulnerabilities": [{"package": {"ecosystem": "go", "name": "github.com/pion/dtls"}}],
            },
            {
                "ghsa_id": "GHSA-real-torch-0001",
                "cve_id": "CVE-2026-50002",
                "html_url": "https://github.com/advisories/GHSA-real-torch-0001",
                "severity": "critical",
                "published_at": now_iso,
                "summary": "Arbitrary code execution via crafted checkpoint",
                "description": "Unsafe deserialization in tensor loader. Discovered using Anthropic's OSS Scanner.",
                "cvss": {"score": 9.8},
                "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "torch"}}],
            },
        ]
        high_payload = [
            {
                "ghsa_id": "GHSA-real-gradio-0002",
                "cve_id": "CVE-2026-50003",
                "html_url": "https://github.com/advisories/GHSA-real-gradio-0002",
                "severity": "high",
                "published_at": now_iso,
                "summary": "Path traversal in Gradio file preview endpoint",
                "description": "Arbitrary file read in Gradio UI. Found using an AI.",
                "cvss": {"score": 8.2},
                "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "gradio"}}],
            },
            {
                "ghsa_id": "GHSA-real-ray-0003",
                "cve_id": "CVE-2026-50004",
                "html_url": "https://github.com/advisories/GHSA-real-ray-0003",
                "severity": "high",
                "published_at": now_iso,
                "summary": "Unauthenticated job submission RCE",
                "description": "Missing auth check in dashboard API. Found via AI-assisted code review.",
                "cvss": {"score": 8.6},
                "vulnerabilities": [{"package": {"ecosystem": "pip", "name": "ray"}}],
            },
        ]

        def fake_get(url, params=None, **kwargs):
            sev = (params or {}).get("severity")
            if sev == "critical":
                return _make_mock_response(200, json.dumps(crit_payload).encode("utf-8"))
            if sev == "high":
                return _make_mock_response(200, json.dumps(high_payload).encode("utf-8"))
            return _make_mock_response(404, b"")

        with patch("scripts.additional_sources.safe_requests_get", side_effect=fake_get):
            results = additional_sources.fetch_github_ai_advisories(max_items=10, days_back=14)

        titles = [r["title"] for r in results]
        self.assertEqual(len(results), 3)
        self.assertFalse(any("GHSA-hhpj-h56m-9f2p" in t for t in titles))
        self.assertTrue(any("GHSA-real-torch-0001" in t for t in titles))
        self.assertTrue(any("GHSA-real-gradio-0002" in t for t in titles))
        self.assertTrue(any("GHSA-real-ray-0003" in t for t in titles))

    def test_ohmyai_filters_archive_pages_repairs_mojibake_preserves_utf8_and_pre_scrapes(self):
        # Double-encoded UTF-8-as-Latin1/CP1252 mojibake + valid UTF-8 characters
        mojibake_rss = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            "<rss version=\"2.0\"><channel><title>Oh My AI</title>\n"
            "  <item>\n"
            "    <title>AI News Archive \u00c2\u00b7 Oh My AI</title>\n"
            "    <link>https://ohmyai.ai/news/</link>\n"
            "    <pubDate>Thu, 03 Dec 2026 10:00:00 GMT</pubDate>\n"
            "    <description>Browse all AI news stories.</description>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>Weekly Roundup</title>\n"
            "    <link>https://ohmyai.ai/archive</link>\n"
            "    <pubDate>Thu, 03 Dec 2026 09:00:00 GMT</pubDate>\n"
            "    <description>Index page for past coverage.</description>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>Agent\u00e2\u20ac\u2122s Leak \u00c2\u00b7 Model \u00e2\u20ac\u201d \u201cZero-Click\u201d Exfiltration</title>\n"
            "    <link>https://ohmyai.ai/news/agent-zero-click-exfiltration</link>\n"
            "    <pubDate>Thu, 03 Dec 2026 12:00:00 GMT</pubDate>\n"
            "    <description>&lt;p&gt;An autonomous agent leaked API keys via hidden Markdown \u00e2\u20ac\u201d affecting 12k workspaces.&lt;/p&gt;</description>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>Short UTF-8 Entry \u00b7 Caf\u00e9 \u2014 Alert</title>\n"
            "    <link>https://ohmyai.ai/incidents/short-alert</link>\n"
            "    <pubDate>Wed, 02 Dec 2026 08:00:00 GMT</pubDate>\n"
            "    <description>Brief note.</description>\n"
            "  </item>\n"
            "</channel></rss>"
        ).encode("utf-8")

        mock_resp = _make_mock_response(200, mojibake_rss)
        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_resp):
            results = additional_sources.fetch_ohmyai_feed(max_items=10)

        self.assertEqual(len(results), 2)
        first = results[0]
        self.assertEqual(first["link"], "https://ohmyai.ai/news/agent-zero-click-exfiltration")
        self.assertEqual(first["title"], "Agent\u2019s Leak \u00b7 Model \u2014 \u201cZero-Click\u201d Exfiltration")
        self.assertEqual(
            first["description"],
            "An autonomous agent leaked API keys via hidden Markdown \u2014 affecting 12k workspaces.",
        )
        self.assertIn("pre_scraped_text", first)
        self.assertIn("Source: Oh My AI", first["pre_scraped_text"])
        self.assertIn("affecting 12k workspaces.", first["pre_scraped_text"])

        second = results[1]
        self.assertEqual(second["title"], "Short UTF-8 Entry \u00b7 Caf\u00e9 \u2014 Alert")
        self.assertNotIn("pre_scraped_text", second)

    def test_repair_mojibake_preserves_valid_utf8_punctuation_combos_and_fixes_double_encoded(self):
        valid_utf8_samples = [
            "Er sagte \u201eGro\u00df\u201c und ging weiter.",
            "The model \u201cGro\u00df\u201d leaked keys.",
            "Ma\u00df\u2014nahme ohne Leerzeichen",
            "Gro\u00df\u2026 sehr gro\u00df!",
            "Gro\u00df\u00b7Klein",
            "L\u2019\u00c9T\u00c9\u2019s AI Outage",
            "\u201cLe caf\u00e9\u201d\u2026 un incident IA",
            "Gr\u00f6\u00dfere Sicherheitsl\u00fccke bei KI-Systemen: \u00e4\u00f6\u00fc\u00df \u00c4\u00d6\u00dc \u041f\u0435\u0440\u0435\u043f\u0443\u0442\u0430\u043b\u0438 \U0001f916",
        ]
        for sample in valid_utf8_samples:
            with self.subTest(valid_utf8=sample):
                self.assertEqual(additional_sources._repair_mojibake(sample), sample)

        mojibake_pairs = [
            ("AI News Archive \u00c2\u00b7 Oh My AI", "AI News Archive \u00b7 Oh My AI"),
            ("Model \u00e2\u20ac\u201d Alert \u00e2\u20ac\u2122s", "Model \u2014 Alert \u2019s"),
            ("\u00c3\u00a4\u00c3\u00b6\u00c3\u00bc", "\u00e4\u00f6\u00fc"),
            ("\u00f0\u0178\u00a4\u0096", "\U0001f916"),
        ]
        for broken, expected in mojibake_pairs:
            with self.subTest(mojibake=broken):
                self.assertEqual(additional_sources._repair_mojibake(broken), expected)

    def test_nvd_excludes_named_ai_scanner_agents_and_ohmyai_anchors_archive_titles(self):
        payload = {
            "vulnerabilities": [
                {
                    "cve": {
                        "id": "CVE-2026-99801",
                        "published": "2026-12-03T10:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 8.8, "baseSeverity": "HIGH"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Heap-based buffer overflow in libpng pngrutil.c allows crash. "
                                    "Vulnerability found by OpenAI Aardvark autonomous security agent."
                                ),
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:libpng:libpng:1.6:*:*:*:*:*:*:*"}]}]}
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99802",
                        "published": "2026-12-03T11:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.0, "baseSeverity": "CRITICAL"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Stack buffer underflow in FFmpeg avcodec wavpack decoder. "
                                    "Discovered and reported by Google DeepMind's Big Sleep AI agent."
                                ),
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:ffmpeg:ffmpeg:7.0:*:*:*:*:*:*:*"}]}]}
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99803",
                        "published": "2026-12-03T12:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 8.1, "baseSeverity": "HIGH"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Use-after-free in curl HTTP/2 stream closure. "
                                    "This vulnerability was identified with the assistance of an LLM."
                                ),
                            }
                        ],
                        "configurations": [
                            {"nodes": [{"cpeMatch": [{"criteria": "cpe:2.3:a:haxx:curl:8.5:*:*:*:*:*:*:*"}]}]}
                        ],
                    }
                },
                {
                    "cve": {
                        "id": "CVE-2026-99804",
                        "published": "2026-12-03T13:00:00.000Z",
                        "metrics": {"cvssMetricV31": [{"cvssData": {"baseScore": 9.3, "baseSeverity": "CRITICAL"}}]},
                        "descriptions": [
                            {
                                "lang": "en",
                                "value": (
                                    "Remote code execution in Ollama model runner GGUF parser. "
                                    "Discovered and reported by Google DeepMind's Big Sleep AI agent."
                                ),
                            }
                        ],
                    }
                },
            ]
        }
        mock_nvd = _make_mock_response(200, json.dumps(payload).encode("utf-8"))
        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_nvd):
            nvd_results = additional_sources.fetch_nist_nvd_ai_cves(max_items=10, days_back=14)

        self.assertEqual([r["link"].rsplit("/", 1)[-1] for r in nvd_results], ["CVE-2026-99804"])

        # Oh My AI: real incident containing "Incident Archive" mid-title must NOT be dropped,
        # while standalone/prefix archive header titles ARE dropped.
        ohmyai_rss = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<rss version="2.0"><channel><title>Oh My AI</title>\n'
            "  <item>\n"
            "    <title>Hackers Breach Hospital Incident Archive Using AI</title>\n"
            "    <link>https://ohmyai.ai/news/hospital-breach</link>\n"
            "    <pubDate>Thu, 03 Dec 2026 14:00:00 GMT</pubDate>\n"
            "    <description>Attackers exploited an AI triage portal to breach a hospital archive.</description>\n"
            "  </item>\n"
            "  <item>\n"
            "    <title>Incident Archive | Oh My AI</title>\n"
            "    <link>https://ohmyai.ai/all-stories</link>\n"
            "    <pubDate>Thu, 03 Dec 2026 13:00:00 GMT</pubDate>\n"
            "    <description>Archive index page.</description>\n"
            "  </item>\n"
            "</channel></rss>"
        ).encode("utf-8")
        mock_ohmyai = _make_mock_response(200, ohmyai_rss)
        with patch("scripts.additional_sources.safe_requests_get", return_value=mock_ohmyai):
            ohmyai_results = additional_sources.fetch_ohmyai_feed(max_items=10)

        self.assertEqual(len(ohmyai_results), 1)
        self.assertEqual(ohmyai_results[0]["title"], "Hackers Breach Hospital Incident Archive Using AI")
        self.assertEqual(ohmyai_results[0]["link"], "https://ohmyai.ai/news/hospital-breach")


if __name__ == "__main__":
    unittest.main()
