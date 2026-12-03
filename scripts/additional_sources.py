"""
Additional Structured AI Incident Harvesters for Global AI Incident Monitor (AIIM).

Harvesters:
  1. NIST NVD REST API v2.0 critical/high AI & agent CVEs (source_type="nist_nvd")
  2. MITRE ATLAS official AI security case studies (source_type="mitre_atlas")
  3. Oh My AI incident RSS/Atom feed (source_type="ohmyai_feed")
  4. Curated security RSS feeds & official AI vendor status feeds
     (source_type="security_rss" and source_type="vendor_status")
  5. GitHub Security Advisories critical/high AI advisories (source_type="github_advisories")

Security invariants:
  - All outbound HTTP URLs and redirect hops are validated with fail-closed SSRF protection.
  - Bounded connect/read timeouts (<= 8s) and strict response byte caps.
  - All RSS/Atom XML parsing enforces a 1MB cap and rejects <!ENTITY / <!DOCTYPE (XXE guard).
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
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

_CONFIG_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "config", "additional_sources.json")
)

_DEFAULT_MAX_XML_BYTES = 1048576  # 1 MB strict cap for XML feeds
_DEFAULT_MAX_JSON_YAML_BYTES = 10485760  # 10 MB cap for JSON/YAML payloads
_DEFAULT_TIMEOUT = (4.0, 8.0)
_DEFAULT_MAX_REDIRECTS = 2
_DEFAULT_USER_AGENT = "AIIM-IncidentMonitor/1.0 (+https://github.com/aiim)"

_DEFAULT_AI_KEYWORDS = [
    "ai",
    "artificial intelligence",
    "llm",
    "large language model",
    "generative ai",
    "genai",
    "machine learning",
    "deep learning",
    "ai agent",
    "autonomous agent",
    "mcp",
    "model context protocol",
    "langchain",
    "langgraph",
    "llamaindex",
    "autogen",
    "crewai",
    "ollama",
    "vllm",
    "litellm",
    "huggingface",
    "hugging face",
    "openai",
    "chatgpt",
    "anthropic",
    "claude",
    "gemini",
    "mistral",
    "deepseek",
    "qwen",
    "pytorch",
    "tensorflow",
    "comfyui",
    "openwebui",
    "open-webui",
    "dify",
    "flowise",
    "gradio",
    "prompt injection",
    "jailbreak",
    "deepfake",
]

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
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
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


def _get_http_settings(cfg: Dict[str, Any]) -> Tuple[Tuple[float, float], int, int, int, str]:
    """Extracts bounded HTTP settings from config."""
    http_cfg = cfg.get("http", {}) if isinstance(cfg.get("http"), dict) else {}
    connect_to = min(8.0, max(0.5, float(http_cfg.get("timeout_connect_sec", _DEFAULT_TIMEOUT[0]))))
    read_to = min(8.0, max(0.5, float(http_cfg.get("timeout_read_sec", _DEFAULT_TIMEOUT[1]))))
    max_redirects = max(0, min(5, int(http_cfg.get("max_redirects", _DEFAULT_MAX_REDIRECTS))))
    max_xml_bytes = min(_DEFAULT_MAX_XML_BYTES, int(http_cfg.get("max_xml_bytes", _DEFAULT_MAX_XML_BYTES)))
    max_json_bytes = max(65536, int(http_cfg.get("max_json_yaml_bytes", _DEFAULT_MAX_JSON_YAML_BYTES)))
    user_agent = str(http_cfg.get("user_agent", _DEFAULT_USER_AGENT))
    return (connect_to, read_to), max_redirects, max_xml_bytes, max_json_bytes, user_agent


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
                if next_host != cur_host or (cur_scheme == "https" and next_scheme == "http"):
                    sensitive = {"authorization", "apikey", "cookie"}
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


def _strip_html(raw_text: str) -> str:
    """Converts HTML snippets to clean single-spaced plain text."""
    if not raw_text:
        return ""
    if "<" in raw_text and ">" in raw_text:
        try:
            soup = BeautifulSoup(raw_text, "html.parser")
            text = soup.get_text(" ", strip=True)
            return re.sub(r"\s+", " ", text).strip()
        except Exception:
            pass
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", raw_text)).strip()


def _parse_date_clean(raw_date: str) -> str:
    """Normalizes RSS/ISO/partial dates into YYYY-MM-DD, defaulting to today UTC."""
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not raw_date or not isinstance(raw_date, str):
        return today_str
    text = raw_date.strip()
    if not text:
        return today_str

    # ISO-8601 (e.g., 2026-12-03T10:15:00Z or 2026-12-03)
    iso_match = re.match(r"^(\d{4})-(\d{2})-(\d{2})", text)
    if iso_match:
        try:
            dt = datetime(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass

    # Partial YYYY-MM or YYYY (e.g., MITRE ATLAS incident-date)
    ym_match = re.match(r"^(\d{4})-(\d{2})$", text)
    if ym_match:
        try:
            dt = datetime(int(ym_match.group(1)), int(ym_match.group(2)), 1)
            return dt.strftime("%Y-%m-%d")
        except ValueError:
            pass
    if re.match(r"^\d{4}$", text):
        return f"{text}-01-01"

    # RFC 2822 / RSS pubDate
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
    """Compiles a boundary-safe case-insensitive regex matching any configured keyword."""
    cleaned = [k.strip() for k in keywords if isinstance(k, str) and k.strip()]
    if not cleaned:
        return None
    parts = [rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])" for k in cleaned]
    return re.compile("|".join(parts), re.IGNORECASE)


def _matches_keywords(text: str, keywords: List[str]) -> bool:
    """Returns True if text contains any keyword with alphanumeric boundary safety."""
    if not text or not keywords:
        return False
    pattern = _compile_keyword_pattern(keywords)
    return bool(pattern and pattern.search(text))


def _parse_xml_safely(xml_bytes: bytes, max_bytes: int = _DEFAULT_MAX_XML_BYTES) -> Optional[ET.Element]:
    """Parses XML with strict size ceiling and XXE (<!ENTITY / <!DOCTYPE) rejection."""
    if not xml_bytes or not isinstance(xml_bytes, bytes):
        return None
    if len(xml_bytes) > max_bytes:
        return None
    if _XXE_PATTERN.search(xml_bytes):
        print("  [XXE BLOCKED] Rejected XML payload containing <!ENTITY or <!DOCTYPE.")
        return None
    try:
        return ET.fromstring(xml_bytes)
    except ET.ParseError:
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


# ==============================================================================
# PURE-PYTHON SAFE YAML SUBSET PARSER (NO PyYAML / NO yaml.load)
# ==============================================================================

def _strip_yaml_comment(line: str) -> str:
    """Removes unquoted trailing YAML comments."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    return line.rstrip()


