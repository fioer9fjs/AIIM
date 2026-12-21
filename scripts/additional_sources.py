"""
Additional Real-World AI Incident RSS/Atom Harvesters for Global AI Incident Monitor (AIIM).

Option B Harvesters (configured exclusively via config/additional_sources.json):
  1. Tech & Investigative News RSS/Atom including DACH (source_type="tech_news_rss")
  2. Security News RSS/Atom (source_type="security_rss")
  3. Regulatory & Enforcement RSS/Atom (source_type="regulatory_rss")
  4. Official AI Vendor Status RSS feeds (source_type="vendor_status")

Security invariants:
  - All outbound HTTP URLs and redirect hops are validated with fail-closed SSRF protection.
  - Sensitive auth headers are stripped on cross-host redirects and HTTPS->HTTP downgrades.
  - Bounded connect/read timeouts (<= 8s) and strict 1 MB response byte cap for XML feeds.
  - All RSS/Atom XML parsing enforces the 1 MB cap and rejects <!ENTITY / <!DOCTYPE (XXE guard).
  - TLS verification is always enabled; no shell=True, pickle, or yaml.load.
"""

from __future__ import annotations

import email.utils
import ipaddress
import json
import os
import re
import socket
import urllib.parse
import xml.etree.ElementTree as ET
try:
    import defusedxml.ElementTree as _DEFUSED_ET
except ImportError:  # pragma: no cover - defusedxml is pinned in requirements.txt
    _DEFUSED_ET = None
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

_CONFIG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "config", "additional_sources.json")
)

_DEFAULT_MAX_XML_BYTES = 1048576  # 1 MB strict cap for XML feeds
_DEFAULT_TIMEOUT = (4.0, 8.0)
_DEFAULT_MAX_REDIRECTS = 2
_DEFAULT_USER_AGENT = "AIIM-IncidentMonitor/1.0 (+https://github.com/aiim)"

_XXE_PATTERN = re.compile(rb"<!\s*(?:ENTITY|DOCTYPE)\b", re.IGNORECASE)

_TRACKING_QUERY_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "source",
    "fbclid",
    "gclid",
}

try:
    from scripts.ingest import is_safe_public_url as _ingest_is_safe_public_url
except Exception:
    _ingest_is_safe_public_url = None


def _local_is_safe_public_url(url: str) -> bool:
    """Fail-closed SSRF guard blocking private, loopback, link-local, and metadata hosts."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urllib.parse.urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        hostname = parsed.hostname
        if not hostname:
            return False
        hostname_lower = hostname.lower()
        if hostname_lower in (
            "localhost",
            "127.0.0.1",
            "::1",
            "0.0.0.0",
            "metadata.google.internal",
            "metadata",
        ):
            return False

        addr_info = socket.getaddrinfo(hostname, None)
        if not addr_info:
            return False
        for entry in addr_info:
            ip = ipaddress.ip_address(entry[4][0])
            check_ip = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
            if (
                not check_ip.is_global
                or check_ip.is_private
                or check_ip.is_loopback
                or check_ip.is_link_local
                or check_ip.is_reserved
                or check_ip.is_multicast
                or check_ip.is_unspecified
            ):
                return False
        return True
    except Exception:
        return False


def is_safe_public_url(url: str) -> bool:
    """Validates that a URL resolves strictly to public IP space (SSRF protection)."""
    if _ingest_is_safe_public_url is not None:
        return bool(_ingest_is_safe_public_url(url))
    return _local_is_safe_public_url(url)


def _load_config() -> Dict[str, Any]:
    """Loads additional source settings from config/additional_sources.json."""
    if os.path.exists(_CONFIG_PATH):
        try:
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except Exception as exc:
            print(f"[WARN] Failed to load additional_sources.json: {exc}")
    return {}


def _get_http_settings(cfg: Dict[str, Any]) -> Tuple[Tuple[float, float], int, int, str]:
    """Extracts bounded HTTP settings from config."""
    http_cfg = cfg.get("http", {}) if isinstance(cfg.get("http"), dict) else {}
    connect_to = min(8.0, max(0.5, float(http_cfg.get("timeout_connect_sec", _DEFAULT_TIMEOUT[0]))))
    read_to = min(8.0, max(0.5, float(http_cfg.get("timeout_read_sec", _DEFAULT_TIMEOUT[1]))))
    max_redirects = max(0, min(5, int(http_cfg.get("max_redirects", _DEFAULT_MAX_REDIRECTS))))
    max_xml_bytes = min(_DEFAULT_MAX_XML_BYTES, int(http_cfg.get("max_xml_bytes", _DEFAULT_MAX_XML_BYTES)))
    user_agent = str(http_cfg.get("user_agent", _DEFAULT_USER_AGENT))
    return (connect_to, read_to), max_redirects, max_xml_bytes, user_agent


def safe_requests_get(
    url: str,
    headers: Optional[Dict[str, str]] = None,
    params: Optional[Dict[str, Any]] = None,
    timeout: Tuple[float, float] = _DEFAULT_TIMEOUT,
    max_redirects: int = _DEFAULT_MAX_REDIRECTS,
) -> Optional[requests.Response]:
    """
    Executes HTTP GET with hop-by-hop SSRF validation, TLS verification, and bounded timeouts.
    """
    if not url or not isinstance(url, str):
        return None

    connect_to = min(8.0, float(timeout[0])) if isinstance(timeout, tuple) else min(8.0, float(timeout))
    read_to = min(8.0, float(timeout[1])) if isinstance(timeout, tuple) else min(8.0, float(timeout))
    hop_timeout = (connect_to, read_to)

    current_url = url.strip()
    hop_headers = dict(headers or {})
    session = requests.Session()
    adapter = HTTPAdapter(max_retries=0)
    session.mount("https://", adapter)
    session.mount("http://", adapter)

    try:
        for hop in range(max_redirects + 1):
            if not is_safe_public_url(current_url):
                print(f"  [SSRF BLOCKED] Refused request to unsafe/non-public URL: {current_url[:80]}")
                return None

            req_kwargs: Dict[str, Any] = {
                "headers": hop_headers,
                "timeout": hop_timeout,
                "stream": True,
                "allow_redirects": False,
                "verify": True,
            }
            if hop == 0 and params:
                req_kwargs["params"] = params

            resp = session.get(current_url, **req_kwargs)
            if resp is None:
                return None

            if resp.is_redirect or resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location") if hasattr(resp, "headers") else None
                if hasattr(resp, "close"):
                    resp.close()
                if not location:
                    return None
                next_url = urllib.parse.urljoin(current_url, location)
                cur_parsed = urllib.parse.urlparse(current_url)
                next_parsed = urllib.parse.urlparse(next_url)
                cur_host = (cur_parsed.hostname or "").lower()
                next_host = (next_parsed.hostname or "").lower()
                cur_scheme = (cur_parsed.scheme or "").lower()
                next_scheme = (next_parsed.scheme or "").lower()
                if next_host != cur_host or (cur_scheme == "https" and next_scheme != "https"):
                    sensitive = {"authorization", "apikey", "x-api-key", "cookie"}
                    hop_headers = {
                        k: v for k, v in hop_headers.items() if k.lower() not in sensitive
                    }
                current_url = next_url
                continue

            return resp
    except Exception:
        return None
    return None


def _read_bounded_bytes(resp: Any, max_bytes: int) -> Optional[bytes]:
    """Reads response body up to max_bytes; returns None if payload exceeds the cap."""
    if resp is None:
        return None
    try:
        chunks: List[bytes] = []
        total = 0
        if hasattr(resp, "iter_content"):
            for chunk in resp.iter_content(chunk_size=16384):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
            if chunks:
                return b"".join(chunks)

        raw = getattr(resp, "content", None)
        if isinstance(raw, bytes):
            if len(raw) > max_bytes:
                return None
            return raw
        text = getattr(resp, "text", None)
        if isinstance(text, str):
            encoded = text.encode("utf-8", errors="replace")
            if len(encoded) > max_bytes:
                return None
            return encoded
    except Exception:
        return None
    finally:
        if hasattr(resp, "close"):
            try:
                resp.close()
            except Exception:
                pass
    return b""


def _normalize_url(url: str) -> str:
    """Normalizes URLs for duplicate detection across harvesters."""
    if not url or not isinstance(url, str):
        return ""
    parsed = urllib.parse.urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    if scheme == "http":
        scheme = "https"
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path.rstrip("/")
    query_params = urllib.parse.parse_qs(parsed.query)
    clean_params: List[Tuple[str, str]] = []
    for key in sorted(query_params.keys()):
        if key.lower() not in _TRACKING_QUERY_PARAMS:
            for val in query_params[key]:
                clean_params.append((key, val))
    return urllib.parse.urlunparse((scheme, netloc, path, "", urllib.parse.urlencode(clean_params), ""))


_CP1252_EXTRA_CHAR_TO_BYTE: Dict[str, int] = {
    "\u20ac": 0x80,
    "\u201a": 0x82,
    "\u0192": 0x83,
    "\u201e": 0x84,
    "\u2026": 0x85,
    "\u2020": 0x86,
    "\u2021": 0x87,
    "\u02c6": 0x88,
    "\u2030": 0x89,
    "\u0160": 0x8A,
    "\u2039": 0x8B,
    "\u0152": 0x8C,
    "\u017d": 0x8E,
    "\u2018": 0x91,
    "\u2019": 0x92,
    "\u201c": 0x93,
    "\u201d": 0x94,
    "\u2022": 0x95,
    "\u2013": 0x96,
    "\u2014": 0x97,
    "\u02dc": 0x98,
    "\u2122": 0x99,
    "\u0161": 0x9A,
    "\u203a": 0x9B,
    "\u0153": 0x9C,
    "\u017e": 0x9E,
    "\u0178": 0x9F,
}
_CP1252_CONT_CHARS = "".join(["\u0080-\u00bf", *sorted(_CP1252_EXTRA_CHAR_TO_BYTE.keys())])
_MOJIBAKE_SEQ_RE = re.compile(
    rf"\u00f0[{_CP1252_CONT_CHARS}]{{3}}"
    rf"|\u00e2[{_CP1252_CONT_CHARS}]{{2}}"
    rf"|\u00c3[{_CP1252_CONT_CHARS}]"
    rf"|\u00c2[\u0080-\u00bf]"
)


def _repair_mojibake(text: str) -> str:
    """Repairs UTF-8-decoded-as-Latin-1/CP1252 mojibake sequences while preserving valid UTF-8."""
    if not text or text.isascii():
        return text

    def _decode_match(match: re.Match[str]) -> str:
        seq = match.group(0)
        raw = bytearray()
        for ch in seq:
            code = ord(ch)
            if code <= 0xFF:
                raw.append(code)
            elif ch in _CP1252_EXTRA_CHAR_TO_BYTE:
                raw.append(_CP1252_EXTRA_CHAR_TO_BYTE[ch])
            else:
                return seq
        try:
            return bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return seq

    repaired = text
    for _ in range(2):
        updated = _MOJIBAKE_SEQ_RE.sub(_decode_match, repaired)
        if updated == repaired:
            break
        repaired = updated
    return repaired


def _strip_html(raw_text: str) -> str:
    """Converts HTML snippets to clean single-spaced plain UTF-8 text."""
    if not raw_text:
        return ""
    cleaned = raw_text
    if "<" in raw_text and ">" in raw_text:
        try:
            soup = BeautifulSoup(raw_text, "html.parser")
            cleaned = soup.get_text(" ", strip=True)
        except Exception:
            cleaned = re.sub(r"<[^>]+>", " ", raw_text)
    else:
        cleaned = re.sub(r"<[^>]+>", " ", raw_text)
    cleaned = _repair_mojibake(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _parse_date_clean(raw_date: str) -> str:
    """Normalizes RSS/ISO/partial dates into YYYY-MM-DD, defaulting to today UTC."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not raw_date or not isinstance(raw_date, str):
        return today_str
    text = raw_date.strip()
    if not text:
        return today_str

    iso_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if iso_match:
        try:
            dt = datetime(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass

    ym_match = re.match(r"^(\d{4})-(\d{2})$", text)
    if ym_match:
        try:
            dt = datetime(int(ym_match.group(1)), int(ym_match.group(2)), 1)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    if re.match(r"^\d{4}$", text):
        return f"{text}-01-01"

    try:
        dt_parsed = email.utils.parsedate_to_datetime(text)
        if dt_parsed is not None:
            return dt_parsed.strftime("%Y-%m-%d")
    except Exception:
        pass

    return today_str


def _parse_datetime_utc(raw_date: str) -> Optional[datetime]:
    """Parses an ISO-8601 or RFC-2822 timestamp into a timezone-aware UTC datetime."""
    if not raw_date or not isinstance(raw_date, str):
        return None
    text = raw_date.strip()
    if not text:
        return None
    try:
        iso_text = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso_text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt is not None:
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        pass
    return None


def _compile_keyword_pattern(keywords: List[str]) -> Optional[re.Pattern[str]]:
    """Compiles a Unicode-alphanumeric-boundary-safe case-insensitive regex for keywords."""
    cleaned = [k.strip() for k in keywords if isinstance(k, str) and k.strip()]
    if not cleaned:
        return None
    parts = [rf"(?<![^\W_]){re.escape(k)}(?![^\W_])" for k in cleaned]
    return re.compile("|".join(parts), re.IGNORECASE)


def _matches_keywords(text: str, keywords: List[str]) -> bool:
    """Returns True if text contains any keyword with Unicode alphanumeric boundary safety."""
    if not text or not keywords:
        return False
    pattern = _compile_keyword_pattern(keywords)
    return bool(pattern and pattern.search(text))


def _parse_xml_safely(xml_bytes: bytes, max_bytes: int = _DEFAULT_MAX_XML_BYTES) -> Optional[ET.Element]:
    """Parses XML with strict size ceiling, defusedxml XXE/entity protection, and <!DOCTYPE/<!ENTITY rejection."""
    if not xml_bytes or not isinstance(xml_bytes, bytes):
        return None
    if len(xml_bytes) > max_bytes:
        return None
    if _XXE_PATTERN.search(xml_bytes):
        print("  [XXE BLOCKED] Rejected XML payload containing <!ENTITY or <!DOCTYPE.")
        return None
    try:
        if _DEFUSED_ET is not None:
            return _DEFUSED_ET.fromstring(xml_bytes)
        return ET.fromstring(xml_bytes)
    except Exception as exc:
        if exc.__class__.__name__ in ("DTDForbidden", "EntitiesForbidden", "ExternalReferenceForbidden"):
            print("  [XXE BLOCKED] Rejected XML payload containing <!ENTITY or <!DOCTYPE.")
        return None


def _local_tag_name(tag: str) -> str:
    """Extracts XML local tag name without namespace prefix."""
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _child_text(elem: ET.Element, names: Tuple[str, ...]) -> str:
    """Returns text of the first matching direct child element (namespace-agnostic)."""
    for child in elem:
        if _local_tag_name(child.tag) in names:
            if child.text and child.text.strip():
                return child.text.strip()
    return ""


def _atom_link(elem: ET.Element) -> str:
    """Extracts link href or text from RSS/Atom entry elements."""
    for child in elem:
        if _local_tag_name(child.tag) == "link":
            href = child.attrib.get("href", "").strip()
            rel = child.attrib.get("rel", "alternate").strip().lower()
            if href and rel in ("", "alternate"):
                return href
            if child.text and child.text.strip():
                return child.text.strip()
    for child in elem:
        if _local_tag_name(child.tag) == "link":
            href = child.attrib.get("href", "").strip()
            if href:
                return href
    return ""


def _parse_feed_xml(
    xml_bytes: bytes,
    source_type: str,
    source_name: str,
    max_xml_bytes: int = _DEFAULT_MAX_XML_BYTES,
) -> List[Dict[str, Any]]:
    """Parses RSS 2.0, RSS 1.0/RDF, or Atom XML into normalized candidate dicts."""
    root = _parse_xml_safely(xml_bytes, max_bytes=max_xml_bytes)
    if root is None:
        return []

    root_name = _local_tag_name(root.tag)
    entries: List[ET.Element] = []
    if root_name == "feed":
        entries = [el for el in root if _local_tag_name(el.tag) == "entry"]
    else:
        for el in root.iter():
            if _local_tag_name(el.tag) == "item":
                entries.append(el)

    candidates: List[Dict[str, Any]] = []
    for entry in entries:
        title = _strip_html(_child_text(entry, ("title",)))
        link = _atom_link(entry)
        raw_pub = _child_text(entry, ("pubdate", "published", "updated", "date"))
        pub_date_clean = _parse_date_clean(raw_pub)
        raw_desc = _child_text(entry, ("encoded", "content", "description", "summary"))
        description = _strip_html(raw_desc)
        if not title or not link:
            continue
        parsed_link = urllib.parse.urlparse(link.strip())
        if parsed_link.scheme.lower() not in ("http", "https") or not parsed_link.netloc:
            continue
        candidates.append(
            {
                "title": title,
                "link": link,
                "pub_date": raw_pub or pub_date_clean,
                "pub_date_clean": pub_date_clean,
                "description": description[:1500],
                "source_type": source_type,
                "source_name": source_name,
            }
        )
    return candidates


def _cfg_str_list(mapping: Dict[str, Any], key: str) -> List[str]:
    """Reads a list of non-empty strings from a JSON config dictionary."""
    raw = mapping.get(key)
    if not isinstance(raw, list):
        return []
    return [str(v).strip() for v in raw if isinstance(v, str) and v.strip()]


def _log_zero_yield(
    feed_name: str,
    source_type: str,
    http_status: Any,
    byte_len: int,
    parsed_count: int,
    filtered_count: int,
    reason: str = "",
) -> None:
    """Emits a clear 0-yield diagnostic log line for observability in CI runs."""
    detail = f" reason={reason}" if reason else ""
    print(
        f"  [ADDITIONAL SOURCE 0-YIELD] {feed_name} ({source_type}): "
        f"http_status={http_status} bytes={byte_len} parsed={parsed_count} "
        f"filtered={filtered_count}{detail}"
    )


def _fetch_single_rss_feed(
    feed: Dict[str, Any],
    *,
    headers: Dict[str, str],
    timeout: Tuple[float, float],
    max_redirects: int,
    max_xml_bytes: int,
    ai_keywords: List[str],
    incident_keywords: List[str],
    status_incident_kw: List[str],
    status_exclude_kw: List[str],
    status_override_kw: List[str],
    cutoff_dt: Optional[datetime],
) -> List[Dict[str, Any]]:
    """
    Fetches, parses, and filters a single RSS/Atom feed with SSRF/XXE/1MB guards
    and 0-yield diagnostic logging.
    """
    feed_url = str(feed.get("url", "")).strip()
    feed_name = str(feed.get("name", feed_url))
    source_type = str(feed.get("source_type", "tech_news_rss"))
    require_ai = bool(feed.get("require_ai_filter", False))
    require_incident = bool(feed.get("require_incident_filter", False))
    require_outage = bool(feed.get("require_outage_filter", False))
    extra_ai_kw = _cfg_str_list(feed, "ai_keywords_extra")
    effective_ai_kw = ai_keywords + extra_ai_kw if extra_ai_kw else ai_keywords

    resp = safe_requests_get(
        feed_url, headers=headers, timeout=timeout, max_redirects=max_redirects
    )
    if resp is None:
        _log_zero_yield(
            feed_name, source_type, http_status=None, byte_len=0,
            parsed_count=0, filtered_count=0, reason="request_failed_or_blocked",
        )
        return []

    http_status = getattr(resp, "status_code", None)
    if http_status != 200:
        if hasattr(resp, "close"):
            try:
                resp.close()
            except Exception:
                pass
        _log_zero_yield(
            feed_name, source_type, http_status=http_status, byte_len=0,
            parsed_count=0, filtered_count=0, reason="non_200_http_status",
        )
        return []

    xml_bytes = _read_bounded_bytes(resp, max_xml_bytes)
    if xml_bytes is None:
        _log_zero_yield(
            feed_name, source_type, http_status=http_status, byte_len=max_xml_bytes + 1,
            parsed_count=0, filtered_count=0, reason="exceeded_max_xml_bytes",
        )
        return []
    byte_len = len(xml_bytes)
    if byte_len == 0:
        _log_zero_yield(
            feed_name, source_type, http_status=http_status, byte_len=0,
            parsed_count=0, filtered_count=0, reason="empty_body",
        )
        return []

    parsed_items = _parse_feed_xml(
        xml_bytes, source_type=source_type, source_name=feed_name, max_xml_bytes=max_xml_bytes
    )
    parsed_count = len(parsed_items)
    if parsed_count == 0:
        _log_zero_yield(
            feed_name, source_type, http_status=http_status, byte_len=byte_len,
            parsed_count=0, filtered_count=0, reason="xml_parse_empty_or_blocked",
        )
        return []

    ai_pattern = _compile_keyword_pattern(effective_ai_kw) if require_ai else None
    incident_pattern = _compile_keyword_pattern(incident_keywords) if require_incident else None
    status_inc_pattern = _compile_keyword_pattern(status_incident_kw) if require_outage else None
    status_exc_pattern = _compile_keyword_pattern(status_exclude_kw) if require_outage else None
    status_ovr_pattern = _compile_keyword_pattern(status_override_kw) if require_outage else None

    kept: List[Dict[str, Any]] = []
    filtered_stale = 0
    filtered_ai = 0
    filtered_incident = 0
    filtered_outage = 0

    for item in parsed_items:
        if cutoff_dt is not None:
            pub_dt = _parse_datetime_utc(str(item.get("pub_date", "")))
            if pub_dt is not None and pub_dt < cutoff_dt:
                filtered_stale += 1
                continue

        combined = f"{item['title']} {item['description']}"
        if require_ai:
            if not (ai_pattern and ai_pattern.search(combined)):
                filtered_ai += 1
                continue

        if require_incident:
            if not (incident_pattern and incident_pattern.search(combined)):
                filtered_incident += 1
                continue

        if require_outage:
            is_excluded = bool(status_exc_pattern and status_exc_pattern.search(combined))
            has_override = bool(status_ovr_pattern and status_ovr_pattern.search(combined))
            if is_excluded and not has_override:
                filtered_outage += 1
                continue
            if not (status_inc_pattern and status_inc_pattern.search(combined)):
                filtered_outage += 1
                continue
            item["pre_scraped_text"] = (
                f"Vendor Status Source: {feed_name}\n"
                f"Incident Title: {item['title']}\n"
                f"Published: {item['pub_date_clean']}\n"
                f"Status Details: {item['description']}"
            )[:4000]

        kept.append(item)

    if not kept:
        filtered_total = filtered_stale + filtered_ai + filtered_incident + filtered_outage
        _log_zero_yield(
            feed_name,
            source_type,
            http_status=http_status,
            byte_len=byte_len,
            parsed_count=parsed_count,
            filtered_count=filtered_total,
            reason=(
                f"all_filtered(stale={filtered_stale},ai={filtered_ai},"
                f"incident={filtered_incident},outage={filtered_outage})"
            ),
        )

    return kept


def fetch_configured_rss_feeds(
    source_type_filter: Optional[str] = None,
    max_items: int = 15,
    days_back: int = 14,
) -> List[Dict[str, Any]]:
    """
    Unified safe RSS/Atom feed harvester driven entirely by config/additional_sources.json.
    Optionally scopes to a single source_type and round-robin interleaves results across feeds.
    """
    cfg = _load_config()
    timeout, max_redirects, max_xml_bytes, user_agent = _get_http_settings(cfg)
    ai_keywords = _cfg_str_list(cfg, "ai_keywords")
    incident_keywords = _cfg_str_list(cfg, "incident_keywords")
    status_cfg = (
        cfg.get("vendor_status_filter", {})
        if isinstance(cfg.get("vendor_status_filter"), dict)
        else {}
    )
    status_incident_kw = _cfg_str_list(status_cfg, "incident_keywords")
    status_exclude_kw = _cfg_str_list(status_cfg, "exclude_keywords")
    status_override_kw = _cfg_str_list(status_cfg, "override_exclude_keywords")

    raw_feeds = cfg.get("feeds")
    feeds = raw_feeds if isinstance(raw_feeds, list) else []

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
    }
    cutoff_dt: Optional[datetime] = (
        datetime.now(timezone.utc) - timedelta(days=int(days_back))
        if days_back and int(days_back) > 0
        else None
    )

    per_feed_results: List[List[Dict[str, Any]]] = []
    for feed in feeds:
        if not isinstance(feed, dict) or not feed.get("url"):
            continue
        feed_source_type = str(feed.get("source_type", "tech_news_rss"))
        if source_type_filter and feed_source_type != source_type_filter:
            continue
        feed_name = str(feed.get("name", feed.get("url")))
        try:
            kept = _fetch_single_rss_feed(
                feed,
                headers=headers,
                timeout=timeout,
                max_redirects=max_redirects,
                max_xml_bytes=max_xml_bytes,
                ai_keywords=ai_keywords,
                incident_keywords=incident_keywords,
                status_incident_kw=status_incident_kw,
                status_exclude_kw=status_exclude_kw,
                status_override_kw=status_override_kw,
                cutoff_dt=cutoff_dt,
            )
            if kept:
                per_feed_results.append(kept)
        except Exception as exc:
            print(f"  [WARN] Feed '{feed_name}' ({feed_source_type}) isolated failure: {exc}")

    limit = max(0, int(max_items))
    selected: List[Dict[str, Any]] = []
    seen_urls = set()
    seen_titles = set()
    idx = 0
    while len(selected) < limit:
        added = False
        for feed_list in per_feed_results:
            if idx < len(feed_list):
                cand = feed_list[idx]
                added = True
                norm_url = _normalize_url(cand.get("link", ""))
                norm_title = cand.get("title", "").strip().lower()
                if (not norm_url or norm_url not in seen_urls) and norm_title not in seen_titles:
                    if norm_url:
                        seen_urls.add(norm_url)
                    seen_titles.add(norm_title)
                    selected.append(cand)
                    if len(selected) >= limit:
                        break
        if not added:
            break
        idx += 1
    return selected