def _split_yaml_key_value(content: str) -> Optional[Tuple[str, str]]:
    """Splits 'key: value' at the first unquoted colon separator."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(content):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1].isspace():
                key = content[:idx].strip()
                val = content[idx + 1 :].strip()
                if (key.startswith('"') and key.endswith('"')) or (
                    key.startswith("'") and key.endswith("'")
                ):
                    key = key[1:-1]
                return key, val
    return None


def _split_inline_items(inner: str) -> List[str]:
    """Splits comma-separated inline YAML collection items respecting quotes."""
    items: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    depth = 0
    for ch in inner:
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                item = "".join(buf).strip()
                if item:
                    items.append(item)
                buf = []
                continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _unescape_double_quoted(inner: str) -> str:
    """Unescapes standard YAML double-quoted escape sequences in a single pass."""
    escape_map = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "/": "/", " ": " "}
    return re.sub(r"\\(.)", lambda m: escape_map.get(m.group(1), m.group(1)), inner)


def _find_closing_quote(text: str, quote_char: str, start_idx: int = 0) -> int:
    """Finds index of closing single/double quote in YAML text, or -1 if unclosed."""
    i = start_idx
    n = len(text)
    if quote_char == "'":
        while i < n:
            if text[i] == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                return i
            i += 1
        return -1

    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i
        i += 1
    return -1


def _has_trailing_escape(text: str) -> bool:
    """Returns True if text ends with an odd number of backslashes."""
    count = 0
    for ch in reversed(text):
        if ch == "\\":
            count += 1
        else:
            break
    return count % 2 == 1


def _fold_yaml_fragments(fragments: List[Tuple[int, str]], join_no_space_flags: Optional[List[bool]] = None) -> str:
    """Folds YAML continuation lines (space for adjacent lines, newline for blank lines)."""
    if not fragments:
        return ""
    out: List[str] = [fragments[0][1]]
    for idx in range(1, len(fragments)):
        blanks, piece = fragments[idx]
        no_space = bool(join_no_space_flags and join_no_space_flags[idx - 1])
        if blanks > 0:
            out.append("\n" * blanks + piece)
        elif no_space:
            out.append(piece)
        elif out[-1] and piece:
            out.append(" " + piece)
        else:
            out.append(piece)
    return "".join(out).strip()


def _consume_wrapped_scalar(
    raw_lines: List[str], next_idx: int, key_indent: int, val_str: str
) -> Tuple[Any, int]:
    """Parses single-line or multi-line wrapped quoted, flow, or plain YAML scalars."""
    s = val_str.strip()
    if not s:
        return "", next_idx

    if s[0] in ("'", '"'):
        q = s[0]
        close_pos = _find_closing_quote(s, q, start_idx=1)
        if close_pos != -1:
            return _parse_yaml_scalar(s[: close_pos + 1]), next_idx

        first_body = s[1:]
        no_space_flags: List[bool] = []
        if q == '"' and _has_trailing_escape(first_body):
            first_body = first_body[:-1]
            pending_no_space = True
        else:
            first_body = first_body.rstrip()
            pending_no_space = False

        fragments: List[Tuple[int, str]] = [(0, first_body)]
        cur = next_idx
        blank_run = 0
        while cur < len(raw_lines):
            raw = raw_lines[cur]
            if not raw.strip():
                blank_run += 1
                cur += 1
                continue
            cont = raw.lstrip(" ")
            close_pos = _find_closing_quote(cont, q, start_idx=0)
            if close_pos != -1:
                piece = cont[:close_pos].rstrip()
                no_space_flags.append(pending_no_space)
                fragments.append((blank_run, piece))
                cur += 1
                break
            no_space_flags.append(pending_no_space)
            if q == '"' and _has_trailing_escape(cont.rstrip()):
                piece = cont.rstrip()[:-1]
                pending_no_space = True
            else:
                piece = cont.rstrip()
                pending_no_space = False
            fragments.append((blank_run, piece))
            blank_run = 0
            cur += 1

        folded = _fold_yaml_fragments(fragments, no_space_flags)
        if q == '"':
            return _unescape_double_quoted(folded), cur
        return folded.replace("''", "'"), cur

    if s[0] in ("[", "{"):
        buf = [s]
        cur = next_idx
        while cur < len(raw_lines):
            joined = " ".join(buf)
            depth = 0
            in_sq = False
            in_dq = False
            esc = False
            for ch in joined:
                if esc:
                    esc = False
                    continue
                if ch == "\\" and in_dq:
                    esc = True
                    continue
                if ch == "'" and not in_dq:
                    in_sq = not in_sq
                elif ch == '"' and not in_sq:
                    in_dq = not in_dq
                elif not in_sq and not in_dq:
                    if ch in "[{":
                        depth += 1
                    elif ch in "]}":
                        depth -= 1
            if depth <= 0 and not in_sq and not in_dq:
                return _parse_yaml_scalar(joined), cur
            cleaned = _strip_yaml_comment(raw_lines[cur]).strip()
            if cleaned:
                buf.append(cleaned)
            cur += 1
        return _parse_yaml_scalar(" ".join(buf)), cur

    # Plain (unquoted) scalar, possibly wrapped across deeper-indented continuation lines
    fragments = [(0, s)]
    cur = next_idx
    blank_run = 0
    while cur < len(raw_lines):
        raw = raw_lines[cur]
        cleaned = _strip_yaml_comment(raw)
        stripped = cleaned.strip()
        if not stripped:
            if raw.strip().startswith("#"):
                break
            blank_run += 1
            cur += 1
            continue
        if stripped in ("---", "..."):
            break
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        if indent <= key_indent or stripped == "-" or stripped.startswith("- "):
            break
        fragments.append((blank_run, stripped))
        blank_run = 0
        cur += 1

    if len(fragments) == 1:
        return _parse_yaml_scalar(s), next_idx
    return _fold_yaml_fragments(fragments), cur


def _parse_yaml_scalar(val: str) -> Any:
    """Converts a YAML scalar or inline collection into Python primitives."""
    s = val.strip()
    if not s:
        return ""
    if (s.startswith('"') and s.endswith('"') and len(s) >= 2) or (
        s.startswith("'") and s.endswith("'") and len(s) >= 2
    ):
        inner = s[1:-1]
        if s.startswith('"'):
            return _unescape_double_quoted(inner)
        return inner.replace("''", "'")

    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_parse_yaml_scalar(part) for part in _split_inline_items(inner)] if inner else []

    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        result: Dict[str, Any] = {}
        for part in _split_inline_items(inner):
            kv = _split_yaml_key_value(part)
            if kv:
                result[kv[0]] = _parse_yaml_scalar(kv[1])
        return result

    lower = s.lower()
    if lower in ("null", "~"):
        return None
    if lower == "true":
        return True
    if lower == "false":
        return False
    if re.match(r"^-?\d+$", s):
        try:
            return int(s)
        except ValueError:
            return s
    if re.match(r"^-?\d+\.\d+$", s):
        try:
            return float(s)
        except ValueError:
            return s
    return s


def _consume_block_scalar(
    raw_lines: List[str], start_idx: int, parent_indent: int, style: str
) -> Tuple[str, int]:
    """Consumes YAML '|' or '>' multiline block scalar lines."""
    collected: List[str] = []
    block_indent: Optional[int] = None
    idx = start_idx

    while idx < len(raw_lines):
        raw = raw_lines[idx]
        stripped = raw.strip()
        if not stripped:
            collected.append("")
            idx += 1
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent <= parent_indent:
            break
        if block_indent is None:
            block_indent = indent
        collected.append(raw[min(block_indent, len(raw)) :])
        idx += 1

    while collected and collected[-1] == "":
        collected.pop()

    if style.startswith(">"):
        paragraphs: List[str] = []
        current: List[str] = []
        for line in collected:
            if line == "":
                if current:
                    paragraphs.append(" ".join(current))
                    current = []
            else:
                current.append(line.strip())
        if current:
            paragraphs.append(" ".join(current))
        return "\n\n".join(paragraphs).strip(), idx

    return "\n".join(collected).strip(), idx


def _next_significant_line(raw_lines: List[str], idx: int) -> Optional[Tuple[int, int, str]]:
    """Finds the next non-blank, non-comment, non-marker YAML line."""
    while idx < len(raw_lines):
        cleaned = _strip_yaml_comment(raw_lines[idx])
        stripped = cleaned.strip()
        if stripped and stripped not in ("---", "..."):
            indent = len(cleaned) - len(cleaned.lstrip(" "))
            return idx, indent, stripped
        idx += 1
    return None


def _parse_yaml_block(raw_lines: List[str], idx: int, expected_indent: int) -> Tuple[Any, int]:
    """Recursively parses indentation-based YAML lists and mappings safely."""
    nxt = _next_significant_line(raw_lines, idx)
    if nxt is None:
        return None, len(raw_lines)
    _, first_indent, first_content = nxt
    if first_indent < expected_indent:
        return None, idx

    if first_content == "-" or first_content.startswith("- "):
        items: List[Any] = []
        cur_idx = idx
        while True:
            nxt = _next_significant_line(raw_lines, cur_idx)
            if nxt is None:
                break
            line_idx, indent, content = nxt
            if indent != first_indent or not (content == "-" or content.startswith("- ")):
                break

            rest = content[1:].strip()
            cur_idx = line_idx + 1
            if not rest:
                val, cur_idx = _parse_yaml_block(raw_lines, cur_idx, first_indent + 1)
                items.append(val)
                continue

            kv = _split_yaml_key_value(rest)
            if kv is not None:
                item_dict: Dict[str, Any] = {}
                key, val_str = kv
                item_key_indent = first_indent + 2
                if val_str in ("|", "|-", "|+", ">", ">-", ">+"):
                    block_text, cur_idx = _consume_block_scalar(raw_lines, cur_idx, first_indent, val_str)
                    item_dict[key] = block_text
                elif not val_str:
                    peek = _next_significant_line(raw_lines, cur_idx)
                    if peek and (
                        peek[1] > item_key_indent
                        or (peek[1] == item_key_indent and (peek[2] == "-" or peek[2].startswith("- ")))
                    ):
                        nested, cur_idx = _parse_yaml_block(raw_lines, cur_idx, peek[1])
                        item_dict[key] = nested
                    else:
                        item_dict[key] = ""
                else:
                    parsed_val, cur_idx = _consume_wrapped_scalar(
                        raw_lines, cur_idx, item_key_indent, val_str
                    )
                    item_dict[key] = parsed_val

                # Consume remaining keys of this sequence mapping at indent > first_indent
                peek = _next_significant_line(raw_lines, cur_idx)
                if peek and peek[1] > first_indent and not (peek[2] == "-" or peek[2].startswith("- ")):
                    extra_map, cur_idx = _parse_yaml_block(raw_lines, cur_idx, peek[1])
                    if isinstance(extra_map, dict):
                        item_dict.update(extra_map)
                items.append(item_dict)
            else:
                parsed_item, cur_idx = _consume_wrapped_scalar(raw_lines, cur_idx, first_indent, rest)
                items.append(parsed_item)
        return items, cur_idx

    mapping: Dict[str, Any] = {}
    cur_idx = idx
    while True:
        nxt = _next_significant_line(raw_lines, cur_idx)
        if nxt is None:
            break
        line_idx, indent, content = nxt
        if indent != first_indent or content == "-" or content.startswith("- "):
            break

        kv = _split_yaml_key_value(content)
        if kv is None:
            cur_idx = line_idx + 1
            continue

        key, val_str = kv
        cur_idx = line_idx + 1
        if val_str in ("|", "|-", "|+", ">", ">-", ">+"):
            block_text, cur_idx = _consume_block_scalar(raw_lines, cur_idx, first_indent, val_str)
            mapping[key] = block_text
        elif not val_str:
            peek = _next_significant_line(raw_lines, cur_idx)
            if peek and (
                peek[1] > first_indent
                or (peek[1] == first_indent and (peek[2] == "-" or peek[2].startswith("- ")))
            ):
                nested, cur_idx = _parse_yaml_block(raw_lines, cur_idx, peek[1])
                mapping[key] = nested
            else:
                mapping[key] = ""
        else:
            parsed_val, cur_idx = _consume_wrapped_scalar(raw_lines, cur_idx, first_indent, val_str)
            mapping[key] = parsed_val
    return mapping, cur_idx


def _parse_simple_yaml(text: str) -> Any:
    """Parses JSON or a safe YAML subset without PyYAML or code execution."""
    stripped = (text or "").lstrip()
    if not stripped:
        return None
    if stripped[0] in ("{", "["):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass
    raw_lines = [ln.rstrip("\r") for ln in text.splitlines()]
    parsed, _ = _parse_yaml_block(raw_lines, 0, 0)
    return parsed


# ==============================================================================
# HARVESTER 1: NIST NVD CRITICAL/HIGH AI CVEs
# ==============================================================================

def _extract_nvd_cvss(metrics: Dict[str, Any]) -> Tuple[float, str]:
    """Extracts highest CVSS baseScore and severity from NVD metrics object."""
    best_score = 0.0
    best_sev = ""
    for key in ("cvssMetricV40", "cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
        metric_list = metrics.get(key)
        if not isinstance(metric_list, list):
            continue
        for entry in metric_list:
            if not isinstance(entry, dict):
                continue
            cvss_data = entry.get("cvssData", {}) if isinstance(entry.get("cvssData"), dict) else {}
            score_raw = cvss_data.get("baseScore")
            if score_raw is None:
                continue
            try:
                score = float(score_raw)
            except (TypeError, ValueError):
                continue
            sev = str(cvss_data.get("baseSeverity") or entry.get("baseSeverity") or "").upper()
            if score > best_score:
                best_score = score
                best_sev = sev
    return best_score, best_sev


def _extract_nvd_products(cve: Dict[str, Any]) -> List[str]:
    """Extracts unique vendor:product labels from NVD CPE configurations."""
    products: List[str] = []
    seen = set()
    for cfg in cve.get("configurations") or []:
        if not isinstance(cfg, dict):
            continue
        for node in cfg.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            for match in node.get("cpeMatch") or []:
                if not isinstance(match, dict):
                    continue
                criteria = str(match.get("criteria", ""))
                parts = criteria.split(":")
                if len(parts) >= 5 and parts[0] == "cpe":
                    label = f"{parts[3]}:{parts[4]}".replace("_", " ").strip(":")
                    if label and label not in seen:
                        seen.add(label)
                        products.append(label)
                        if len(products) >= 10:
                            return products
    return products


def fetch_nist_nvd_ai_cves(max_items: int = 15, days_back: int = 14) -> List[Dict[str, Any]]:
    """
    Queries NIST NVD REST API v2.0 for recent high/critical CVEs (>= 7.5, preferring >= 9.0)
    matching AI/LLM/agent/MCP keywords from config/additional_sources.json.
    """
    cfg = _load_config()
    timeout, max_redirects, _, max_json_bytes, user_agent = _get_http_settings(cfg)
    nvd_cfg = cfg.get("nist_nvd", {}) if isinstance(cfg.get("nist_nvd"), dict) else {}
    ai_keywords = cfg.get("ai_keywords") or _DEFAULT_AI_KEYWORDS

    api_url = str(nvd_cfg.get("api_url", "https://services.nvd.nist.gov/rest/json/cves/2.0"))
    detail_base = str(nvd_cfg.get("detail_base_url", "https://nvd.nist.gov/vuln/detail/"))
    source_type = str(nvd_cfg.get("source_type", "nist_nvd"))
    source_name = str(nvd_cfg.get("source_name", "NIST NVD"))
    min_cvss = float(nvd_cfg.get("min_cvss_score", 7.5))
    preferred_cvss = float(nvd_cfg.get("preferred_cvss_score", 9.0))
    results_per_page = max(1, int(nvd_cfg.get("results_per_page", 200)))
    max_pages = max(1, int(nvd_cfg.get("max_pages", 3)))

    clamped_days = max(1, min(int(days_back), 120))
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=clamped_days)

    base_params = {
        "pubStartDate": start_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "pubEndDate": end_dt.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "resultsPerPage": results_per_page,
    }
    headers = {"User-Agent": user_agent, "Accept": "application/json"}
    nvd_api_key = os.environ.get("NVD_API_KEY", "").strip()
    if nvd_api_key:
        headers["apiKey"] = nvd_api_key

    def _fetch_nvd_page(start_index: int) -> Optional[Dict[str, Any]]:
        page_params = dict(base_params)
        page_params["startIndex"] = start_index
        resp = safe_requests_get(
            api_url,
            headers=headers,
            params=page_params,
            timeout=timeout,
            max_redirects=max_redirects,
        )
        if resp is None or getattr(resp, "status_code", None) != 200:
            return None
        raw_bytes = _read_bounded_bytes(resp, max_json_bytes)
        if not raw_bytes:
            return None
        try:
            data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    first_payload = _fetch_nvd_page(0)
    if not first_payload:
        return []

    first_vulns = (
        first_payload.get("vulnerabilities")
        if isinstance(first_payload.get("vulnerabilities"), list)
        else []
    )
    total_results = int(first_payload.get("totalResults") or len(first_vulns))

    # NVD returns CVEs oldest-first; fetch tail pages backwards so newest CVEs are scanned first
    all_vulns: List[Dict[str, Any]] = []
    if total_results > results_per_page and total_results > len(first_vulns):
        tail_starts: List[int] = []
        cur_start = max(results_per_page, total_results - results_per_page)
        while len(tail_starts) < max_pages and cur_start >= results_per_page:
            tail_starts.append(cur_start)
            if cur_start == results_per_page:
                break
            cur_start = max(results_per_page, cur_start - results_per_page)
        for s_idx in tail_starts:
            tail_payload = _fetch_nvd_page(s_idx)
            if tail_payload and isinstance(tail_payload.get("vulnerabilities"), list):
                all_vulns.extend(tail_payload["vulnerabilities"])
    all_vulns.extend(first_vulns)

    if not all_vulns:
        return []

    seen_cves = set()
    scored_candidates: List[Tuple[int, float, str, Dict[str, Any]]] = []
    for item in all_vulns:
        cve = item.get("cve") if isinstance(item, dict) else None
        if not isinstance(cve, dict):
            continue
        cve_id = str(cve.get("id", "")).strip()
        if not cve_id or cve_id in seen_cves:
            continue
        seen_cves.add(cve_id)

        metrics = cve.get("metrics") if isinstance(cve.get("metrics"), dict) else {}
        score, severity = _extract_nvd_cvss(metrics)
        if score < min_cvss:
            continue

        descriptions = cve.get("descriptions") if isinstance(cve.get("descriptions"), list) else []
        en_desc = ""
        for d in descriptions:
            if isinstance(d, dict) and d.get("lang") == "en" and d.get("value"):
                en_desc = str(d["value"]).strip()
                break
        if not en_desc and descriptions and isinstance(descriptions[0], dict):
            en_desc = str(descriptions[0].get("value", "")).strip()

        products = _extract_nvd_products(cve)
        ref_urls = [
            str(r.get("url", "")).strip()
            for r in (cve.get("references") or [])
            if isinstance(r, dict) and r.get("url")
        ]
        searchable = " ".join([cve_id, en_desc, " ".join(products), " ".join(ref_urls[:5])])
        if not _matches_keywords(searchable, ai_keywords):
            continue

        pub_raw = str(cve.get("published", "")).strip()
        pub_clean = _parse_date_clean(pub_raw)
        short_desc = en_desc[:140].rstrip() + ("..." if len(en_desc) > 140 else "")
        sev_label = severity or ("CRITICAL" if score >= 9.0 else "HIGH")
        products_str = ", ".join(products) if products else "Not specified in CPE metadata"
        refs_str = ", ".join(ref_urls[:3])

        pre_scraped = (
            f"CVE ID: {cve_id}\n"
            f"CVSS Score: {score:.1f} ({sev_label})\n"
            f"Published: {pub_clean}\n"
            f"Affected Products: {products_str}\n"
            f"Description: {en_desc}"
        )
        if refs_str:
            pre_scraped += f"\nReferences: {refs_str}"

        cand = {
            "title": f"{cve_id} (CVSS {score:.1f} {sev_label}): {short_desc}",
            "link": f"{detail_base}{cve_id}",
            "pub_date": pub_raw or pub_clean,
            "pub_date_clean": pub_clean,
            "description": en_desc[:1500],
            "source_type": source_type,
            "source_name": source_name,
            "pre_scraped_text": pre_scraped[:4000],
        }
        is_preferred = 1 if score >= preferred_cvss else 0
        scored_candidates.append((is_preferred, score, pub_clean, cand))

    scored_candidates.sort(key=lambda row: (row[0], row[1], row[2]), reverse=True)
    return [row[3] for row in scored_candidates[: max(0, int(max_items))]]


# ==============================================================================
# HARVESTER 2: MITRE ATLAS CASE STUDIES
# ==============================================================================

def fetch_mitre_atlas_cases(max_items: int = 15) -> List[Dict[str, Any]]:
    """
    Fetches official MITRE ATLAS case studies YAML/JSON without PyYAML
    and returns candidate dicts with source_type="mitre_atlas".
    """
    cfg = _load_config()
    timeout, max_redirects, _, max_bytes, user_agent = _get_http_settings(cfg)
    atlas_cfg = cfg.get("mitre_atlas", {}) if isinstance(cfg.get("mitre_atlas"), dict) else {}

    primary_url = str(
        atlas_cfg.get(
            "url",
            "https://raw.githubusercontent.com/mitre-atlas/atlas-data/main/dist/ATLAS-latest.yaml",
        )
    )
    fallback_urls = [str(u) for u in (atlas_cfg.get("fallback_urls") or []) if u]
    study_base = str(atlas_cfg.get("study_base_url", "https://atlas.mitre.org/studies/"))
    source_type = str(atlas_cfg.get("source_type", "mitre_atlas"))
    source_name = str(atlas_cfg.get("source_name", "MITRE ATLAS"))

    def _is_pointer_target(text: str) -> bool:
        stripped = text.strip()
        if not stripped or "\n" in stripped or len(stripped) > 260:
            return False
        if any(ch.isspace() for ch in stripped) or ":" in stripped:
            return False
        if stripped[0] in ("{", "[", "-", "#"):
            return False
        return stripped.lower().endswith((".yaml", ".yml", ".json"))

    headers = {"User-Agent": user_agent}
    parsed_data: Any = None
    for candidate_url in [primary_url] + fallback_urls:
        cur_url = candidate_url
        decoded_text = ""
        for _ in range(3):
            resp = safe_requests_get(
                cur_url, headers=headers, timeout=timeout, max_redirects=max_redirects
            )
            if resp is None or getattr(resp, "status_code", None) != 200:
                decoded_text = ""
                break
            raw_bytes = _read_bounded_bytes(resp, max_bytes)
            if not raw_bytes:
                decoded_text = ""
                break
            decoded_text = raw_bytes.decode("utf-8", errors="replace")
            if _is_pointer_target(decoded_text):
                cur_url = urllib.parse.urljoin(cur_url, decoded_text.strip())
                continue
            break
        if not decoded_text or _is_pointer_target(decoded_text):
            continue
        parsed_data = _parse_simple_yaml(decoded_text)
        if parsed_data:
            break

    if isinstance(parsed_data, dict):
        for key in ("case-studies", "case_studies", "cases", "data"):
            val = parsed_data.get(key)
            if isinstance(val, list):
                parsed_data = val
                break
            if isinstance(val, dict):
                unwrapped: List[Dict[str, Any]] = []
                for cs_key, cs_val in val.items():
                    if isinstance(cs_val, dict):
                        item = dict(cs_val)
                        item.setdefault("id", str(cs_key))
                        unwrapped.append(item)
                parsed_data = unwrapped
                break

    if not isinstance(parsed_data, list):
        return []

    sortable: List[Tuple[str, str, Dict[str, Any]]] = []
    for entry in parsed_data:
        if not isinstance(entry, dict):
            continue
        case_id = str(entry.get("id", "")).strip()
        name = str(entry.get("name") or entry.get("title") or "").strip()
        summary = str(entry.get("summary") or entry.get("description") or "").strip()
        if not name and not summary:
            continue

        raw_date = str(entry.get("incident-date") or entry.get("date") or "").strip()
        pub_clean = _parse_date_clean(raw_date)
        target = str(entry.get("target", "")).strip()
        actor = str(entry.get("actor", "")).strip()
        reporter = str(entry.get("reporter", "")).strip()
        case_type = str(entry.get("case-study-type", "")).strip()

        proc_lines: List[str] = []
        for step in entry.get("procedure") or []:
            if isinstance(step, dict):
                tactic = str(step.get("tactic", "")).strip()
                tech = str(step.get("technique", "")).strip()
                desc = str(step.get("description", "")).strip()
                label = " / ".join(p for p in (tactic, tech) if p)
                if label or desc:
                    proc_lines.append(f"- {label}: {desc}".strip(": "))

        ref_urls: List[str] = []
        for ref in entry.get("references") or []:
            if isinstance(ref, dict) and ref.get("url"):
                ref_urls.append(str(ref["url"]).strip())
            elif isinstance(ref, str) and ref.startswith("http"):
                ref_urls.append(ref.strip())

        link = f"{study_base}{case_id}" if case_id else (ref_urls[0] if ref_urls else primary_url)
        title = f"[MITRE ATLAS {case_id}] {name}".strip() if case_id else f"[MITRE ATLAS] {name}".strip()

        details_parts = [
            f"MITRE ATLAS Case Study: {case_id or name}",
            f"Title: {name}",
            f"Incident Date: {pub_clean}",
        ]
        if case_type:
            details_parts.append(f"Case Type: {case_type}")
        if target:
            details_parts.append(f"Target: {target}")
        if actor:
            details_parts.append(f"Actor: {actor}")
        if reporter:
            details_parts.append(f"Reporter: {reporter}")
        if summary:
            details_parts.append(f"Summary: {summary}")
        if proc_lines:
            details_parts.append("Procedure:\n" + "\n".join(proc_lines[:8]))
        if ref_urls:
            details_parts.append("References: " + ", ".join(ref_urls[:3]))

        cand = {
            "title": title,
            "link": link,
            "pub_date": raw_date or pub_clean,
            "pub_date_clean": pub_clean,
            "description": (summary or name)[:1500],
            "source_type": source_type,
            "source_name": source_name,
            "pre_scraped_text": "\n".join(details_parts)[:4000],
        }
        sortable.append((pub_clean, case_id, cand))

    sortable.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [row[2] for row in sortable[: max(0, int(max_items))]]


# ==============================================================================
# HARVESTER 3: OH MY AI FEED
# ==============================================================================

def fetch_ohmyai_feed(max_items: int = 15) -> List[Dict[str, Any]]:
    """
    Fetches https://ohmyai.ai/feed.xml with SSRF protection, 1MB cap, and XXE guard.
    """
    cfg = _load_config()
    timeout, max_redirects, max_xml_bytes, _, user_agent = _get_http_settings(cfg)
    ohmyai_cfg = cfg.get("ohmyai_feed", {}) if isinstance(cfg.get("ohmyai_feed"), dict) else {}

    feed_url = str(ohmyai_cfg.get("url", "https://ohmyai.ai/feed.xml"))
    source_type = str(ohmyai_cfg.get("source_type", "ohmyai_feed"))
    source_name = str(ohmyai_cfg.get("source_name", "Oh My AI"))

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
    }
    resp = safe_requests_get(feed_url, headers=headers, timeout=timeout, max_redirects=max_redirects)
    if resp is None or getattr(resp, "status_code", None) != 200:
        return []

    xml_bytes = _read_bounded_bytes(resp, max_xml_bytes)
    if not xml_bytes:
        return []

    items = _parse_feed_xml(
        xml_bytes, source_type=source_type, source_name=source_name, max_xml_bytes=max_xml_bytes
    )
    return items[: max(0, int(max_items))]


# ==============================================================================
# HARVESTER 4: CURATED SECURITY RSS & VENDOR STATUS FEEDS
# ==============================================================================

def fetch_security_rss_feeds(max_items: int = 20) -> List[Dict[str, Any]]:
    """
    Fetches curated security RSS feeds (pre-filtered for AI relevance) and official
    AI vendor status feeds (filtered for outages/degraded/elevated error incidents).
    """
    cfg = _load_config()
    timeout, max_redirects, max_xml_bytes, _, user_agent = _get_http_settings(cfg)
    ai_keywords = cfg.get("ai_keywords") or _DEFAULT_AI_KEYWORDS
    feeds = cfg.get("security_rss_feeds") or []
    status_cfg = (
        cfg.get("vendor_status_filter", {})
        if isinstance(cfg.get("vendor_status_filter"), dict)
        else {}
    )
    incident_kw = status_cfg.get(
        "incident_keywords",
        [
            "outage",
            "degraded",
            "elevated error",
            "elevated errors",
            "disruption",
            "unavailable",
            "downtime",
            "incident",
            "partial",
            "major",
            "interruption",
            "timeout",
            "latency",
            "investigating",
            "identified",
        ],
    )
    exclude_kw = status_cfg.get(
        "exclude_keywords", ["scheduled maintenance", "planned maintenance", "routine maintenance"]
    )

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml",
    }

    per_feed_results: List[List[Dict[str, Any]]] = []
    for feed in feeds:
        if not isinstance(feed, dict) or not feed.get("url"):
            continue
        feed_url = str(feed["url"]).strip()
        feed_name = str(feed.get("name", feed_url))
        source_type = str(feed.get("source_type", "security_rss"))
        require_ai = bool(feed.get("require_ai_filter", source_type == "security_rss"))
        require_outage = bool(feed.get("require_outage_filter", source_type == "vendor_status"))

        try:
            resp = safe_requests_get(
                feed_url, headers=headers, timeout=timeout, max_redirects=max_redirects
            )
            if resp is None or getattr(resp, "status_code", None) != 200:
                continue
            xml_bytes = _read_bounded_bytes(resp, max_xml_bytes)
            if not xml_bytes:
                continue

            parsed_items = _parse_feed_xml(
                xml_bytes, source_type=source_type, source_name=feed_name, max_xml_bytes=max_xml_bytes
            )
            kept: List[Dict[str, Any]] = []
            for item in parsed_items:
                combined = f"{item['title']} {item['description']}"
                if require_ai and not _matches_keywords(combined, ai_keywords):
                    continue
                if require_outage:
                    if _matches_keywords(combined, exclude_kw) and not _matches_keywords(
                        combined, ["outage", "degraded", "disruption", "unavailable"]
                    ):
                        continue
                    if not _matches_keywords(combined, incident_kw):
                        continue
                    item["pre_scraped_text"] = (
                        f"Vendor Status Source: {feed_name}\n"
                        f"Incident Title: {item['title']}\n"
                        f"Published: {item['pub_date_clean']}\n"
                        f"Status Details: {item['description']}"
                    )[:4000]
                kept.append(item)

            if kept:
                per_feed_results.append(kept)
        except Exception as exc:
            print(f"  [WARN] Security/status feed '{feed_name}' failed: {exc}")

    # Round-robin fair interleaving across feeds with URL/title deduplication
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


# ==============================================================================
# HARVESTER 5: GITHUB SECURITY ADVISORIES (AI / LLM / AGENT / MCP)
# ==============================================================================

def fetch_github_ai_advisories(max_items: int = 15, days_back: int = 14) -> List[Dict[str, Any]]:
    """
    Queries GitHub Security Advisories API for critical/high severity advisories
    matching AI/LLM/agent/MCP framework keywords.
    """
    cfg = _load_config()
    timeout, max_redirects, _, max_json_bytes, user_agent = _get_http_settings(cfg)
    gh_cfg = (
        cfg.get("github_advisories", {}) if isinstance(cfg.get("github_advisories"), dict) else {}
    )
    ai_keywords = cfg.get("ai_keywords") or _DEFAULT_AI_KEYWORDS

    api_url = str(gh_cfg.get("api_url", "https://api.github.com/advisories"))
    source_type = str(gh_cfg.get("source_type", "github_advisories"))
    source_name = str(gh_cfg.get("source_name", "GitHub Security Advisories"))
    severities = [str(s).lower() for s in (gh_cfg.get("severities") or ["critical", "high"])]
    per_page = int(gh_cfg.get("per_page", 50))

    headers = {
        "User-Agent": user_agent,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    gh_token = os.environ.get("GITHUB_TOKEN", "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    cutoff_dt = datetime.now(timezone.utc) - timedelta(days=max(1, int(days_back)))
    seen_ids = set()
    ranked: List[Tuple[int, str, Dict[str, Any]]] = []

    for sev in severities:
        params = {"severity": sev, "per_page": per_page}
        resp = safe_requests_get(
            api_url, headers=headers, params=params, timeout=timeout, max_redirects=max_redirects
        )
        if resp is None or getattr(resp, "status_code", None) != 200:
            continue
        raw_bytes = _read_bounded_bytes(resp, max_json_bytes)
        if not raw_bytes:
            continue

        try:
            advisories = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(advisories, list):
            continue

        for adv in advisories:
            if not isinstance(adv, dict):
                continue
            ghsa_id = str(adv.get("ghsa_id", "")).strip()
            html_url = str(adv.get("html_url") or adv.get("url") or "").strip()
            dedup_key = ghsa_id or html_url
            if not dedup_key or dedup_key in seen_ids or not html_url:
                continue

            pub_raw = str(adv.get("published_at") or adv.get("updated_at") or "").strip()
            pub_dt = _parse_datetime_utc(pub_raw)
            if pub_dt is not None and pub_dt < cutoff_dt:
                continue

            cve_id = str(adv.get("cve_id") or "").strip()
            if not cve_id:
                for ident in adv.get("identifiers") or []:
                    if isinstance(ident, dict) and ident.get("type") == "CVE" and ident.get("value"):
                        cve_id = str(ident["value"]).strip()
                        break

            summary = str(adv.get("summary") or "").strip()
            desc = str(adv.get("description") or "").strip()
            adv_sev = str(adv.get("severity") or sev).upper()

            pkg_labels: List[str] = []
            for vuln in adv.get("vulnerabilities") or []:
                if isinstance(vuln, dict) and isinstance(vuln.get("package"), dict):
                    eco = str(vuln["package"].get("ecosystem", "")).strip()
                    pkg = str(vuln["package"].get("name", "")).strip()
                    if pkg:
                        pkg_labels.append(f"{eco}:{pkg}".strip(":"))

            searchable = " ".join([ghsa_id, cve_id, summary, desc, " ".join(pkg_labels)])
            if not _matches_keywords(searchable, ai_keywords):
                continue

            seen_ids.add(dedup_key)
            pub_clean = _parse_date_clean(pub_raw)
            cvss_obj = adv.get("cvss") if isinstance(adv.get("cvss"), dict) else {}
            cvss_score = cvss_obj.get("score")
            cvss_str = f"CVSS {cvss_score}" if cvss_score is not None else adv_sev
            id_tag = f"{ghsa_id}/{cve_id}" if cve_id else ghsa_id
            pkgs_str = ", ".join(pkg_labels[:8]) if pkg_labels else "Not specified"

            pre_scraped = (
                f"GHSA ID: {ghsa_id}\n"
                f"CVE ID: {cve_id or 'N/A'}\n"
                f"Severity: {adv_sev} ({cvss_str})\n"
                f"Published: {pub_clean}\n"
                f"Affected Packages: {pkgs_str}\n"
                f"Summary: {summary}\n"
                f"Description: {desc}"
            )
            title_core = summary or desc[:120] or ghsa_id
            cand = {
                "title": f"[{id_tag}] ({adv_sev}): {title_core}",
                "link": html_url,
                "pub_date": pub_raw or pub_clean,
                "pub_date_clean": pub_clean,
                "description": (desc or summary)[:1500],
                "source_type": source_type,
                "source_name": source_name,
                "pre_scraped_text": pre_scraped[:4000],
            }
            sev_rank = 1 if adv_sev == "CRITICAL" else 0
            ranked.append((sev_rank, pub_clean, cand))

    ranked.sort(key=lambda row: (row[0], row[1]), reverse=True)
    return [row[2] for row in ranked[: max(0, int(max_items))]]


# ==============================================================================
# UNIFIED AGGREGATOR WITH PER-SOURCE ISOLATION & DEDUPLICATION
# ==============================================================================

def fetch_all_additional_sources(
    max_per_source: int = 15, days_back: int = 14
) -> List[Dict[str, Any]]:
    """
    Runs all 5 additional incident harvesters with per-source exception isolation
    and deduplicates candidates by normalized URL and lowercased title.
    """
    harvesters = [
        ("NIST NVD AI CVEs", lambda: fetch_nist_nvd_ai_cves(max_items=max_per_source, days_back=days_back)),
        ("MITRE ATLAS Case Studies", lambda: fetch_mitre_atlas_cases(max_items=max_per_source)),
        ("Oh My AI Feed", lambda: fetch_ohmyai_feed(max_items=max_per_source)),
        ("Security RSS & Vendor Status", lambda: fetch_security_rss_feeds(max_items=max_per_source)),
        ("GitHub AI Advisories", lambda: fetch_github_ai_advisories(max_items=max_per_source, days_back=days_back)),
    ]

    all_candidates: List[Dict[str, Any]] = []
    seen_urls = set()
    seen_titles = set()

    for label, fn in harvesters:
        try:
            items = fn() or []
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
            print(f"  [ADDITIONAL SOURCE] {label}: collected {added} unique candidate(s).")
        except Exception as exc:
            print(f"  [WARN] Additional source '{label}' isolated failure: {exc}")

    return all_candidates