def fetch_all_additional_sources(
    max_per_source: int = 15, days_back: int = 14
) -> List[Dict[str, Any]]:
    """
    Runs all configured Option B RSS/Atom source groups with per-group & per-feed
    exception isolation and deduplicates candidates by normalized URL and lowercased title.
    """
    cfg = _load_config()
    raw_feeds = cfg.get("feeds")
    feeds = raw_feeds if isinstance(raw_feeds, list) else []

    # Preserve configured source_type ordering without hardcoding feed lists
    source_types: List[str] = []
    for feed in feeds:
        if isinstance(feed, dict) and feed.get("url"):
            st = str(feed.get("source_type", "tech_news_rss"))
            if st not in source_types:
                source_types.append(st)

    all_candidates: List[Dict[str, Any]] = []
    seen_urls = set()
    seen_titles = set()

    for source_type in source_types:
        try:
            items = fetch_configured_rss_feeds(
                source_type_filter=source_type,
                max_items=max_per_source,
                days_back=days_back,
            ) or []
            added = 0
            for cand in items:
                if not isinstance(cand, dict):
                    continue
                link = str(cand.get("link", "")).strip()
                title = str(cand.get("title", "")).strip()
                if not link or not title:
                    continue
                norm_url = _normalize_url(link)
                norm_title = title.lower()
                if (norm_url and norm_url in seen_urls) or norm_title in seen_titles:
                    continue
                if norm_url:
                    seen_urls.add(norm_url)
                seen_titles.add(norm_title)
                all_candidates.append(cand)
                added += 1
            print(f"  [ADDITIONAL SOURCE] {source_type}: collected {added} unique candidate(s).")
        except Exception as exc:
            print(f"  [WARN] Additional source group '{source_type}' isolated failure: {exc}")

    return all_candidates
