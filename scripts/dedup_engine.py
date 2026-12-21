"""
High-Performance Modular AI Incident Deduplication Engine.
Step 1: Text Normalization, Canonicalization & Exact Fingerprint Matching.
Step 2: Pure-Python TF-IDF Vectorization & Hybrid Cosine Similarity Pre-filtering.
Step 3: Top-K Reranking & Targeted LLM Semantic Verification.
Step 4: Union-Find Transitive Clustering & Single-Pass Dataset Consolidation.
"""

import argparse
import os
import re
import math
import time
import json
import hashlib
import tempfile
import urllib.parse
from datetime import datetime
from functools import lru_cache
from collections import Counter
from typing import Dict, Any, List, Set, Tuple, Optional, Sequence

try:
    from google import genai
    HAS_GENAI = True
except ImportError:
    genai = None  # type: ignore[assignment]
    HAS_GENAI = False

try:
    from scripts import llm_gateway
except ImportError:
    import llm_gateway

# Preferred active models (Gemini 3.5 Flash-Lite primary, Gemini 3.6/3.5 Flash fallback; avoids slow Gemma-4 503/504 hangs)
PREFERRED_MODELS_DEDUP = [
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
]

DEFAULT_DEDUP_TIME_BUDGET_SEC = 240.0

DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_EMBEDDING_DIM = 256
DEFAULT_EMBEDDINGS_CACHE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config",
    "incident_embeddings_cache.json",
)
MAX_EXISTING_EMBED_BACKFILL_PER_RUN = 100
HYBRID_EMBED_WEIGHT = 0.55
HYBRID_TFIDF_WEIGHT = 0.45
MIN_CENTERING_CORPUS_SIZE = 15

DECIDER_SAME_INCIDENT_THRESHOLD = 0.65
MIN_MERGE_CONFIDENCE = 0.65
ALLOWED_EVOLUTION_TYPES: Tuple[str, ...] = ("new_milestone", "redundant_copy")
ALLOWED_MILESTONE_PHASES: Tuple[str, ...] = (
    "initial_report",
    "technical_disclosure",
    "impact_escalation",
    "investigation",
    "regulatory_action",
    "legal_settlement",
    "remediation",
    "follow_up",
)

DEDUP_DECIDER_QUESTIONS: Dict[str, Dict[str, Any]] = {
    "is_same_incident": {
        "type": "noul",
        "instructions": (
            "Do Report A and Report B describe the EXACT SAME underlying real-world AI incident, "
            "event, or official risk briefing? "
            "Reporting Date vs Event Date: publication dates differ for follow-up investigations, "
            "government audits, court settlements, or retrospectives about the same real-world event; "
            "treat those as the same incident. "
            "Evolving Media Attribution: earlier reporting may name a parent agency, contractor, or "
            "general campaign while later reporting names a specific organization, subsidiary, or "
            "perpetrator for the same event; treat those as the same incident. "
            "Coordinated Campaigns: reports covering the same named viral AI hoax trend or coordinated "
            "attack wave unfolding across locations within days describe the same incident. "
            "Return false if they describe genuinely distinct lawsuits, separate crimes, or different "
            "technical vulnerabilities—even when involving the same company or technology."
        ),
        "criteria": {
            "true_description": (
                "Both reports cover the same real-world AI incident, outage, vulnerability disclosure, "
                "or official risk briefing—including (a) vendor status-page notices vs. media coverage "
                "of the same outage across adjacent calendar days or timezones, (b) law-enforcement arrest "
                "dispatches vs. broader summaries of the same deepfake or fraud campaign targeting the same "
                "victims, (c) empirical safety research papers vs. press reports describing the exact same "
                "study or simulation, or (d) aggregate vs. individual reports of the same disciplinary or "
                "enforcement action."
            ),
            "false_description": (
                "Two distinct incidents, separate service outages in different weeks, different lawsuits, "
                "different victim groups, or distinct technical vulnerabilities—even when involving the "
                "same AI vendor, model family, or regulatory agency."
            ),
        },
    },
    "evolution_type": {
        "type": "choice",
        "instructions": "Assuming both reports refer to the same incident, how does Report B relate to Report A?",
        "criteria": {
            "new_milestone": (
                "Report B provides later developments, technical root causes, impact escalation, "
                "investigation updates, regulatory or legal actions, remediation, or new dates."
            ),
            "redundant_copy": (
                "Report B is contemporaneous or syndicated coverage repeating essentially the same "
                "facts without a material new development."
            ),
        },
    },
    "milestone_phase": {
        "type": "choice",
        "instructions": "Which incident lifecycle phase best describes Report B relative to Report A?",
        "criteria": {
            "initial_report": "First public disclosure or initial sighting of the incident.",
            "technical_disclosure": "Technical root-cause analysis, vulnerability details, or forensic post-mortem.",
            "impact_escalation": "Expanded victim count, larger financial losses, or broader operational disruption.",
            "investigation": "Official inquiry, audit, criminal probe, or institutional review.",
            "regulatory_action": "Government warning, enforcement order, ban, sanction, or regulatory fine.",
            "legal_settlement": "Court filing, indictment, ruling, verdict, or legal settlement.",
            "remediation": "Patch deployment, service restoration, safety rollback, or corrective fix.",
            "follow_up": "General subsequent coverage or commentary not fitting a more specific phase.",
        },
    },
}

_WORKING_DEDUP_MODEL: Optional[str] = None

# ==============================================================================
# STEP 1: NORMALIZATION & FINGERPRINTING
# ==============================================================================

def normalize_url(url: str) -> str:
    """
    Normalizes a URL by lowercasing hostname, stripping trailing slashes,
    removing tracking/utm parameters, and standardizing http to https.
    """
    if not url or not url.strip():
        return ""
    
    url = url.strip()
    parsed = urllib.parse.urlparse(url)
    
    raw_scheme = (parsed.scheme or "").lower()
    if raw_scheme and raw_scheme not in ("http", "https"):
        return ""
    scheme = "https" if raw_scheme in ("", "http") else raw_scheme
    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
        
    path = parsed.path.rstrip("/")
    
    query_params = urllib.parse.parse_qs(parsed.query)
    clean_params = []
    ignored_params = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "source", "fbclid", "gclid"}
    
    for key in sorted(query_params.keys()):
        if key.lower() not in ignored_params:
            for val in query_params[key]:
                clean_params.append((key, val))
                
    clean_query = urllib.parse.urlencode(clean_params)
    
    normalized = urllib.parse.urlunparse((scheme, netloc, path, "", clean_query, ""))
    return normalized

def normalize_text(text: str) -> str:
    """
    Normalizes text for exact title fingerprinting & vector tokenization:
    lower-cased, unicode cleaned, punctuation stripped, normalized whitespace.
    """
    if not text:
        return ""
        
    text = text.lower()
    text = re.sub(r"[^\w\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


_NON_LATIN_SCRIPT_RE = re.compile(
    r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\u0400-\u04ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f]"
)
_VIETNAMESE_DIACRITIC_RE = re.compile(
    r"[\u0102-\u0103\u0110-\u0111\u0128-\u0129\u0168-\u0169\u01a0-\u01b0\u1ea0-\u1ef9]"
)
_LATIN_TOKEN_RE = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿĀ-ſ]+")
_ACCENTED_LATIN_CHAR_RE = re.compile(r"[À-ÖØ-öø-ÿĀ-ſ]")
_FOREIGN_STOPWORDS: Set[str] = {
    # German
    "und", "mit", "für", "von", "bei", "einer", "einem", "eines", "sich", "durch", "über",
    "nach", "vor", "werden", "wurde", "worden", "nicht", "auch", "eine", "der", "das",
    "ist", "sind", "auf", "aus", "zum", "zur", "ein", "einen",
    # French
    "les", "des", "dans", "pour", "avec", "une", "sur", "pas", "sont", "mais", "qui",
    "aux", "cette", "ces", "entre", "après", "contre", "leur", "leurs",
    # Spanish
    "del", "por", "para", "una", "uno", "como", "más", "pero", "sus", "un",
    "sobre", "tras", "según", "contra", "está", "están", "fue", "también", "además",
    # Portuguese
    "das", "pelo", "pela", "não", "foi", "são", "uma", "nos", "nas", "após",
    # Italian / Dutch
    "della", "delle", "degli", "gli", "sono", "che", "een", "het", "voor", "door", "zijn",
    "naar",
    # Turkish / Indonesian / Malay / Estonian / Vietnamese
    "bir", "ile", "için", "daha", "gibi", "ve", "kadar", "olan", "etti", "yapay", "zeka",
    "yang", "untuk", "dengan", "dari", "pada", "dalam", "của", "và", "việc", "phát",
    "triển", "giảm", "người", "những", "bởi", "từ", "kuna", "eest", "kohtule", "tehisaru",
}
_STRICT_ENGLISH_FUNCTION_WORDS: Set[str] = {
    "the", "and", "for", "with", "from", "that", "this", "was", "were", "are", "after",
    "over", "into", "using", "via", "during", "under", "between", "against", "about",
    "have", "has", "had", "their", "they", "which", "been", "being", "whose", "while",
    "when", "where", "because", "would", "could", "should",
    "in", "on", "at", "of", "to", "by", "is", "not", "it", "its", "or", "an",
}


def is_likely_non_english_text(text: Any) -> bool:
    """
    Detects non-English text across non-Latin scripts, Vietnamese diacritics, and
    Latin-alphabet European/Asian languages while avoiding false positives on
    English sentences that cite foreign proper nouns (e.g., São Paulo, Finistère).
    """
    if not text:
        return False
    s = str(text).strip()
    if len(s) < 2:
        return False
    if _NON_LATIN_SCRIPT_RE.search(s):
        return True
    if len(_VIETNAMESE_DIACRITIC_RE.findall(s)) >= 2:
        return True

    tokens = _LATIN_TOKEN_RE.findall(s)
    if not tokens:
        return False
    lower_tokens = [t.lower() for t in tokens]
    all_caps_text = s.isupper()
    foreign_hits = sum(
        1
        for tok in tokens
        if not (tok.isupper() and not all_caps_text)
        and tok.lower() in _FOREIGN_STOPWORDS
    )
    english_hits = sum(1 for tok in lower_tokens if tok in _STRICT_ENGLISH_FUNCTION_WORDS)
    accent_count = len(_ACCENTED_LATIN_CHAR_RE.findall(s))

    if foreign_hits >= 2 and foreign_hits > english_hits:
        return True
    if len(lower_tokens) >= 6 and english_hits == 0 and (accent_count >= 2 or (accent_count >= 1 and foreign_hits >= 1)):
        return True
    return False

def get_normalized_url_set(inc: Dict[str, Any]) -> Set[str]:
    """Returns a set of normalized URLs from an incident dict."""
    urls = inc.get("source_urls") or []
    if isinstance(urls, str):
        urls = [urls]
    normalized_set = set()
    for u in urls:
        norm = normalize_url(u)
        if norm:
            normalized_set.add(norm)
    return normalized_set

def is_exact_duplicate(inc1: Dict[str, Any], inc2: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Checks if two incident records are 100% exact duplicates (0 LLM cost).
    Returns (True/False, reason).
    """
    urls1 = get_normalized_url_set(inc1)
    urls2 = get_normalized_url_set(inc2)
    if urls1 and urls2 and urls1.intersection(urls2):
        shared_url = list(urls1.intersection(urls2))[0]
        return True, f"Exact URL match: {shared_url}"

    t1 = normalize_text(inc1.get("title", ""))
    t2 = normalize_text(inc2.get("title", ""))
    if t1 and t2 and t1 == t2:
        return True, f"Exact normalized title match: {t1[:40]}..."

    return False, "No exact match"

def merge_duplicate_records(
    inc1: Dict[str, Any],
    inc2: Dict[str, Any],
    milestone_info: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Merges two duplicate incident records safely:
    - Combines source_urls (union set preserving order)
    - Preserves max financial_damage_usd
    - Retains longest summary and full_text
    - Preserves primary incident_id and earliest publication date
    - Maintains chronological Event-Chain timeline of milestones
    """
    merged = dict(inc1)
    
    urls1 = inc1.get("source_urls") or []
    urls2 = inc2.get("source_urls") or []
    seen = set()
    combined_urls = []
    for u in list(urls1) + list(urls2):
        norm = normalize_url(u)
        if norm and norm not in seen:
            seen.add(norm)
            combined_urls.append(u)
    merged["source_urls"] = combined_urls
    
    dam1 = inc1.get("financial_damage_usd") or 0
    dam2 = inc2.get("financial_damage_usd") or 0
    merged["financial_damage_usd"] = max(dam1, dam2)
    
    s1 = inc1.get("summary") or ""
    s2 = inc2.get("summary") or ""
    s1_is_english = bool(s1.strip()) and not is_likely_non_english_text(s1)
    inc1_is_english_title = bool(str(inc1.get("title") or "").strip()) and not is_likely_non_english_text(
        inc1.get("title") or ""
    )
    if len(s2) > len(s1) and not ((s1_is_english or inc1_is_english_title) and is_likely_non_english_text(s2)):
        merged["summary"] = s2
        
    f1 = inc1.get("full_text") or ""
    f2 = inc2.get("full_text") or ""
    if len(f2) > len(f1):
        merged["full_text"] = f2

    p1 = set(inc1.get("affected_parties") or [])
    p2 = set(inc2.get("affected_parties") or [])
    merged["affected_parties"] = list(p1.union(p2))

    # Verification status promotion (unverified -> confirmed if any report confirms)
    v1 = inc1.get("verification_status") or "unverified"
    v2 = inc2.get("verification_status") or "unverified"
    if "confirmed" in (v1, v2):
        merged["verification_status"] = "confirmed"

    # First-Reported-Date principle: primary date is always the earliest publication date
    d1 = inc1.get("date") or "9999-99-99"
    d2 = inc2.get("date") or "9999-99-99"
    earliest_date = min(d1, d2)
    if earliest_date != "9999-99-99":
        merged["date"] = earliest_date

    # ==========================================================================
    # EVENT-CHAIN / TIMELINE CONSOLIDATION
    # ==========================================================================
    timeline: List[Dict[str, Any]] = []
    existing_t1 = inc1.get("timeline") or []
    if existing_t1 and isinstance(existing_t1, list):
        timeline.extend(existing_t1)
    elif inc1.get("title"):
        # Initialize anchor milestone for inc1
        first_sentence_1 = (inc1.get("summary") or "").strip().split(". ")[0]
        if first_sentence_1 and not first_sentence_1.endswith("."):
            first_sentence_1 += "."
        timeline.append({
            "date": inc1.get("date") or "",
            "title": inc1.get("title") or "",
            "summary_delta": first_sentence_1 or (inc1.get("title") or ""),
            "phase": "initial_report",
            "source_url": (urls1 or [""])[0],
            "source_type": inc1.get("source_type") or "google_news_rss"
        })

    # Collect milestones from inc2 (never emit raw untranslated non-English milestones into an English timeline)
    inc1_is_english = bool(timeline) and not is_likely_non_english_text(inc1.get("title") or "")
    incoming_milestones: List[Dict[str, Any]] = []
    existing_t2 = inc2.get("timeline") or []
    if existing_t2 and isinstance(existing_t2, list):
        for m in existing_t2:
            if not isinstance(m, dict):
                continue
            if inc1_is_english and (
                is_likely_non_english_text(m.get("title") or "")
                or is_likely_non_english_text(m.get("summary_delta") or "")
            ):
                continue
            incoming_milestones.append(m)
    elif inc2.get("title"):
        m_phase = "follow_up"
        s_delta = ""
        if milestone_info:
            m_phase = milestone_info.get("milestone_phase") or "follow_up"
            s_delta = milestone_info.get("summary_delta") or ""
        if not s_delta:
            s_delta = (inc2.get("summary") or "").strip().split(". ")[0]
            if s_delta and not s_delta.endswith("."):
                s_delta += "."
        m_title = inc2.get("title") or ""
        m_delta = s_delta or m_title
        if not (
            inc1_is_english
            and (is_likely_non_english_text(m_title) or is_likely_non_english_text(m_delta))
        ):
            incoming_milestones.append({
                "date": inc2.get("date") or "",
                "title": m_title,
                "summary_delta": m_delta,
                "phase": m_phase,
                "source_url": (urls2 or [""])[0],
                "source_type": inc2.get("source_type") or "google_news_rss"
            })

    # Deduplicate milestones by normalized source_url and (date + normalized title)
    seen_timeline_urls = set()
    seen_date_titles = set()
    for m in timeline:
        u_norm = normalize_url(m.get("source_url") or "")
        if u_norm:
            seen_timeline_urls.add(u_norm)
        dt_key = (m.get("date") or "", normalize_text(m.get("title") or ""))
        seen_date_titles.add(dt_key)

    for m in incoming_milestones:
        u_norm = normalize_url(m.get("source_url") or "")
        dt_key = (m.get("date") or "", normalize_text(m.get("title") or ""))
        if u_norm and u_norm in seen_timeline_urls:
            continue
        if dt_key in seen_date_titles:
            continue

        # Skip redundant copy on the exact same date if classified as redundant
        if milestone_info and milestone_info.get("evolution_type") == "redundant_copy" and m.get("date") == merged.get("date"):
            continue

        timeline.append(m)
        if u_norm:
            seen_timeline_urls.add(u_norm)
        seen_date_titles.add(dt_key)

    # Sort timeline chronologically by date
    timeline.sort(key=lambda item: item.get("date") or "9999-99-99")

    # Mark the chronological earliest milestone as initial_report
    if timeline and timeline[0].get("phase") != "initial_report":
        timeline[0]["phase"] = "initial_report"

    # Compute latest activity / last_updated_date
    valid_dates = [m.get("date") for m in timeline if m.get("date")]
    if valid_dates:
        merged["last_updated_date"] = max(valid_dates)

    merged["timeline"] = timeline
    return merged

# ==============================================================================
# STEP 2: PURE-PYTHON TF-IDF VECTORIZATION & COSINE SIMILARITY
# ==============================================================================

STOPWORDS = {
    'the', 'and', 'for', 'that', 'with', 'from', 'this', 'have', 'were', 'been',
    'about', 'after', 'used', 'using', 'over', 'into', 'incidents', 'incident',
    'report', 'news', 'says', 'said', 'will', 'also', 'their', 'which', 'other',
    'more', 'some', 'such', 'when', 'what', 'where', 'how', 'than', 'them', 'these',
    'ai', 'system', 'model', 'models', 'artificial', 'intelligence', 'data',
    'user', 'users', 'company', 'first', 'resulting', 'tools', 'tool', 'agent', 'agents'
}

_BASE_GENERIC_PARTIES = {
    "unknown", "public", "general public", "users", "consumers",
}


@lru_cache(maxsize=4)
def _load_known_vendors(config_path: Optional[str] = None) -> Tuple[Set[str], Set[str]]:
    """
    Loads (major_vendors, extended_vendors) from config/harvest_keywords.json -> known_vendors.
    Falls back cleanly to deriving vendor sets from rss.lanes.*.subjects / gdelt.organizations
    when known_vendors is absent, or empty sets if the config file is missing/unreadable.
    """
    resolved_path = config_path or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "config",
        "harvest_keywords.json",
    )
    try:
        with open(resolved_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        return set(), set()

    if not isinstance(cfg, dict):
        return set(), set()

    kv = cfg.get("known_vendors")
    if isinstance(kv, dict):
        major = {str(v).strip().lower() for v in (kv.get("major") or []) if str(v).strip()}
        extended = {str(v).strip().lower() for v in (kv.get("extended") or []) if str(v).strip()}
        return major, (extended | major)

    lanes = (cfg.get("rss") or {}).get("lanes") or {}
    major_fallback: Set[str] = set()
    extended_fallback: Set[str] = set()
    if isinstance(lanes, dict):
        for lane_key, lane_cfg in lanes.items():
            if not isinstance(lane_cfg, dict):
                continue
            for subj in lane_cfg.get("subjects") or []:
                s = str(subj).strip().lower()
                if not s:
                    continue
                extended_fallback.add(s)
                if lane_key == "frontier_llms_leaks":
                    major_fallback.add(s)
    for org in (cfg.get("gdelt") or {}).get("organizations") or []:
        o = str(org).strip().lower()
        if o:
            extended_fallback.add(o)
    return major_fallback, (extended_fallback | major_fallback)


_MAJOR_VENDORS_CFG, _EXTENDED_VENDORS_CFG = _load_known_vendors()

GENERIC_PARTIES = _BASE_GENERIC_PARTIES | _MAJOR_VENDORS_CFG

MAJOR_AI_VENDORS = set(_EXTENDED_VENDORS_CFG)

GENERIC_ENTITY_TOKENS = STOPWORDS | GENERIC_PARTIES | {
    "department", "ministry", "state", "government", "family", "system", "systems",
    "agency", "police", "hospital", "public", "office", "court", "bank", "banks",
    "services", "commission", "university", "company", "companies", "corporation",
    "group", "students", "parents", "community", "organization", "organizations",
    "officials", "authorities", "researchers", "patients", "victims", "citizens",
    "employees", "workers", "customers", "clients", "children", "minors", "teens",
    "schools", "school", "district", "county", "city", "national", "federal",
    "international", "global", "united", "states", "south", "north", "east", "west",
    "central", "general", "health", "medical", "financial", "commercial", "security",
    "safety", "platform", "network", "networks", "software", "technology", "technologies"
}

@lru_cache(maxsize=8192)
def stem_word(word: str) -> str:
    """Deterministic suffix/prefix stemmer for English morphological variants."""
    if len(word) <= 4:
        return word
    for suffix in (
        "ations", "ation", "itions", "ition", "ings", "ing",
        "ments", "ment", "ities", "ity", "nesses", "ness", "ed", "es", "s"
    ):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            base = word[:-len(suffix)]
            return base[:6] if len(base) >= 6 else base
    return word[:6] if len(word) >= 6 else word

def extract_distinct_entity_tokens(parties: Set[str]) -> Set[str]:
    """Extracts non-generic proper-noun / entity tokens (>= 4 chars) from a set of party names."""
    tokens = set()
    for p in parties:
        for w in normalize_text(p).split():
            if len(w) >= 4 and w not in GENERIC_ENTITY_TOKENS and not w.isdigit():
                tokens.add(w)
    return tokens

_DAYS_OF_WEEK = {
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    "mon", "tue", "wed", "thu", "fri", "sat", "sun",
}

_MONTHS = {
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
}

_EVENT_HEAD_WORDS = {
    "forum", "summit", "conference", "ridge", "valley", "junction", "harbor", "harbour",
    "bridge", "tower", "square", "park", "island", "bay", "creek", "hills", "station",
    "airport", "palace", "plaza", "arena", "stadium", "expo", "congress", "symposium",
    "festival", "operation", "project",
}

_EVENT_ANCHOR_NOISE_WORDS = (
    STOPWORDS
    | GENERIC_ENTITY_TOKENS
    | GENERIC_PARTIES
    | MAJOR_AI_VENDORS
    | _DAYS_OF_WEEK
    | _MONTHS
    | {
        # Mega-vendor products & generic model labels
        "claude", "chatgpt", "gpt", "gpt3", "gpt4", "gpt4o", "gpt5", "gemini", "copilot",
        "llama", "llama2", "llama3", "llama4", "grok", "mistral", "codex", "sora",
        "midjourney", "dalle", "claude2", "claude3", "claude4", "gemini1", "gemini2",
        "gemini3", "qwen2", "qwen3", "phi3",
        # Broad geographies & nationalities
        "europe", "european", "american", "british", "chinese", "russian", "indian",
        "german", "french", "japanese", "korean", "australian", "canadian", "brazilian",
        "asia", "asian", "africa", "african", "uk", "us", "usa", "eu", "un",
        # Generic technical / business acronyms & alphanumeric noise
        "api", "sdk", "cli", "url", "rss", "sql", "llm", "llms", "gpu", "cpu", "ml",
        "it", "hr", "pr", "ip", "id", "tv", "os", "ev", "av", "ar", "vr", "iot", "vpn",
        "dns", "ssh", "ssl", "tls", "pdf", "csv", "xml", "json", "html", "http", "https",
        "ddos", "xss", "rce", "cve", "pii", "soc", "iam", "sso", "mfa", "gps", "aws",
        "gcp", "ibm", "ceo", "cto", "cfo", "coo", "ciso", "icu", "llc", "inc", "ltd",
        "plc", "gmbh", "5g", "4g", "3g", "2g", "web3", "mp3", "mp4", "3d", "2d", "4k",
        "8k", "24h", "7d", "30d", "90d", "q1", "q2", "q3", "q4", "h1", "h2", "v1", "v2",
        "v3", "v4", "o1", "o3", "r1",
        # Common headline / incident / tech nouns, verbs, and modifiers
        "autonomous", "shuttle", "crash", "crashes", "collision", "outage", "outages",
        "breach", "breaches", "attack", "attacks", "attacked", "scam", "scams", "fraud",
        "lawsuit", "lawsuits", "settlement", "dispute", "disputes", "copyright",
        "publishing", "publishers", "summarization", "workflow", "workflows",
        "integration", "integrations", "authentication", "console", "developer",
        "developers", "warning", "warnings", "warns", "warned", "update", "updates",
        "updated", "followup", "follow", "reports", "reported", "reporting", "exposes",
        "exposed", "exposure", "credential", "credentials", "billing", "portal",
        "misconfiguration", "sensor", "sensors", "fault", "faults", "faulty", "turbine",
        "turbines", "wind", "predictive", "maintenance", "warehouse", "crane", "drone",
        "drones", "fleet", "navigation", "navigational", "malfunction", "failure",
        "failures", "facility", "intersection", "injures", "injured", "injury",
        "passenger", "passengers", "traffic", "camera", "cameras", "facial",
        "recognition", "false", "arrest", "arrests", "deepfake", "deepfakes", "voice",
        "cloning", "chatbot", "chatbots", "agentic", "sandbox", "escape", "rogue",
        "cloud", "server", "servers", "service", "cyber", "cyberattack", "hack",
        "hacked", "hacker", "hackers", "malware", "ransomware", "phishing",
        "vulnerability", "vulnerabilities", "exploit", "exploits", "leak", "leaked",
        "leaks", "privacy", "bias", "harm", "harms", "risk", "risks", "threat",
        "threats", "spy", "chief", "head", "boss", "leader", "leaders", "new", "old",
        "big", "major", "top", "latest", "breaking", "exclusive", "area", "downtown",
        "quarterly", "filing", "routine", "annual", "daily", "weekly", "monthly",
        "million", "billion", "thousand", "percent", "world", "worldwide", "disrupts",
        "disrupted", "causes", "caused", "files", "filed", "announces", "announced",
        "launches", "launched", "reveals", "revealed", "confirms", "confirmed", "claims",
        "claimed", "alleges", "alleged", "accuses", "accused", "sues", "sued", "fines",
        "fined", "bans", "banned", "halts", "halted", "pauses", "paused",
        "investigating", "investigates", "investigation", "probes", "probed", "probe",
        "targets", "targeted", "affects", "affected", "affecting", "hits", "hit",
        "strikes", "struck", "sparks", "sparked", "triggers", "triggered", "prompts",
        "prompted", "faces", "faced", "seeks", "sought", "wins", "won", "loses", "lost",
        "drops", "dropped", "cuts", "cut", "adds", "added", "makes", "made", "takes",
        "took", "gives", "gave", "shows", "showed", "finds", "found", "tells", "told",
        "calls", "called", "runs", "run", "self", "replication", "replicate",
        "replicating", "digital", "virtual", "smart", "tech", "online", "media", "press",
        "story", "video", "audio", "image", "images", "photo", "photos", "text", "code",
        "file", "files", "app", "apps", "site", "sites", "web", "chat", "bot", "bots",
        "search", "query", "prompt", "prompts", "token", "tokens", "access", "login",
        "account", "accounts", "profile", "record", "records", "device", "devices",
        "phone", "phones", "car", "cars", "auto", "vehicle", "vehicles", "truck", "bus",
        "train", "plane", "flight", "robot", "robots", "robotics", "human", "humans",
        "people", "person", "study", "audit", "case", "trial", "suit", "fine", "ban",
        "alert", "alerts", "issue", "issues", "error", "errors", "bug", "bugs", "flaw",
        "flaws", "glitch", "death", "deaths", "abuse", "crime", "theft", "scandal",
        "crisis", "campaign", "trend", "hoax", "meme", "disinformation",
        "misinformation", "synthetic", "generative", "algorithmic", "algorithm",
        "algorithms", "automated", "automation", "content", "moderation", "tragedy",
        "shooting", "suspect", "flagged", "flags", "over", "under", "amid", "before",
        "during", "against", "between", "through", "onto", "upon", "without", "near",
        "around", "across", "beyond", "within", "above", "below", "until", "while",
        "why", "might", "could", "would", "should", "must", "can", "has", "had", "are",
        "was", "being", "does", "did", "not", "but", "nor", "yet", "its", "our", "your",
        "his", "her", "who", "whom", "whose", "all", "any", "both", "each", "few",
        "most", "only", "own", "same", "too", "very", "just", "one", "two", "three",
        "four", "five", "six", "seven", "eight", "nine", "ten", "zero", "second",
        "third", "last", "next", "final", "early", "late", "high", "low", "full", "open",
        "free", "real", "fake", "true", "live", "fast", "slow", "hard", "soft", "deep",
        "wide", "long", "short", "small", "large", "great", "good", "bad", "best",
        "worst", "alpha", "beta", "gamma", "delta", "prime", "core", "edge", "base",
        "hub", "lab", "labs", "sector", "region", "regional", "local", "foreign",
        "domestic", "private", "official", "benchmark", "inference", "degradation",
        "independent", "auditors", "detected", "novel", "escalating", "growing",
        "rising", "emerging", "looming", "mounting", "ongoing", "widespread",
        "massive", "critical", "severe", "serious", "urgent", "sudden", "briefing",
        "assistant", "analysts", "logs", "spurs", "investigate", "investigated",
        "market", "disruption", "losses",
    }
)

_CLAUSE_SPLIT_RE = re.compile(r"[,;:\.\!\?\(\)\[\]\"“”‘’/—–|\-]+")
_POSSESSIVE_RE = re.compile(r"(?:'s|’s)$")


def extract_event_and_entity_anchors(title: str, summary: str = "") -> Tuple[Set[str], Set[str], Set[str]]:
    """
    Extracts distinctive capitalized event phrases (2-word phrases such as 'doha forum',
    'tumbler ridge'), proper-name text entities (such as 'pipedream', 'artex', 'cairn'),
    and alphanumeric acronyms (such as 'mi6', 'apt29') from raw title and summary text.
    Filters stopwords, days of week, months, mega-vendors (GENERIC_PARTIES), and generic
    headline/incident vocabulary to preserve high precision.
    """
    event_phrases: Set[str] = set()
    text_entities: Set[str] = set()
    alnum_acronyms: Set[str] = set()

    for block in (str(title or ""), str(summary or "")):
        if not block.strip():
            continue
        for segment in _CLAUSE_SPLIT_RE.split(block):
            raw_tokens = segment.split()
            prev_cap = False
            prev_low = ""
            for raw_tok in raw_tokens:
                tok = _POSSESSIVE_RE.sub("", raw_tok.strip())
                if not tok:
                    prev_cap = False
                    prev_low = ""
                    continue

                is_cap = tok[0].isupper()
                low = re.sub(r"[^a-z0-9]", "", tok.lower())
                if not is_cap or not low or low.isdigit():
                    prev_cap = False
                    prev_low = ""
                    continue

                has_alpha = any(c.isalpha() for c in low)
                has_digit = any(c.isdigit() for c in low)
                if (
                    has_alpha
                    and has_digit
                    and low[0].isalpha()
                    and len(low) >= 3
                    and low not in _EVENT_ANCHOR_NOISE_WORDS
                ):
                    alnum_acronyms.add(low)
                    text_entities.add(low)
                elif (
                    len(low) >= 4
                    and low not in _EVENT_ANCHOR_NOISE_WORDS
                    and low not in _EVENT_HEAD_WORDS
                ):
                    text_entities.add(low)

                if (
                    prev_cap
                    and len(prev_low) >= 3
                    and len(low) >= 3
                    and prev_low not in _EVENT_ANCHOR_NOISE_WORDS
                    and low not in _EVENT_ANCHOR_NOISE_WORDS
                    and not (prev_low in _EVENT_HEAD_WORDS and low in _EVENT_HEAD_WORDS)
                ):
                    event_phrases.add(f"{prev_low} {low}")

                prev_cap = True
                prev_low = low

    return event_phrases, text_entities, alnum_acronyms


def extract_incident_entity_metadata(inc: Dict[str, Any]) -> Dict[str, Any]:
    """Pre-computes normalized entity tokens, event anchors, words, date, and scope sets for fast candidate matching."""
    p = {p.lower().strip() for p in (inc.get("affected_parties") or [])} - GENERIC_PARTIES
    t = extract_distinct_entity_tokens(p)
    long_t = {tok for tok in t if len(tok) >= 5}
    raw_title = inc.get("title", "") or ""
    raw_summary = inc.get("summary", "") or ""
    text_words = set(normalize_text(f"{raw_title} {raw_summary}").split())
    event_phrases, text_entities, alnum_acronyms = extract_event_and_entity_anchors(raw_title, raw_summary)
    date_str = str(inc.get("date", ""))[:10]
    dt = None
    if date_str:
        try:
            dt = datetime.strptime(date_str, "%Y-%m-%d")
        except Exception:
            dt = None
    all_p = {p.lower().strip() for p in (inc.get("affected_parties") or [])} | set(normalize_text(raw_title).split())
    g = {g.lower().strip() for g in (inc.get("geographic_scope") or [])} - {"global", "united states", "unknown"}
    return {
        "parties": p,
        "tokens": t,
        "long_tokens": long_t,
        "words": text_words,
        "event_phrases": event_phrases,
        "text_entities": text_entities,
        "alnum_acronyms": alnum_acronyms,
        "dt": dt,
        "all_p": all_p,
        "g": g,
    }

def compute_boost_from_metadata(meta1: Dict[str, Any], meta2: Dict[str, Any]) -> Tuple[float, Set[str]]:
    """Fast boost computation directly operating on pre-computed metadata sets without repeated parsing/regexes."""
    exact_shared = meta1["parties"] & meta2["parties"]
    t1 = meta1["tokens"]
    t2 = meta2["tokens"]
    shared_subtokens = t1 & t2

    text1_words = meta1["words"]
    text2_words = meta2["words"]
    cross_shared = (
        (meta1["long_tokens"] & text2_words)
        | (meta2["long_tokens"] & text1_words)
    )

    shared_event_phrases = meta1.get("event_phrases", set()) & meta2.get("event_phrases", set())
    shared_alnum = meta1.get("alnum_acronyms", set()) & meta2.get("alnum_acronyms", set())
    shared_text_entities = meta1.get("text_entities", set()) & meta2.get("text_entities", set())

    # Deduplicate single-token text/cross matches so the same proper name is not double-counted
    combined_single_text = cross_shared | shared_text_entities

    all_shared_entities = (
        exact_shared
        | shared_subtokens
        | combined_single_text
        | shared_event_phrases
        | shared_alnum
    )
    if (
        exact_shared
        or len(shared_subtokens) >= 1
        or len(shared_event_phrases) >= 1
        or len(shared_alnum) >= 1
        or len(combined_single_text) >= 2
    ):
        entity_boost = 0.20
    elif len(combined_single_text) == 1:
        entity_boost = 0.12
    else:
        entity_boost = 0.0

    temporal_boost = 0.0
    d1 = meta1["dt"]
    d2 = meta2["dt"]
    if d1 is not None and d2 is not None:
        days_apart = abs((d1 - d2).days)
    else:
        days_apart = 999

    if days_apart <= 7:
        shared_vendors = (meta1["all_p"] & meta2["all_p"]) & MAJOR_AI_VENDORS
        if shared_vendors or (meta1["g"] & meta2["g"]):
            temporal_boost = 0.08

    return entity_boost + temporal_boost, all_shared_entities

def compute_entity_and_temporal_boost(inc1: Dict[str, Any], inc2: Dict[str, Any]) -> Tuple[float, Set[str]]:
    """
    Computes hybrid candidate boost combining:
    1. Exact & Sub-Token Entity Overlap across affected_parties and title/summary.
    2. Temporal + Vendor / Geographic Scope proximity boost (<= 7 days).
    Returns (total_boost, shared_entity_identifiers).
    """
    return compute_boost_from_metadata(
        extract_incident_entity_metadata(inc1),
        extract_incident_entity_metadata(inc2)
    )

def build_incident_corpus(inc: Dict[str, Any]) -> str:
    """
    Constructs the exact text corpus used for vector embedding:
    Title + Summary + Affected Parties + Geographic Scope.
    """
    title = inc.get("title", "")
    summary = inc.get("summary", "") or ""
    parties = " ".join(inc.get("affected_parties") or [])
    scope = " ".join(inc.get("geographic_scope") or [])
    
    raw_corpus = f"{title} {title} {summary} {parties} {scope}"
    return normalize_text(raw_corpus)

def tokenize(text: str) -> List[str]:
    """Tokenizes text into unigrams, morphological stems, and bigrams, filtering out generic stopwords."""
    words = [w for w in text.split() if len(w) > 2 and w not in STOPWORDS]
    tokens = list(words)
    for w in words:
        if len(w) >= 5:
            tokens.append(f"st_{stem_word(w)}")
    for i in range(len(words) - 1):
        bigram = f"{words[i]}_{words[i+1]}"
        tokens.append(bigram)
    return tokens

def build_tfidf_index(corpus_list: List[str]) -> Tuple[List[Dict[str, float]], Dict[str, float], int]:
    """
    Computes smoothed IDF dictionary and L2-normalized sparse vectors for a corpus of documents.
    Returns (tfidf_vectors, idf_dictionary, total_documents).
    """
    N = len(corpus_list)
    if N == 0:
        return [], {}, 0

    doc_tokens = [tokenize(doc) for doc in corpus_list]

    df_counts = Counter()
    for tokens in doc_tokens:
        unique_terms = set(tokens)
        for term in unique_terms:
            df_counts[term] += 1

    idf = {}
    for term, count in df_counts.items():
        idf[term] = math.log((1 + N) / (1 + count)) + 1.0

    tfidf_vectors = []
    for tokens in doc_tokens:
        tf_counts = Counter(tokens)
        doc_len = len(tokens) or 1
        vec = {}
        norm_sq = 0.0
        for term, count in tf_counts.items():
            tf = count / doc_len
            weight = tf * idf[term]
            vec[term] = weight
            norm_sq += weight * weight

        norm = math.sqrt(norm_sq) or 1.0
        normalized_vec = {t: w / norm for t, w in vec.items()}
        tfidf_vectors.append(normalized_vec)

    return tfidf_vectors, idf, N


def vectorize_single_document(
    doc: str,
    idf_dict: Dict[str, float],
    total_docs: int
) -> Dict[str, float]:
    """
    Incrementally projects a single document against a pre-computed IDF dictionary in O(L) time.
    Applies L2 normalization.
    """
    tokens = tokenize(doc)
    tf_counts = Counter(tokens)
    doc_len = len(tokens) or 1

    # Smooth IDF default for terms not in canonical catalog
    default_idf = math.log(1 + max(total_docs, 1)) + 1.0

    vec = {}
    norm_sq = 0.0
    for term, count in tf_counts.items():
        tf = count / doc_len
        weight = tf * idf_dict.get(term, default_idf)
        vec[term] = weight
        norm_sq += weight * weight

    norm = math.sqrt(norm_sq) or 1.0
    return {t: w / norm for t, w in vec.items()}


class TermIndex(dict):
    """
    Hybrid term index preserving 100% backward compatibility:
    Behaves as Dict[str, float] (term -> idf) while supporting sequence/list-like indexing and iteration.
    """
    def __init__(self, idf_dict: Dict[str, float]):
        super().__init__(idf_dict)
        self._term_list = sorted(list(idf_dict.keys()))

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._term_list[key]
        return super().__getitem__(key)

    def __iter__(self):
        return iter(self._term_list)


def compute_tfidf_vectors(corpus_list: List[str]) -> Tuple[List[Dict[str, float]], Any]:
    """
    Computes pure-Python TF-IDF feature vectors for a list of document strings.
    Maintains 100% backward compatibility returning (vectors, TermIndex(idf_dict)).
    """
    tfidf_vectors, idf, _ = build_tfidf_index(corpus_list)
    return tfidf_vectors, TermIndex(idf)


def cosine_similarity_vectors(vec1: Dict[str, float], vec2: Dict[str, float]) -> float:
    """Computes cosine similarity between two normalized sparse TF-IDF vectors."""
    dot_product = 0.0
    if len(vec1) > len(vec2):
        vec1, vec2 = vec2, vec1
        
    for term, w1 in vec1.items():
        w2 = vec2.get(term)
        if w2 is not None:
            dot_product += w1 * w2
            
    return dot_product

def compute_candidate_pairs_tfidf(
    incidents: List[Dict[str, Any]],
    min_similarity: float = 0.18
) -> Tuple[List[Dict[str, Any]], List[Dict[str, float]]]:
    """Filters all pairwise incident combinations down to candidate pairs using Cosine Similarity & Entity/Temporal Boost."""
    corpus_list = [build_incident_corpus(inc) for inc in incidents]
    tfidf_vectors, vocab = compute_tfidf_vectors(corpus_list)
    metadata_list = [extract_incident_entity_metadata(inc) for inc in incidents]
    
    N = len(incidents)
    candidate_pairs = []
    
    for i in range(N):
        for j in range(i + 1, N):
            inc1 = incidents[i]
            inc2 = incidents[j]
            
            is_exact, exact_reason = is_exact_duplicate(inc1, inc2)
            sim_score = cosine_similarity_vectors(tfidf_vectors[i], tfidf_vectors[j])
            boost, shared_parties = compute_boost_from_metadata(metadata_list[i], metadata_list[j])
            effective_score = sim_score + boost
            
            if is_exact or effective_score >= min_similarity or len(shared_parties) > 0:
                candidate_pairs.append({
                    "idx1": i,
                    "idx2": j,
                    "id1": inc1.get("incident_id"),
                    "id2": inc2.get("incident_id"),
                    "title1": inc1.get("title"),
                    "title2": inc2.get("title"),
                    "similarity": round(sim_score, 4),
                    "effective_score": round(effective_score, 4),
                    "is_exact": is_exact,
                    "shared_parties": list(shared_parties)
                })
                
    return candidate_pairs, tfidf_vectors

# ==============================================================================
# STEP 2B: SEMANTIC EMBEDDING CACHE & HYBRID SIMILARITY HELPERS
# ==============================================================================

def build_embedding_text(inc: Dict[str, Any]) -> str:
    """Constructs concise natural-language text for semantic embedding."""
    title = str(inc.get("title") or "").strip()
    summary = str(inc.get("summary") or "").strip()
    parties = ", ".join(
        str(p).strip() for p in (inc.get("affected_parties") or []) if str(p).strip()
    )
    scope = ", ".join(
        str(g).strip() for g in (inc.get("geographic_scope") or []) if str(g).strip()
    )
    parts = [p for p in (title, summary) if p]
    if parties:
        parts.append(f"Parties: {parties}")
    if scope:
        parts.append(f"Scope: {scope}")
    return "\n".join(parts)[:1800]


def _embedding_content_hash(text: str) -> str:
    """Returns a 16-character SHA-256 prefix hash for cache invalidation."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


def _resolve_embeddings_cache_path(embeddings_cache_path: Optional[str] = None) -> str:
    """Resolves the persistent embeddings cache path (explicit param > env var > default config path)."""
    if embeddings_cache_path is not None:
        return str(embeddings_cache_path)
    env_path = os.environ.get("EMBEDDINGS_CACHE_PATH", "").strip()
    if env_path:
        return env_path
    return DEFAULT_EMBEDDINGS_CACHE_PATH


def _normalize_dense_vector(vec: Any) -> Optional[List[float]]:
    """Validates, L2-normalizes, and rounds a dense embedding vector to 4 decimal places."""
    if not isinstance(vec, (list, tuple)) or not vec:
        return None
    floats: List[float] = []
    norm_sq = 0.0
    for val in vec:
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        floats.append(f)
        norm_sq += f * f
    norm = math.sqrt(norm_sq)
    if norm <= 1e-12:
        return None
    return [round(f / norm, 4) for f in floats]


def _dense_dot_product(vec1: Sequence[float], vec2: Sequence[float]) -> float:
    """Computes dot product between two equal-length normalized dense vectors."""
    return sum(a * b for a, b in zip(vec1, vec2))


def compute_embedding_mean(
    vectors: Sequence[Optional[List[float]]],
    dim: int,
) -> Tuple[Optional[List[float]], int, float]:
    """Computes the raw element-wise corpus mean vector mu, valid vector count, and L2 norm ||mu||_2."""
    if dim <= 0 or not vectors:
        return None, 0, 0.0
    acc = [0.0] * dim
    count = 0
    for vec in vectors:
        if not isinstance(vec, (list, tuple)) or len(vec) != dim:
            continue
        row_floats: List[float] = []
        valid_row = True
        for val in vec:
            try:
                f = float(val)
            except (TypeError, ValueError):
                valid_row = False
                break
            if not math.isfinite(f):
                valid_row = False
                break
            row_floats.append(f)
        if not valid_row:
            continue
        for k in range(dim):
            acc[k] += row_floats[k]
        count += 1
    if count == 0:
        return None, 0, 0.0
    mean_vec = [val / count for val in acc]
    mean_norm = math.sqrt(sum(val * val for val in mean_vec))
    return mean_vec, count, mean_norm


def center_and_normalize_vector(
    vec: Optional[Sequence[float]],
    mean_vec: Optional[Sequence[float]],
) -> Optional[List[float]]:
    """Subtracts mean_vec from vec and re-normalizes to unit L2 length (returns None on zero/invalid norm)."""
    if not isinstance(vec, (list, tuple)) or not isinstance(mean_vec, (list, tuple)):
        return None
    if not vec or len(vec) != len(mean_vec):
        return None
    centered = [float(a) - float(b) for a, b in zip(vec, mean_vec)]
    return _normalize_dense_vector(centered)


def load_embeddings_cache(
    cache_path: str,
    expected_model: str = DEFAULT_EMBEDDING_MODEL,
    expected_dim: int = DEFAULT_EMBEDDING_DIM,
) -> Dict[str, Dict[str, Any]]:
    """
    Loads persistent incident embeddings cache from disk.
    Recovers cleanly to an empty dict on missing, unreadable, corrupt, or schema-mismatched files.
    """
    if not cache_path or not os.path.exists(cache_path):
        return {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return {}

    if not isinstance(payload, dict):
        return {}
    if payload.get("model") != expected_model:
        return {}
    try:
        cached_dim = int(payload.get("dim", 0))
    except (TypeError, ValueError):
        return {}
    if cached_dim != expected_dim:
        return {}

    raw_entries = payload.get("entries")
    if not isinstance(raw_entries, dict):
        return {}

    clean_entries: Dict[str, Dict[str, Any]] = {}
    for inc_id, entry in raw_entries.items():
        if not isinstance(inc_id, str) or not inc_id.strip() or not isinstance(entry, dict):
            continue
        h = entry.get("hash")
        vec = entry.get("vec")
        if not isinstance(h, str) or not h or not isinstance(vec, list) or len(vec) != expected_dim:
            continue
        norm_vec = _normalize_dense_vector(vec)
        if norm_vec is not None and len(norm_vec) == expected_dim:
            clean_entries[inc_id] = {"hash": h, "vec": norm_vec}
    return clean_entries


def save_embeddings_cache(
    cache_path: str,
    entries: Dict[str, Dict[str, Any]],
    model: str = DEFAULT_EMBEDDING_MODEL,
    dim: int = DEFAULT_EMBEDDING_DIM,
) -> bool:
    """
    Atomically persists incident embeddings cache via temp file + os.replace.
    Returns True on success, False if the destination path is unwritable.
    """
    if not cache_path:
        return False

    clean_entries: Dict[str, Dict[str, Any]] = {}
    for inc_id, entry in entries.items():
        if not isinstance(inc_id, str) or not inc_id.strip() or not isinstance(entry, dict):
            continue
        h = entry.get("hash")
        vec = entry.get("vec")
        if not isinstance(h, str) or not h or not isinstance(vec, list) or len(vec) != dim:
            continue
        clean_entries[inc_id] = {
            "hash": h,
            "vec": [round(float(x), 4) for x in vec],
        }

    payload = {
        "model": model,
        "dim": dim,
        "entries": clean_entries,
    }

    parent_dir = os.path.dirname(os.path.abspath(cache_path))
    tmp_path: Optional[str] = None
    try:
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent_dir or None,
            prefix=".emb_cache_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(payload, tmp, separators=(",", ":"))
            tmp.flush()
        os.replace(tmp_path, cache_path)
        return True
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False


def _extract_concise_first_sentence(
    summary: str, fallback_title: str = "", max_len: int = 240
) -> str:
    """Deterministically builds a concise single-sentence summary_delta from Report B."""
    raw = re.sub(r"\s+", " ", str(summary or "")).strip()
    if not raw:
        raw = re.sub(r"\s+", " ", str(fallback_title or "")).strip()
    if not raw:
        return ""
    match = re.match(r"^(.+?[.!?])(?:\s+|$)", raw)
    sentence = match.group(1).strip() if match else raw
    if len(sentence) > max_len:
        sentence = sentence[: max_len - 3].rstrip(" ,;:") + "..."
    elif sentence[-1] not in ".!?":
        sentence += "."
    return sentence


def _local_parse_noul_answer(
    answers: Optional[Dict[str, Any]], key: str, default: float = 0.0
) -> Tuple[float, float]:
    """Local fallback parser when llm_gateway.parse_noul_answer is absent in isolated mocks."""
    if not isinstance(answers, dict):
        return default, 0.0
    entry = answers.get(key)
    if not isinstance(entry, dict):
        return default, 0.0
    try:
        prob = max(0.0, min(1.0, float(entry.get("noul", default))))
    except (TypeError, ValueError):
        return default, 0.0
    try:
        conf = max(0.0, min(1.0, float(entry.get("confidence", prob))))
    except (TypeError, ValueError):
        conf = prob
    return prob, conf


def _local_parse_choice_answer(
    answers: Optional[Dict[str, Any]],
    key: str,
    allowed_values: Sequence[str],
    default: str = "",
) -> Tuple[str, float]:
    """Local fallback parser when llm_gateway.parse_choice_answer is absent in isolated mocks."""
    if not isinstance(answers, dict):
        return default, 0.0
    entry = answers.get(key)
    if not isinstance(entry, dict):
        return default, 0.0
    allowed_set = set(allowed_values)
    choice = entry.get("choice")
    if isinstance(choice, str) and choice in allowed_set:
        try:
            conf = max(0.0, min(1.0, float(entry.get("confidence", 0.0))))
        except (TypeError, ValueError):
            conf = 0.0
        return choice, conf
    probs = entry.get("probabilities")
    if isinstance(probs, dict):
        best_key = ""
        best_val = -1.0
        for k, v in probs.items():
            if k in allowed_set:
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if fv > best_val:
                    best_val = fv
                    best_key = k
        if best_key:
            return best_key, max(0.0, min(1.0, best_val))
    return default, 0.0


# ==============================================================================
# STEP 3: TOP-K RERANKING & TARGETED LLM VERIFICATION
# ==============================================================================

def verify_candidate_pair_llm(
    inc1: Dict[str, Any],
    inc2: Dict[str, Any],
    api_key: str = "",
    deadline_monotonic: Optional[float] = None,
) -> Tuple[bool, float, str, Dict[str, Any]]:
    """
    Targeted LLM verification for high-probability candidate pairs.
    Primary path: Gemini Decisions API (`gemini-decision-1`) evaluating `is_same_incident`,
    `evolution_type`, and `milestone_phase` in 1 call.
    Fallback path: Generative Flash-Lite/Flash JSON verification via `PREFERRED_MODELS_DEDUP`.
    Returns (is_same_incident: bool, confidence: float, reasoning: str, milestone_info: Dict[str, Any]).
    """
    default_milestone = {"evolution_type": "redundant_copy", "milestone_phase": "follow_up", "summary_delta": ""}
    if not api_key:
        return False, 0.0, "No API key", default_milestone

    alleged_date_1 = inc1.get('alleged_incident_date') or 'Not specified (use publication date)'
    alleged_date_2 = inc2.get('alleged_incident_date') or 'Not specified (use publication date)'

    decision_enabled_fn = getattr(llm_gateway, "is_decision_api_enabled", None)
    call_decision_fn = getattr(llm_gateway, "call_decision_model", None)
    parse_noul_fn = getattr(llm_gateway, "parse_noul_answer", None)
    parse_choice_fn = getattr(llm_gateway, "parse_choice_answer", None)

    if callable(call_decision_fn) and (
        decision_enabled_fn() if callable(decision_enabled_fn) else True
    ):
        decision_input = (
            f"REPORT A:\n"
            f"Title: {str(inc1.get('title', '') or '')[:300]}\n"
            f"Summary: {str(inc1.get('summary', '') or '')[:1200]}\n"
            f"Article Publication Date: {inc1.get('date', '')}\n"
            f"Alleged Incident Event Date: {alleged_date_1}\n"
            f"Affected Parties: {inc1.get('affected_parties', [])}\n\n"
            f"REPORT B:\n"
            f"Title: {str(inc2.get('title', '') or '')[:300]}\n"
            f"Summary: {str(inc2.get('summary', '') or '')[:1200]}\n"
            f"Article Publication Date: {inc2.get('date', '')}\n"
            f"Alleged Incident Event Date: {alleged_date_2}\n"
            f"Affected Parties: {inc2.get('affected_parties', [])}"
        )
        dec_model = str(getattr(llm_gateway, "DEFAULT_DECISION_MODEL", "gemini-decision-1"))
        try:
            answers, _dec_used_model, _dec_err = call_decision_fn(
                decision_input,
                DEDUP_DECIDER_QUESTIONS,
                api_key or "",
                model=dec_model,
                timeout_sec=10.0,
                deadline_monotonic=deadline_monotonic,
                allow_all_open_wait=True,
            )
        except Exception:
            answers = None
        if isinstance(answers, dict) and answers:
            noul_parser = parse_noul_fn if callable(parse_noul_fn) else _local_parse_noul_answer
            choice_parser = parse_choice_fn if callable(parse_choice_fn) else _local_parse_choice_answer

            p_same, _conf_same = noul_parser(answers, "is_same_incident", default=0.0)
            default_evo = (
                "new_milestone"
                if inc1.get("date") != inc2.get("date")
                else "redundant_copy"
            )
            evo_type, _evo_conf = choice_parser(
                answers, "evolution_type", ALLOWED_EVOLUTION_TYPES, default=default_evo
            )
            phase, _phase_conf = choice_parser(
                answers, "milestone_phase", ALLOWED_MILESTONE_PHASES, default="follow_up"
            )

            is_same = p_same >= DECIDER_SAME_INCIDENT_THRESHOLD
            confidence = round(float(p_same), 4)
            summary_delta = _extract_concise_first_sentence(
                inc2.get("summary", ""), fallback_title=inc2.get("title", "")
            )
            reasoning = f"Decider match={p_same:.2f} (phase={phase})"
            m_info = {
                "evolution_type": evo_type,
                "milestone_phase": phase,
                "summary_delta": summary_delta,
            }
            return is_same, confidence, reasoning, m_info

    prompt = f"""Compare Report A and Report B below and determine if they describe the EXACT SAME underlying real-world AI incident or event.

REPORT A:
Title: {inc1.get('title', '')}
Summary: {inc1.get('summary', '')}
Article Publication Date: {inc1.get('date', '')}
Alleged Incident Event Date: {alleged_date_1}
Affected Parties: {inc1.get('affected_parties', [])}

REPORT B:
Title: {inc2.get('title', '')}
Summary: {inc2.get('summary', '')}
Article Publication Date: {inc2.get('date', '')}
Alleged Incident Event Date: {alleged_date_2}
Affected Parties: {inc2.get('affected_parties', [])}

Instructions:
1. Return is_same_incident: true ONLY if Report A and Report B describe the exact same underlying real-world incident.
2. Reporting Date vs Event Date: "Article Publication Date" merely reflects when news outlets published an article. A follow-up investigation, court settlement, government audit, or retrospective report published weeks or months later about the same real-world incident is STILL the same incident. Do NOT treat different publication dates as different incidents if the underlying core event, victim, or technology failure is the same.
3. Evolving Media Attribution: News reporting evolves over time. Earlier articles may name a general campaign, parent agency, or contractor, while later articles name a specific Super PAC, subsidiary agency, or specific perpetrator. If they describe the same real-world event or action against the same targets, return is_same_incident: true.
4. Coordinated Campaigns & Viral Hoax Trends: If two reports describe the same named viral AI hoax/meme trend or coordinated cyberattack wave unfolding across multiple locations within days of each other, return is_same_incident: true.
5. Return is_same_incident: false ONLY if they describe genuinely different lawsuits, different crimes, or distinct technical vulnerabilities—even if they involve the same company.
6. If is_same_incident is true, classify the evolution between the reports:
   - "evolution_type": "new_milestone" if Report B brings later developments, technical details, root causes, investigation updates, legal actions, or new dates. Use "redundant_copy" if Report B is virtually identical syndicate copy from the same time.
   - "milestone_phase": One of: "initial_report", "technical_disclosure", "impact_escalation", "investigation", "regulatory_action", "legal_settlement", "remediation", "follow_up".
   - "summary_delta": 1-2 concise sentences IN ENGLISH summarizing the NEW insight or development that Report B provides beyond Report A (translate into English if Report B is in another language).

Respond strictly in valid JSON format:
{{
  "is_same_incident": true or false,
  "confidence": 0.95,
  "evolution_type": "new_milestone" or "redundant_copy",
  "milestone_phase": "technical_disclosure",
  "summary_delta": "<1-2 concise sentences describing new developments>",
  "reasoning": "Short English explanation focusing on whether the real-world event is identical."
}}"""

    global _WORKING_DEDUP_MODEL
    data, used_model, _last_error = llm_gateway.generate_json_with_fallback(
        prompt,
        list(PREFERRED_MODELS_DEDUP),
        api_key or "",
        timeout_ms=12000,
        working_model=_WORKING_DEDUP_MODEL,
        client_factory=lambda key: llm_gateway.get_thread_genai_client(
            key, genai_module=genai if HAS_GENAI else None
        ),
        has_genai=HAS_GENAI,
        deadline_monotonic=deadline_monotonic,
        allow_all_open_wait=True,
        expect_list=False,
    )
    if isinstance(data, dict) and data:
        is_same = bool(data.get("is_same_incident", False))
        confidence = float(data.get("confidence", 0.90))
        reasoning = str(data.get("reasoning", ""))
        m_info = {
            "evolution_type": data.get(
                "evolution_type",
                "new_milestone" if inc1.get("date") != inc2.get("date") else "redundant_copy",
            ),
            "milestone_phase": data.get("milestone_phase", "follow_up"),
            "summary_delta": data.get("summary_delta", ""),
        }
        if used_model:
            _WORKING_DEDUP_MODEL = used_model
        return is_same, confidence, reasoning, m_info

    return False, 0.0, "LLM call failed", default_milestone


def _resolve_effective_api_key(api_key: Optional[str]) -> str:
    """Resolves effective Gemini API key while treating explicit `api_key=''` as strictly offline."""
    if api_key is None:
        return os.environ.get("GEMINI_API_KEY", "").strip()
    return str(api_key).strip()


def _atomic_write_json(target_path: str, payload: Any) -> str:
    """Atomically serializes JSON to `target_path` via a sibling temp file and `os.replace`."""
    abs_path = os.path.abspath(target_path)
    parent_dir = os.path.dirname(abs_path) or "."
    os.makedirs(parent_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix="aiim_json_", suffix=".tmp", dir=parent_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_f:
            json.dump(payload, tmp_f, indent=2, ensure_ascii=False)
            tmp_f.write("\n")
        os.replace(tmp_path, abs_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    return abs_path


def _extract_failure_mode_text(record: Dict[str, Any]) -> str:
    """Returns whichever non-empty failure_mode / causal_failure_mode field exists on `record`."""
    tax = record.get("taxonomy")
    tax_fm = tax.get("failure_mode") if isinstance(tax, dict) else ""
    tax_causal = tax.get("causal_failure_mode") if isinstance(tax, dict) else ""
    return str(
        record.get("failure_mode")
        or record.get("causal_failure_mode")
        or tax_fm
        or tax_causal
        or ""
    ).strip()


def _top_level_translation_candidates(record: Dict[str, Any]) -> List[Any]:
    """Collects every top-level user-facing string (scalars, taxonomy subfields, scope/party lists)."""
    tax = record.get("taxonomy") if isinstance(record.get("taxonomy"), dict) else {}
    candidates: List[Any] = [
        record.get("title"),
        record.get("summary"),
        record.get("failure_mode"),
        record.get("causal_failure_mode"),
        record.get("root_cause_subtype"),
        tax.get("failure_mode"),
        tax.get("causal_failure_mode"),
        tax.get("root_cause_subtype"),
    ]
    for list_field in ("geographic_scope", "affected_parties"):
        vals = record.get(list_field)
        if isinstance(vals, list):
            candidates.extend(vals)
    return candidates


def record_needs_english_translation(record: Dict[str, Any]) -> bool:
    """Returns True when any user-facing text field or timeline milestone contains non-English text."""
    if not isinstance(record, dict):
        return False
    if any(is_likely_non_english_text(val) for val in _top_level_translation_candidates(record) if val):
        return True
    for milestone in record.get("timeline") or []:
        if not isinstance(milestone, dict):
            continue
        if is_likely_non_english_text(milestone.get("title") or "") or is_likely_non_english_text(
            milestone.get("summary_delta") or ""
        ):
            return True
    return False


def ensure_english_incident_fields(
    record: Dict[str, Any],
    api_key: Optional[str] = "",
    *,
    deadline_monotonic: Optional[float] = None,
) -> Tuple[Dict[str, Any], bool]:
    """
    Translates any non-English user-facing fields (`title`, `summary`, `failure_mode`,
    `root_cause_subtype`, `geographic_scope`, `affected_parties`, and `timeline` items)
    strictly into fluent English while leaving `source_urls`, IDs, dates, and enums intact.
    Returns `(updated_record, did_translate)`.
    """
    if not isinstance(record, dict) or not record_needs_english_translation(record):
        return record, False

    effective_key = _resolve_effective_api_key(api_key)
    if not effective_key:
        return record, False
    if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) < 2.0:
        return record, False

    tax = record.get("taxonomy") if isinstance(record.get("taxonomy"), dict) else {}
    top_needs_translation = any(
        is_likely_non_english_text(v) for v in _top_level_translation_candidates(record) if v
    )

    payload_to_translate: Dict[str, Any] = {}
    if top_needs_translation:
        payload_to_translate["title"] = str(record.get("title") or "")
        payload_to_translate["summary"] = str(record.get("summary") or "")
        fm_val = _extract_failure_mode_text(record)
        if fm_val:
            payload_to_translate["failure_mode"] = fm_val
        rc_val = str(record.get("root_cause_subtype") or tax.get("root_cause_subtype") or "").strip()
        if rc_val:
            payload_to_translate["root_cause_subtype"] = rc_val
        if isinstance(record.get("geographic_scope"), list) and record.get("geographic_scope"):
            payload_to_translate["geographic_scope"] = list(record.get("geographic_scope") or [])
        if isinstance(record.get("affected_parties"), list) and record.get("affected_parties"):
            payload_to_translate["affected_parties"] = list(record.get("affected_parties") or [])

    timeline_indices: List[int] = []
    timeline_payload: List[Dict[str, str]] = []
    raw_timeline = record.get("timeline") or []
    if isinstance(raw_timeline, list):
        for idx, item in enumerate(raw_timeline):
            if not isinstance(item, dict):
                continue
            m_title = str(item.get("title") or "")
            m_delta = str(item.get("summary_delta") or "")
            if is_likely_non_english_text(m_title) or is_likely_non_english_text(m_delta):
                timeline_indices.append(idx)
                timeline_payload.append({"index": idx, "title": m_title, "summary_delta": m_delta})
    if timeline_payload:
        payload_to_translate["timeline_items"] = timeline_payload

    if not payload_to_translate:
        return record, False

    prompt = (
        "You are an expert technical translator for an English-language AI safety incident database.\n"
        "Translate ALL text values in the JSON payload below into accurate, fluent, neutral English. "
        "Keep proper organization/person names recognizable (fix obvious encoding/token glitches like 'Sc姆' -> 'Scam'), "
        "normalize country/location names to standard English (e.g., Estonia, Brazil, Taiwan, France), "
        "and preserve the exact JSON structure and any `timeline_items[*].index` values.\n\n"
        f"INPUT JSON:\n{json.dumps(payload_to_translate, ensure_ascii=False, indent=2)}\n\n"
        "Return ONLY valid JSON with the exact same keys."
    )

    translated, _used_model, _err = llm_gateway.generate_json_with_fallback(
        prompt,
        list(PREFERRED_MODELS_DEDUP),
        effective_key,
        timeout_ms=15000,
        client_factory=lambda key: llm_gateway.get_thread_genai_client(
            key, genai_module=genai if HAS_GENAI else None
        ),
        has_genai=HAS_GENAI,
        deadline_monotonic=deadline_monotonic,
        allow_all_open_wait=True,
        expect_list=False,
    )
    if not isinstance(translated, dict) or not translated:
        return record, False

    updated = dict(record)
    changed = False
    if top_needs_translation:
        for field in ("title", "summary", "failure_mode", "root_cause_subtype"):
            new_val = str(translated.get(field) or "").strip()
            if new_val and (field in record or field in payload_to_translate):
                updated[field] = new_val
                changed = True
        if "causal_failure_mode" in record and str(translated.get("failure_mode") or "").strip():
            updated["causal_failure_mode"] = str(translated.get("failure_mode") or "").strip()
        if isinstance(tax, dict) and tax:
            updated_tax = dict(tax)
            new_fm = str(translated.get("failure_mode") or "").strip()
            if "failure_mode" in tax and new_fm:
                updated_tax["failure_mode"] = new_fm
            if "causal_failure_mode" in tax and new_fm:
                updated_tax["causal_failure_mode"] = new_fm
                changed = True
            if "root_cause_subtype" in tax and str(translated.get("root_cause_subtype") or "").strip():
                updated_tax["root_cause_subtype"] = str(translated.get("root_cause_subtype") or "").strip()
            updated["taxonomy"] = updated_tax
        for list_field in ("geographic_scope", "affected_parties"):
            t_list = translated.get(list_field)
            if isinstance(t_list, list) and t_list and all(isinstance(x, str) and x.strip() for x in t_list):
                updated[list_field] = [x.strip() for x in t_list]
                changed = True

    if timeline_indices and isinstance(raw_timeline, list):
        t_items = translated.get("timeline_items")
        by_idx: Dict[int, Dict[str, Any]] = {}
        if isinstance(t_items, list):
            for entry in t_items:
                if isinstance(entry, dict) and isinstance(entry.get("index"), int):
                    by_idx[entry["index"]] = entry
        new_timeline = [dict(m) if isinstance(m, dict) else m for m in raw_timeline]
        for idx in timeline_indices:
            tr_entry = by_idx.get(idx)
            if not tr_entry or not isinstance(new_timeline[idx], dict):
                continue
            new_t = str(tr_entry.get("title") or "").strip()
            new_sd = str(tr_entry.get("summary_delta") or "").strip()
            if new_t:
                new_timeline[idx]["title"] = new_t
                changed = True
            if new_sd:
                new_timeline[idx]["summary_delta"] = new_sd
                changed = True
        if changed:
            updated["timeline"] = new_timeline

    return (updated, True) if changed else (record, False)


def _translate_quick_merge_milestone_to_english(
    incoming: Dict[str, Any],
    milestone_info: Dict[str, Any],
    *,
    api_key: str,
    deadline_monotonic: Optional[float] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """
    Translates a pre-Stage-3 quick-merge `incoming` title and `summary_delta` to English
    when foreign-language text is detected so timeline cards stay strictly English while
    preserving the original foreign `source_urls`.
    """
    cand_rec = dict(incoming)
    m_info = dict(milestone_info)
    title_val = str(cand_rec.get("title") or "")
    delta_val = str(m_info.get("summary_delta") or "")
    if not (is_likely_non_english_text(title_val) or is_likely_non_english_text(delta_val)):
        return cand_rec, m_info

    effective_key = _resolve_effective_api_key(api_key)
    if not effective_key or (deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) < 2.0):
        return cand_rec, m_info

    prompt = (
        "Translate the following news headline and 1-sentence incident summary into concise, fluent English. "
        "Keep proper names accurate.\n\n"
        f"{json.dumps({'title': title_val, 'summary_delta': delta_val}, ensure_ascii=False)}\n\n"
        'Return ONLY valid JSON: {"title": "<English title>", "summary_delta": "<English summary>"}'
    )
    translated, _used_model, _err = llm_gateway.generate_json_with_fallback(
        prompt,
        list(PREFERRED_MODELS_DEDUP),
        effective_key,
        timeout_ms=12000,
        client_factory=lambda key: llm_gateway.get_thread_genai_client(
            key, genai_module=genai if HAS_GENAI else None
        ),
        has_genai=HAS_GENAI,
        deadline_monotonic=deadline_monotonic,
        allow_all_open_wait=True,
        expect_list=False,
    )
    if isinstance(translated, dict):
        new_title = str(translated.get("title") or "").strip()
        new_delta = str(translated.get("summary_delta") or "").strip()
        if new_title:
            cand_rec["title"] = new_title
        if new_delta:
            m_info["summary_delta"] = new_delta
    return cand_rec, m_info

# ==============================================================================
# STEP 4: UNION-FIND CLUSTERING & SINGLE-PASS DATASET CONSOLIDATION
# ==============================================================================

class UnionFind:
    """Disjoint-Set / Union-Find data structure for grouping connected duplicates."""
    def __init__(self, size: int):
        self.parent = list(range(size))
        
    def find(self, i: int) -> int:
        if self.parent[i] == i:
            return i
        self.parent[i] = self.find(self.parent[i])
        return self.parent[i]
        
    def union(self, i: int, j: int):
        root_i = self.find(i)
        root_j = self.find(j)
        if root_i != root_j:
            self.parent[root_j] = root_i

def _prepare_catalog_embeddings_for_consolidation(
    catalog: Sequence[Dict[str, Any]],
    api_key: str,
    *,
    embeddings_cache_path: Optional[str],
    backfill_embeddings: bool,
    backfill_cap: int,
    deadline_monotonic: Optional[float],
) -> Tuple[List[Optional[List[float]]], Dict[str, Dict[str, Any]], bool, str, str, int, str]:
    """
    Loads cached dense embeddings for an existing incident catalog, optionally backfills missing
    vectors within deadline, and applies corpus mean-centering when n >= MIN_CENTERING_CORPUS_SIZE.
    """
    embed_fn = getattr(llm_gateway, "embed_texts_with_fallback", None)
    embed_enabled_fn = getattr(llm_gateway, "is_semantic_embeddings_enabled", None)
    embed_model = str(getattr(llm_gateway, "DEFAULT_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL))
    embed_dim = int(getattr(llm_gateway, "DEFAULT_EMBEDDING_DIM", DEFAULT_EMBEDDING_DIM))
    resolved_cache_path = _resolve_embeddings_cache_path(embeddings_cache_path)

    effective_api_key = (api_key or "").strip()
    cache_requested = bool(effective_api_key or embeddings_cache_path is not None)
    embeddings_enabled = bool(
        cache_requested
        and callable(embed_fn)
        and (embed_enabled_fn() if callable(embed_enabled_fn) else True)
    )
    n_items = len(catalog)
    if not embeddings_enabled:
        return [None] * n_items, {}, False, resolved_cache_path, embed_model, embed_dim, "off (disabled)"

    embeddings_cache = load_embeddings_cache(
        resolved_cache_path,
        expected_model=embed_model,
        expected_dim=embed_dim,
    )
    raw_embeddings: List[Optional[List[float]]] = [None] * n_items
    cached_hits = 0
    uncached: List[Tuple[str, int, str, str, str]] = []

    for idx, inc in enumerate(catalog):
        inc_id = str(inc.get("incident_id") or "").strip()
        emb_text = build_embedding_text(inc)
        content_hash = _embedding_content_hash(emb_text)
        cached_entry = embeddings_cache.get(inc_id) if inc_id else None
        if cached_entry and cached_entry.get("hash") == content_hash:
            raw_embeddings[idx] = cached_entry["vec"]
            cached_hits += 1
        elif emb_text:
            uncached.append((str(inc.get("date") or ""), idx, inc_id, emb_text, content_hash))

    cache_dirty = False
    newly_embedded = 0
    to_backfill: List[Tuple[str, int, str, str, str]] = []
    if backfill_embeddings and effective_api_key and uncached:
        uncached.sort(key=lambda item: item[0], reverse=True)
        to_backfill = uncached[: max(0, int(backfill_cap))]
        remaining = (deadline_monotonic - time.monotonic()) if deadline_monotonic is not None else 90.0
        if to_backfill and remaining > 3.0:
            embed_budget = min(remaining * 0.45, 90.0)
            embed_deadline = time.monotonic() + max(embed_budget, 2.0)
            try:
                raw_vecs = embed_fn(
                    [item[3] for item in to_backfill],
                    effective_api_key,
                    model=embed_model,
                    output_dimensionality=embed_dim,
                    task_type="SEMANTIC_SIMILARITY",
                    deadline_monotonic=embed_deadline,
                )
            except Exception:
                raw_vecs = []
            if isinstance(raw_vecs, list) and len(raw_vecs) == len(to_backfill):
                for offset, (_dt, idx, inc_id, _txt, c_hash) in enumerate(to_backfill):
                    norm_vec = _normalize_dense_vector(raw_vecs[offset])
                    if norm_vec is not None and len(norm_vec) == embed_dim:
                        raw_embeddings[idx] = norm_vec
                        newly_embedded += 1
                        if inc_id:
                            embeddings_cache[inc_id] = {"hash": c_hash, "vec": norm_vec}
                            cache_dirty = True

    corpus_mean, mean_count, mean_norm = compute_embedding_mean(raw_embeddings, embed_dim)
    if corpus_mean is not None and mean_count >= MIN_CENTERING_CORPUS_SIZE:
        scoring_embeddings = [
            center_and_normalize_vector(v, corpus_mean) if v is not None else None
            for v in raw_embeddings
        ]
        centering_status = f"on (n={mean_count}, ||mu||={mean_norm:.2f})"
    else:
        scoring_embeddings = list(raw_embeddings)
        centering_status = f"off (n={mean_count}<{MIN_CENTERING_CORPUS_SIZE})"

    print(
        f"  [CATALOG SWEEP EMBEDDINGS] Cached: {cached_hits}/{n_items} | "
        f"Computed: {newly_embedded}/{len(to_backfill)} | Centering: {centering_status}"
    )
    return scoring_embeddings, embeddings_cache, cache_dirty, resolved_cache_path, embed_model, embed_dim, centering_status


def consolidate_dataset_hybrid(
    incidents: List[Dict[str, Any]],
    api_key: str = "",
    max_k_candidates: int = 3,
    *,
    min_candidate_score: float = 0.28,
    embeddings_cache_path: Optional[str] = None,
    backfill_embeddings: bool = False,
    backfill_cap: int = 300,
    save_cache: bool = False,
    time_budget_sec: Optional[float] = None,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    """
    4-Step Hybrid Catalog Consolidation Pipeline:
    Step 1: Exact Fingerprinting & URL/Title Match (0 LLM Calls)
    Step 2: Mean-Centered Semantic Embeddings + TF-IDF Hybrid Pairwise Scoring via `_score_candidate_against_pool`
    Step 3: Global Score-Ranked Top-K Targeted LLM Verification (`gemini-decision-1` + fallback)
    Step 4: Deterministic Union-Find Transitive Clustering, Single Synthesis Merge & Cache Pruning
    """
    if not incidents:
        return []

    catalog = [dict(inc) for inc in incidents if isinstance(inc, dict)]
    N = len(catalog)
    if N == 0:
        return []

    # Respect explicit api_key="" as strictly offline even when GEMINI_API_KEY is in os.environ
    effective_api_key = (api_key or "").strip()
    start_mono = time.monotonic()
    has_budget = time_budget_sec is not None and time_budget_sec > 0
    deadline_monotonic = (start_mono + float(time_budget_sec)) if has_budget else None

    uf = UnionFind(N)
    exact_match_count = 0
    url_to_first_idx: Dict[str, int] = {}
    title_to_first_idx: Dict[str, int] = {}

    for idx, inc in enumerate(catalog):
        for u in get_normalized_url_set(inc):
            if u in url_to_first_idx:
                uf.union(url_to_first_idx[u], idx)
                exact_match_count += 1
            else:
                url_to_first_idx[u] = idx
        norm_t = normalize_text(inc.get("title", ""))
        if norm_t:
            if norm_t in title_to_first_idx:
                uf.union(title_to_first_idx[norm_t], idx)
                exact_match_count += 1
            else:
                title_to_first_idx[norm_t] = idx

    (
        scoring_embeddings,
        embeddings_cache,
        cache_dirty,
        resolved_cache_path,
        embed_model,
        embed_dim,
        _centering_status,
    ) = _prepare_catalog_embeddings_for_consolidation(
        catalog,
        effective_api_key,
        embeddings_cache_path=embeddings_cache_path,
        backfill_embeddings=bool(backfill_embeddings and not dry_run),
        backfill_cap=backfill_cap,
        deadline_monotonic=deadline_monotonic,
    )

    corpus_list = [build_incident_corpus(inc) for inc in catalog]
    canonical_vectors, _idf, _total_docs = build_tfidf_index(corpus_list)
    canonical_terms = [set(v.keys()) for v in canonical_vectors]
    canonical_meta = [extract_incident_entity_metadata(inc) for inc in catalog]

    top_k = max(1, int(max_k_candidates))
    ranked_pairs_map: Dict[Tuple[int, int], Tuple[float, Set[str]]] = {}
    for i in range(N):
        root_i = uf.find(i)
        matches = _score_candidate_against_pool(
            canonical_vectors[i],
            canonical_terms[i],
            canonical_meta[i],
            scoring_embeddings[i],
            catalog,
            canonical_vectors,
            canonical_terms,
            canonical_meta,
            scoring_embeddings,
        )
        added_for_i = 0
        for eff_score, j, _target_inc, shared_entities in matches:
            if j == i or uf.find(j) == root_i:
                continue
            if eff_score < min_candidate_score and not (
                shared_entities and eff_score >= 0.20 and min_candidate_score <= 0.28
            ):
                continue
            pair_key = (min(i, j), max(i, j))
            prev = ranked_pairs_map.get(pair_key)
            if prev is None or eff_score > prev[0]:
                ranked_pairs_map[pair_key] = (eff_score, shared_entities)
            added_for_i += 1
            if added_for_i >= top_k:
                break

    ranked_pairs = sorted(
        ((score, a, b, shared) for (a, b), (score, shared) in ranked_pairs_map.items()),
        key=lambda item: item[0],
        reverse=True,
    )

    llm_call_count = 0
    verified_merges = 0
    pair_milestones: Dict[Tuple[int, int], Dict[str, Any]] = {}
    node_milestones: Dict[int, Dict[str, Any]] = {}

    if effective_api_key:
        for eff_score, i, j, _shared in ranked_pairs:
            if uf.find(i) == uf.find(j):
                continue
            if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) < 3.0:
                print("  [CATALOG SWEEP TIMEOUT] Approaching time budget; stopping LLM verification cleanly.")
                break

            # Present chronologically earlier incident as Report A so follow-up delta aligns with Report B
            if (str(catalog[i].get("date") or "9999-99-99"), i) <= (
                str(catalog[j].get("date") or "9999-99-99"),
                j,
            ):
                early_idx, late_idx = i, j
            else:
                early_idx, late_idx = j, i

            is_same, confidence, reasoning, milestone_info = verify_candidate_pair_llm(
                catalog[early_idx],
                catalog[late_idx],
                api_key=effective_api_key,
                deadline_monotonic=deadline_monotonic,
            )
            llm_call_count += 1
            print(
                f"    [STEP 3 LLM VERIFY] Pair ({catalog[early_idx].get('incident_id')}, {catalog[late_idx].get('incident_id')}) "
                f"| Score: {eff_score:.3f} | Match: {is_same} ({confidence:.2f}) | {reasoning}"
            )
            if is_same and confidence >= MIN_MERGE_CONFIDENCE:
                uf.union(early_idx, late_idx)
                pair_milestones[(early_idx, late_idx)] = milestone_info
                node_milestones[late_idx] = milestone_info
                verified_merges += 1
    elif dry_run and ranked_pairs:
        print(f"  [CATALOG SWEEP DRY-RUN] Offline preview of top {min(len(ranked_pairs), 20)} candidate pair(s) (no API key):")
        for eff_score, i, j, _shared in ranked_pairs[:20]:
            title_i = str(catalog[i].get("title") or "")[:45]
            title_j = str(catalog[j].get("title") or "")[:45]
            print(
                f"    - score={eff_score:.3f}: {catalog[i].get('incident_id')} [{catalog[i].get('date')}] "
                f"vs {catalog[j].get('incident_id')} [{catalog[j].get('date')}] | "
                f"{title_i} <-> {title_j}"
            )

    # Step 4: Union-Find Grouping ordered by earliest catalog appearance & chronological date inside cluster
    clusters: Dict[int, List[int]] = {}
    for idx in range(N):
        root = uf.find(idx)
        clusters.setdefault(root, []).append(idx)

    consolidated_records: List[Dict[str, Any]] = []
    for member_indices in clusters.values():
        ordered_members = sorted(
            member_indices,
            key=lambda idx: (str(catalog[idx].get("date") or "9999-99-99"), idx),
        )
        anchor_idx = ordered_members[0]
        canonical = catalog[anchor_idx]
        for m_idx in ordered_members[1:]:
            milestone_info = pair_milestones.get((anchor_idx, m_idx)) or node_milestones.get(m_idx)
            canonical = merge_duplicate_records(canonical, catalog[m_idx], milestone_info=milestone_info)
        consolidated_records.append(canonical)

    if save_cache and not dry_run and embeddings_cache and (cache_dirty or len(consolidated_records) < N):
        valid_ids = {
            str(inc.get("incident_id") or "").strip()
            for inc in consolidated_records
            if inc.get("incident_id")
        }
        pruned_cache = {k: v for k, v in embeddings_cache.items() if k in valid_ids}
        save_embeddings_cache(
            resolved_cache_path,
            pruned_cache,
            model=embed_model,
            dim=embed_dim,
        )

    print(
        f"\n[DEDUP ENGINE TELEMETRY] Initial: {N} -> Final: {len(consolidated_records)} canonical incidents "
        f"(Candidate Pairs: {len(ranked_pairs)} | Verified Merges: {verified_merges})."
    )
    print(f"[DEDUP ENGINE TELEMETRY] Exact Matches: {exact_match_count} | LLM Calls: {llm_call_count}")
    return consolidated_records

def _extract_incident_seq_num(incident_id: Optional[str]) -> int:
    """Extracts the trailing numeric sequence from an INC-YYYYMMDD-NNN identifier."""
    if not incident_id:
        return 0
    match = re.search(r"-(\d+)$", str(incident_id).strip())
    if not match:
        return 0
    try:
        return int(match.group(1))
    except ValueError:
        return 0


def _next_unique_incident_id(
    date_value: Any, existing_ids: Set[str], max_seq: int
) -> Tuple[str, int]:
    """Generates a monotonically increasing, collision-free INC-YYYYMMDD-NNN identifier."""
    raw_date = str(date_value or "").strip()
    date_prefix = re.sub(r"[^0-9]", "", raw_date)[:8]
    if len(date_prefix) != 8:
        date_prefix = datetime.now().strftime("%Y%m%d")

    seq_num = max(0, int(max_seq)) + 1
    while f"INC-{date_prefix}-{seq_num:03d}" in existing_ids:
        seq_num += 1
    new_id = f"INC-{date_prefix}-{seq_num:03d}"
    existing_ids.add(new_id)
    return new_id, seq_num


def ensure_unique_incident_ids(
    incidents: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Repairs missing or duplicate incident_id values while keeping all valid unique IDs
    and record ordering intact. Returns (repaired_records, repaired_count).
    """
    catalog = [dict(inc) for inc in incidents]
    all_ids: Set[str] = {
        str(inc.get("incident_id"))
        for inc in catalog
        if inc.get("incident_id")
    }
    max_seq = max(
        (_extract_incident_seq_num(inc.get("incident_id")) for inc in catalog),
        default=0,
    )
    claimed_ids: Set[str] = set()
    repaired_count = 0

    for inc in catalog:
        raw_id = inc.get("incident_id")
        inc_id = str(raw_id).strip() if raw_id else ""
        if not inc_id or inc_id in claimed_ids:
            new_id, max_seq = _next_unique_incident_id(inc.get("date"), all_ids, max_seq)
            inc["incident_id"] = new_id
            claimed_ids.add(new_id)
            repaired_count += 1
        else:
            inc["incident_id"] = inc_id
            claimed_ids.add(inc_id)

    return catalog, repaired_count


def _is_high_confidence_fallback_match(
    eff_score: float,
    new_meta: Dict[str, Any],
    target_meta: Dict[str, Any],
    shared_entities: Set[str],
) -> bool:
    """
    Deterministic high-confidence fallback matcher used only when Stage-4 LLM verification
    fails ("LLM call failed"). Requires eff_score >= 0.75, no conflicting distinct entities
    or vendors, and either >= 1 shared entity or identical normalized vendor within 3 days.
    """
    if eff_score < 0.75:
        return False

    tokens1 = new_meta["tokens"]
    tokens2 = target_meta["tokens"]
    has_entity_overlap = bool(
        (tokens1 & tokens2)
        or (new_meta["long_tokens"] & target_meta["words"])
        or (target_meta["long_tokens"] & new_meta["words"])
    )
    if tokens1 and tokens2 and not has_entity_overlap:
        return False

    vendors1 = new_meta["all_p"] & MAJOR_AI_VENDORS
    vendors2 = target_meta["all_p"] & MAJOR_AI_VENDORS
    if vendors1 and vendors2 and vendors1.isdisjoint(vendors2):
        return False

    if len(shared_entities) >= 1:
        return True

    if vendors1 and vendors1 == vendors2:
        d1 = new_meta["dt"]
        d2 = target_meta["dt"]
        if d1 is not None and d2 is not None and abs((d1 - d2).days) <= 3:
            return True

    return False


def _score_candidate_against_pool(
    cand_vec: Dict[str, float],
    cand_terms: Set[str],
    cand_meta: Dict[str, Any],
    cand_emb: Optional[List[float]],
    pool_catalog: Sequence[Dict[str, Any]],
    pool_vectors: Sequence[Dict[str, float]],
    pool_terms: Sequence[Set[str]],
    pool_meta: Sequence[Dict[str, Any]],
    pool_embeddings: Sequence[Optional[List[float]]],
) -> List[Tuple[float, int, Dict[str, Any], Set[str]]]:
    """
    Scores a candidate record against a pool using hybrid cosine similarity (centered dense
    embeddings + TF-IDF) plus entity/temporal boosts, returning matches sorted descending.
    """
    candidates: List[Tuple[float, int, Dict[str, Any], Set[str]]] = []
    for idx, inc in enumerate(pool_catalog):
        target_terms = pool_terms[idx]
        if cand_terms.isdisjoint(target_terms):
            tfidf_sim = 0.0
        else:
            tfidf_sim = cosine_similarity_vectors(cand_vec, pool_vectors[idx])

        target_emb = pool_embeddings[idx]
        if cand_emb is not None and target_emb is not None and len(cand_emb) == len(target_emb):
            emb_sim = max(0.0, _dense_dot_product(cand_emb, target_emb))
            sim = max(0.0, (HYBRID_EMBED_WEIGHT * emb_sim) + (HYBRID_TFIDF_WEIGHT * tfidf_sim))
        else:
            sim = tfidf_sim

        target_meta = pool_meta[idx]
        if (
            sim < 0.08
            and cand_meta["parties"].isdisjoint(target_meta["parties"])
            and cand_meta["tokens"].isdisjoint(target_meta["tokens"])
            and cand_meta["long_tokens"].isdisjoint(target_meta["words"])
            and target_meta["long_tokens"].isdisjoint(cand_meta["words"])
            and cand_meta["event_phrases"].isdisjoint(target_meta["event_phrases"])
            and cand_meta["text_entities"].isdisjoint(target_meta["text_entities"])
            and cand_meta["alnum_acronyms"].isdisjoint(target_meta["alnum_acronyms"])
        ):
            boost, shared_entities = 0.0, set()
        else:
            boost, shared_entities = compute_boost_from_metadata(cand_meta, target_meta)

        effective_score = sim + boost
        if effective_score >= 0.28 or (len(shared_entities) > 0 and effective_score >= 0.20):
            candidates.append((effective_score, idx, inc, shared_entities))

    candidates.sort(key=lambda c: c[0], reverse=True)
    return candidates


def _collect_candidate_source_urls(cand: Dict[str, Any]) -> List[str]:
    """Collects and deduplicates a candidate's primary link and Stage-1.5 _extra_source_urls in order."""
    seen: Set[str] = set()
    urls: List[str] = []
    for raw_u in [cand.get("link")] + list(cand.get("_extra_source_urls") or []):
        u_str = str(raw_u or "").strip()
        if not u_str:
            continue
        norm_u = normalize_url(u_str) or u_str
        if norm_u in seen:
            continue
        seen.add(norm_u)
        urls.append(u_str)
    return urls


def _append_extra_source_urls(anchor_cand: Dict[str, Any], incoming_cand: Dict[str, Any]) -> None:
    """Merges primary + _extra_source_urls from incoming_cand onto anchor_cand['_extra_source_urls'] without duplicates."""
    seen: Set[str] = set()
    combined: List[str] = []
    for raw_u in list(anchor_cand.get("_extra_source_urls") or []) + _collect_candidate_source_urls(incoming_cand):
        u_str = str(raw_u or "").strip()
        if not u_str:
            continue
        norm_u = normalize_url(u_str) or u_str
        if norm_u in seen:
            continue
        seen.add(norm_u)
        combined.append(u_str)
    if combined:
        anchor_cand["_extra_source_urls"] = combined


def _candidate_to_pre_dedup_record(cand: Dict[str, Any]) -> Dict[str, Any]:
    """Converts a raw Stage-2-passed article dict into a minimal record for similarity & Decider verification."""
    title = str(cand.get("_resolved_title") or cand.get("scraped_title") or cand.get("title") or "").strip()
    raw_text = str(
        cand.get("_resolved_text")
        or cand.get("scraped_text")
        or cand.get("description")
        or cand.get("summary")
        or ""
    ).strip()
    return {
        "title": title,
        "summary": raw_text[:1200],
        "date": str(cand.get("pub_date_clean") or cand.get("date") or "").strip(),
        "source_urls": _collect_candidate_source_urls(cand),
        "source_type": str(cand.get("source_type") or "google_news_rss"),
        "affected_parties": list(cand.get("affected_parties") or []),
        "geographic_scope": list(cand.get("geographic_scope") or []),
    }


def apply_pre_stage3_quick_merges(
    existing_incidents: List[Dict[str, Any]],
    quick_merges: Sequence[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], int]:
    """
    Applies catalog-side `redundant_copy` quick-merges produced before Stage 3 into a
    canonical incident list via `merge_duplicate_records`, preserving IDs and canonical LLM summaries.
    """
    if not existing_incidents or not quick_merges:
        return list(existing_incidents), 0

    canonical = list(existing_incidents)
    id_to_idx: Dict[str, int] = {}
    for idx, inc in enumerate(canonical):
        inc_id = str(inc.get("incident_id") or "").strip()
        if inc_id and inc_id not in id_to_idx:
            id_to_idx[inc_id] = idx

    applied = 0
    for item in quick_merges:
        if not isinstance(item, dict):
            continue
        target_id = str(item.get("target_incident_id") or "").strip()
        incoming = item.get("incoming")
        if not target_id or target_id not in id_to_idx or not isinstance(incoming, dict):
            continue
        idx = id_to_idx[target_id]
        existing_summary = str(canonical[idx].get("summary") or "").strip()
        raw_milestone = item.get("milestone_info")
        milestone_info = (
            dict(raw_milestone)
            if isinstance(raw_milestone, dict)
            else {"evolution_type": "redundant_copy", "milestone_phase": "follow_up", "summary_delta": ""}
        )
        if not str(milestone_info.get("summary_delta") or "").strip():
            milestone_info["summary_delta"] = _extract_concise_first_sentence(
                incoming.get("summary", ""), fallback_title=incoming.get("title", "")
            )
        merged_record = merge_duplicate_records(canonical[idx], incoming, milestone_info=milestone_info)
        # Preserve canonical LLM-authored summary rather than overwriting it with raw scraped text
        if existing_summary:
            merged_record["summary"] = existing_summary
        canonical[idx] = merged_record
        applied += 1
    return canonical, applied


def prefilter_redundant_copies_before_stage3(
    candidates: Sequence[Dict[str, Any]],
    existing_incidents: Sequence[Dict[str, Any]],
    api_key: str = "",
    *,
    embeddings_cache_path: Optional[str] = None,
    deadline_monotonic: Optional[float] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int]]:
    """
    Pre-Stage-3 Deduplication Gate (Alternative 1):
    Runs after Stage 2 and before Stage 3A/3B using cached mean-centered semantic embeddings +
    TF-IDF + `gemini-decision-1`. Only confident `redundant_copy` matches (against the existing
    canonical catalog OR an earlier accepted item in the current batch) bypass Stage 3 via light
    URL merging; `new_milestone` matches and novel incidents continue to Stage 3.
    """
    stats: Dict[str, int] = {
        "checked": len(candidates),
        "catalog_redundant": 0,
        "batch_redundant": 0,
        "new_milestone_pass": 0,
        "llm_calls": 0,
    }
    if not candidates:
        return [], [], stats

    pre_dedup_enabled_fn = getattr(llm_gateway, "is_pre_stage3_dedup_enabled", None)
    if callable(pre_dedup_enabled_fn) and not pre_dedup_enabled_fn():
        return [dict(c) for c in candidates], [], stats

    effective_api_key = (api_key or os.environ.get("GEMINI_API_KEY", "")).strip()
    if not effective_api_key:
        return [dict(c) for c in candidates], [], stats

    canonical_catalog = [inc for inc in existing_incidents if isinstance(inc, dict)]
    cand_list = [dict(c) for c in candidates]
    cand_records = [_candidate_to_pre_dedup_record(c) for c in cand_list]

    url_to_index: Dict[str, int] = {}
    title_to_index: Dict[str, int] = {}
    for idx, inc in enumerate(canonical_catalog):
        for u in get_normalized_url_set(inc):
            url_to_index[u] = idx
        norm_t = normalize_text(inc.get("title", ""))
        if norm_t and norm_t not in title_to_index:
            title_to_index[norm_t] = idx

    # Build joint TF-IDF index over catalog + candidate batch so intra-batch terms also have valid IDF weights
    combined_corpus = [build_incident_corpus(inc) for inc in canonical_catalog] + [
        build_incident_corpus(rec) for rec in cand_records
    ]
    all_vectors, _idf, _total_docs = build_tfidf_index(combined_corpus)
    split_at = len(canonical_catalog)
    canonical_vectors = all_vectors[:split_at]
    cand_vectors = all_vectors[split_at:]
    canonical_terms = [set(v.keys()) for v in canonical_vectors]
    cand_terms = [set(v.keys()) for v in cand_vectors]
    canonical_meta = [extract_incident_entity_metadata(inc) for inc in canonical_catalog]
    cand_meta = [extract_incident_entity_metadata(rec) for rec in cand_records]

    # Embed ONLY current Stage-2 survivors against already-cached catalog vectors (no backfill before Stage 3)
    embed_fn = getattr(llm_gateway, "embed_texts_with_fallback", None)
    embed_enabled_fn = getattr(llm_gateway, "is_semantic_embeddings_enabled", None)
    embeddings_enabled = bool(
        callable(embed_fn)
        and (embed_enabled_fn() if callable(embed_enabled_fn) else True)
    )
    if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) <= 6.0:
        embeddings_enabled = False

    embed_model = str(getattr(llm_gateway, "DEFAULT_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL))
    embed_dim = int(getattr(llm_gateway, "DEFAULT_EMBEDDING_DIM", DEFAULT_EMBEDDING_DIM))
    canonical_scoring_embeddings: List[Optional[List[float]]] = [None] * len(canonical_catalog)
    cand_scoring_embeddings: List[Optional[List[float]]] = [None] * len(cand_list)
    centering_status = "off (disabled)"

    if embeddings_enabled:
        resolved_cache_path = _resolve_embeddings_cache_path(embeddings_cache_path)
        embeddings_cache = load_embeddings_cache(
            resolved_cache_path,
            expected_model=embed_model,
            expected_dim=embed_dim,
        )
        canonical_embeddings: List[Optional[List[float]]] = [None] * len(canonical_catalog)
        cached_hits = 0
        for idx, inc in enumerate(canonical_catalog):
            inc_id = str(inc.get("incident_id") or "").strip()
            cached_entry = embeddings_cache.get(inc_id) if inc_id else None
            if cached_entry and isinstance(cached_entry.get("vec"), list) and len(cached_entry["vec"]) == embed_dim:
                canonical_embeddings[idx] = cached_entry["vec"]
                cached_hits += 1

        cand_texts: List[str] = []
        cand_positions: List[int] = []
        for idx, rec in enumerate(cand_records):
            emb_text = build_embedding_text(rec)
            if emb_text:
                cand_texts.append(emb_text)
                cand_positions.append(idx)

        cand_embeddings: List[Optional[List[float]]] = [None] * len(cand_list)
        if cand_texts:
            if deadline_monotonic is not None:
                rem = max(2.0, min(25.0, (deadline_monotonic - time.monotonic()) * 0.25))
                embed_deadline = time.monotonic() + rem
            else:
                embed_deadline = time.monotonic() + 25.0
            try:
                raw_vecs = embed_fn(
                    cand_texts,
                    effective_api_key,
                    model=embed_model,
                    output_dimensionality=embed_dim,
                    task_type="SEMANTIC_SIMILARITY",
                    deadline_monotonic=embed_deadline,
                )
            except Exception:
                raw_vecs = []
            if isinstance(raw_vecs, list) and len(raw_vecs) == len(cand_texts):
                for pos, orig_idx in enumerate(cand_positions):
                    norm_vec = _normalize_dense_vector(raw_vecs[pos])
                    if norm_vec is not None and len(norm_vec) == embed_dim:
                        cand_embeddings[orig_idx] = norm_vec

        corpus_mean, mean_count, mean_norm = compute_embedding_mean(canonical_embeddings, embed_dim)
        if corpus_mean is not None and mean_count >= MIN_CENTERING_CORPUS_SIZE:
            canonical_scoring_embeddings = [
                center_and_normalize_vector(v, corpus_mean) if v is not None else None
                for v in canonical_embeddings
            ]
            cand_scoring_embeddings = [
                center_and_normalize_vector(v, corpus_mean) if v is not None else None
                for v in cand_embeddings
            ]
            centering_status = f"on (n={mean_count}, ||mu||={mean_norm:.2f})"
        else:
            canonical_scoring_embeddings = canonical_embeddings
            cand_scoring_embeddings = cand_embeddings
            centering_status = f"off (n={mean_count}<{MIN_CENTERING_CORPUS_SIZE}, cached={cached_hits})"

    kept_for_stage3: List[Dict[str, Any]] = []
    catalog_quick_merges: List[Dict[str, Any]] = []

    batch_catalog: List[Dict[str, Any]] = []
    batch_vectors: List[Dict[str, float]] = []
    batch_terms: List[Set[str]] = []
    batch_meta: List[Dict[str, Any]] = []
    batch_embeddings: List[Optional[List[float]]] = []
    batch_url_to_index: Dict[str, int] = {}
    batch_title_to_index: Dict[str, int] = {}

    def _build_exact_milestone(target_date: str, incoming_rec: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "evolution_type": "redundant_copy",
            "milestone_phase": "follow_up" if (incoming_rec.get("date") or "") > (target_date or "") else "initial_report",
            "summary_delta": _extract_concise_first_sentence(
                incoming_rec.get("summary", ""), fallback_title=incoming_rec.get("title", "")
            ),
        }

    for i, cand in enumerate(cand_list):
        if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) < 3.0:
            kept_for_stage3.extend(cand_list[i:])
            print("  [PRE-STAGE3 DEDUP] Approaching deadline; forwarding remaining candidate(s) directly to Stage 3.")
            break

        cand_rec = cand_records[i]
        cand_urls = get_normalized_url_set(cand_rec)
        norm_title = normalize_text(cand_rec.get("title", ""))

        # Step A: Exact or Decider match against existing canonical catalog
        catalog_redundant = False
        exact_cat_idx: Optional[int] = None
        for u in cand_urls:
            if u in url_to_index:
                exact_cat_idx = url_to_index[u]
                break
        if exact_cat_idx is None and norm_title and norm_title in title_to_index:
            exact_cat_idx = title_to_index[norm_title]

        if exact_cat_idx is not None:
            target_inc = canonical_catalog[exact_cat_idx]
            target_id = str(target_inc.get("incident_id") or "").strip()
            if target_id:
                qm_milestone = _build_exact_milestone(str(target_inc.get("date") or ""), cand_rec)
                qm_inc, qm_milestone = _translate_quick_merge_milestone_to_english(
                    cand_rec,
                    qm_milestone,
                    api_key=effective_api_key,
                    deadline_monotonic=deadline_monotonic,
                )
                catalog_quick_merges.append(
                    {
                        "target_incident_id": target_id,
                        "incoming": qm_inc,
                        "milestone_info": qm_milestone,
                    }
                )
                stats["catalog_redundant"] += 1
                print(
                    f"  [PRE-STAGE3 DEDUP] Skipped Stage 3 (catalog exact -> '{target_id}'): "
                    f"'{cand_rec['title'][:45]}...'"
                )
                continue
            print(
                f"  [PRE-STAGE3 DEDUP] Catalog exact target missing incident_id; "
                f"forwarding to Stage 3: '{cand_rec['title'][:45]}...'"
            )

        if canonical_catalog:
            cat_matches = _score_candidate_against_pool(
                cand_vectors[i],
                cand_terms[i],
                cand_meta[i],
                cand_scoring_embeddings[i],
                canonical_catalog,
                canonical_vectors,
                canonical_terms,
                canonical_meta,
                canonical_scoring_embeddings,
            )
            for eff_score, _idx, target_inc, _shared in cat_matches[:3]:
                if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) < 3.0:
                    break
                is_same, confidence, _reasoning, milestone_info = verify_candidate_pair_llm(
                    target_inc,
                    cand_rec,
                    api_key=effective_api_key,
                    deadline_monotonic=deadline_monotonic,
                )
                stats["llm_calls"] += 1
                if is_same and confidence >= MIN_MERGE_CONFIDENCE:
                    target_id = str(target_inc.get("incident_id") or "").strip()
                    evo_type = str(milestone_info.get("evolution_type") or "")
                    if evo_type == "redundant_copy" and target_id:
                        if not str(milestone_info.get("summary_delta") or "").strip():
                            milestone_info["summary_delta"] = _extract_concise_first_sentence(
                                cand_rec.get("summary", ""), fallback_title=cand_rec.get("title", "")
                            )
                        qm_inc, qm_milestone = _translate_quick_merge_milestone_to_english(
                            cand_rec,
                            milestone_info,
                            api_key=effective_api_key,
                            deadline_monotonic=deadline_monotonic,
                        )
                        catalog_quick_merges.append(
                            {
                                "target_incident_id": target_id,
                                "incoming": qm_inc,
                                "milestone_info": qm_milestone,
                            }
                        )
                        stats["catalog_redundant"] += 1
                        catalog_redundant = True
                        print(
                            f"  [PRE-STAGE3 DEDUP] Skipped Stage 3 (catalog redundant_copy -> '{target_id}', "
                            f"score={eff_score:.2f}, decider={confidence:.2f}): '{cand_rec['title'][:45]}...'"
                        )
                    elif evo_type == "redundant_copy":
                        print(
                            f"  [PRE-STAGE3 DEDUP] Catalog redundant_copy target missing incident_id; "
                            f"forwarding to Stage 3: '{cand_rec['title'][:45]}...'"
                        )
                    else:
                        stats["new_milestone_pass"] += 1
                        print(
                            f"  [PRE-STAGE3 DEDUP] New milestone (-> '{target_id}', decider={confidence:.2f}) "
                            f"forwarding to Stage 3: '{cand_rec['title'][:45]}...'"
                        )
                    break

        if catalog_redundant:
            continue

        # Step B: Intra-batch redundant_copy check against earlier surviving candidates in this batch
        batch_redundant = False
        exact_batch_idx: Optional[int] = None
        for u in cand_urls:
            if u in batch_url_to_index:
                exact_batch_idx = batch_url_to_index[u]
                break
        if exact_batch_idx is None and norm_title and norm_title in batch_title_to_index:
            exact_batch_idx = batch_title_to_index[norm_title]

        if exact_batch_idx is not None:
            anchor_cand = kept_for_stage3[exact_batch_idx]
            _append_extra_source_urls(anchor_cand, cand)
            stats["batch_redundant"] += 1
            print(
                f"  [PRE-STAGE3 DEDUP] Skipped Stage 3 (intra-batch exact -> '{batch_catalog[exact_batch_idx]['title'][:40]}...'): "
                f"'{cand_rec['title'][:45]}...'"
            )
            continue

        if batch_catalog:
            batch_matches = _score_candidate_against_pool(
                cand_vectors[i],
                cand_terms[i],
                cand_meta[i],
                cand_scoring_embeddings[i],
                batch_catalog,
                batch_vectors,
                batch_terms,
                batch_meta,
                batch_embeddings,
            )
            for eff_score, b_idx, anchor_rec, _shared in batch_matches[:2]:
                if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) < 3.0:
                    break
                is_same, confidence, _reasoning, milestone_info = verify_candidate_pair_llm(
                    anchor_rec,
                    cand_rec,
                    api_key=effective_api_key,
                    deadline_monotonic=deadline_monotonic,
                )
                stats["llm_calls"] += 1
                if is_same and confidence >= MIN_MERGE_CONFIDENCE:
                    evo_type = str(milestone_info.get("evolution_type") or "")
                    if evo_type == "redundant_copy":
                        anchor_cand = kept_for_stage3[b_idx]
                        _append_extra_source_urls(anchor_cand, cand)
                        stats["batch_redundant"] += 1
                        batch_redundant = True
                        print(
                            f"  [PRE-STAGE3 DEDUP] Skipped Stage 3 (intra-batch redundant_copy -> '{anchor_rec['title'][:40]}...', "
                            f"score={eff_score:.2f}, decider={confidence:.2f}): '{cand_rec['title'][:45]}...'"
                        )
                    else:
                        stats["new_milestone_pass"] += 1
                    break

        if batch_redundant:
            continue

        anchor_idx = len(kept_for_stage3)
        kept_for_stage3.append(cand)
        batch_catalog.append(cand_rec)
        batch_vectors.append(cand_vectors[i])
        batch_terms.append(cand_terms[i])
        batch_meta.append(cand_meta[i])
        batch_embeddings.append(cand_scoring_embeddings[i])
        for u in cand_urls:
            batch_url_to_index[u] = anchor_idx
        if norm_title and norm_title not in batch_title_to_index:
            batch_title_to_index[norm_title] = anchor_idx

    print(
        f"  [PRE-STAGE3 DEDUP SUMMARY] Evaluated: {stats['checked']} | Kept for Stage 3: {len(kept_for_stage3)} "
        f"(New milestones: {stats['new_milestone_pass']}) | Skipped redundant_copy: "
        f"{stats['catalog_redundant']} catalog + {stats['batch_redundant']} intra-batch | "
        f"Decider Calls: {stats['llm_calls']} | Centering: {centering_status}"
    )
    return kept_for_stage3, catalog_quick_merges, stats


def consolidate_new_against_existing(
    new_incidents: List[Dict[str, Any]],
    existing_incidents: List[Dict[str, Any]],
    api_key: Optional[str] = "",
    time_budget_sec: float = DEFAULT_DEDUP_TIME_BUDGET_SEC,
    embeddings_cache_path: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Ultra-Fast O(K) Incremental Deduplication Engine:
    - Pre-computes and caches TF-IDF vocabulary, IDF dictionary, and sparse vectors across
      all existing canonical records ONCE upfront in O(N).
    - Optionally computes/loads 256-dim semantic embeddings (`gemini-embedding-001`) with a
      persistent atomic cache and hybrid similarity (0.55 * embed_dot + 0.45 * tfidf),
      falling back 100% transparently to TF-IDF when unavailable or budget-constrained.
    - Incrementally projects each newly ingested candidate incident in O(L) time.
    - Enforces a cumulative time budget (default 240s, overridable via DEDUP_TIME_BUDGET_SEC)
      with deadline guardrails and bounded LLM gateway recovery waits.
    - Filters candidate pairs with tightened threshold (effective_score >= 0.28, or shared entities with effective_score >= 0.20).
    - If a new candidate describes an already known incident:
      -> Merges into the existing canonical incident: appends URLs to source_urls,
         merges affected_parties and damages, and PRESERVES the original incident_id and first date.
    - If a new candidate is truly novel:
      -> Assigns a new incident_id, appends to canonical catalog and updates cached vectors in O(1).
    - Zero quadratic O(N^2) loops over the historical dataset!
    """
    if not new_incidents:
        return existing_incidents

    effective_time_budget_sec = float(time_budget_sec)
    if effective_time_budget_sec == DEFAULT_DEDUP_TIME_BUDGET_SEC:
        raw_env_budget = os.environ.get("DEDUP_TIME_BUDGET_SEC", "").strip()
        if raw_env_budget:
            try:
                parsed_budget = float(raw_env_budget)
                if parsed_budget > 0.0:
                    effective_time_budget_sec = parsed_budget
            except ValueError:
                pass

    start_time = time.time()
    deadline = start_time + effective_time_budget_sec
    effective_api_key = api_key or ""

    canonical_catalog = [dict(inc) for inc in existing_incidents]
    existing_ids: Set[str] = set()
    max_seq = 0
    for inc in canonical_catalog:
        inc_id = inc.get("incident_id")
        if inc_id:
            inc_id_str = str(inc_id)
            existing_ids.add(inc_id_str)
            seq = _extract_incident_seq_num(inc_id_str)
            if seq > max_seq:
                max_seq = seq

    # Step 1: Pre-build index of exact URLs and titles from existing canonical records
    url_to_index: Dict[str, int] = {}
    title_to_index: Dict[str, int] = {}
    for idx, inc in enumerate(canonical_catalog):
        for u in get_normalized_url_set(inc):
            url_to_index[u] = idx
        norm_t = normalize_text(inc.get("title", ""))
        if norm_t:
            title_to_index[norm_t] = idx

    # Pre-compute TF-IDF vocabulary, document frequencies, IDF dictionary,
    # sparse vectors, and entity/scope metadata for all existing canonical catalog items ONCE upfront.
    canonical_corpus = [build_incident_corpus(inc) for inc in canonical_catalog]
    canonical_vectors, idf_dict, total_canonical_docs = build_tfidf_index(canonical_corpus)
    canonical_meta = [extract_incident_entity_metadata(inc) for inc in canonical_catalog]
    canonical_terms = [set(v.keys()) for v in canonical_vectors]

    # Step 2A: Optional Semantic Embeddings with persistent atomic cache + gentle catalog backfill
    embed_fn = getattr(llm_gateway, "embed_texts_with_fallback", None)
    embed_enabled_fn = getattr(llm_gateway, "is_semantic_embeddings_enabled", None)
    embeddings_enabled = bool(
        effective_api_key
        and callable(embed_fn)
        and (embed_enabled_fn() if callable(embed_enabled_fn) else True)
        and effective_time_budget_sec > 5.0
    )

    embed_model = str(getattr(llm_gateway, "DEFAULT_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL))
    embed_dim = int(getattr(llm_gateway, "DEFAULT_EMBEDDING_DIM", DEFAULT_EMBEDDING_DIM))
    resolved_cache_path = _resolve_embeddings_cache_path(embeddings_cache_path)

    canonical_embeddings: List[Optional[List[float]]] = [None] * len(canonical_catalog)
    new_embeddings: List[Optional[List[float]]] = [None] * len(new_incidents)
    canonical_scoring_embeddings: List[Optional[List[float]]] = [None] * len(canonical_catalog)
    new_scoring_embeddings: List[Optional[List[float]]] = [None] * len(new_incidents)
    corpus_mean: Optional[List[float]] = None
    centering_active = False
    new_embed_hashes: List[str] = [""] * len(new_incidents)
    embeddings_cache: Dict[str, Dict[str, Any]] = {}
    embeddings_cache_dirty = False

    if embeddings_enabled:
        embeddings_cache = load_embeddings_cache(
            resolved_cache_path,
            expected_model=embed_model,
            expected_dim=embed_dim,
        )
        cached_hits = 0
        uncached_existing: List[Tuple[str, int, str, str, str]] = []
        for idx, inc in enumerate(canonical_catalog):
            inc_id = str(inc.get("incident_id") or "").strip()
            emb_text = build_embedding_text(inc)
            content_hash = _embedding_content_hash(emb_text)
            cached_entry = embeddings_cache.get(inc_id) if inc_id else None
            if cached_entry and cached_entry.get("hash") == content_hash:
                canonical_embeddings[idx] = cached_entry["vec"]
                cached_hits += 1
            elif emb_text:
                date_key = str(inc.get("date") or "")
                uncached_existing.append((date_key, idx, inc_id, emb_text, content_hash))

        # Backfill newest uncached existing incidents first, capped per run to prevent quota spikes
        uncached_existing.sort(key=lambda item: item[0], reverse=True)
        to_backfill = uncached_existing[:MAX_EXISTING_EMBED_BACKFILL_PER_RUN]

        batch_texts: List[str] = []
        new_batch_positions: List[Tuple[int, str]] = []
        for i, new_inc in enumerate(new_incidents):
            emb_text = build_embedding_text(new_inc)
            content_hash = _embedding_content_hash(emb_text)
            new_embed_hashes[i] = content_hash
            if emb_text:
                batch_texts.append(emb_text)
                new_batch_positions.append((i, content_hash))

        backfill_start = len(batch_texts)
        for _date_key, _idx, _inc_id, emb_text, _content_hash in to_backfill:
            batch_texts.append(emb_text)

        newly_embedded = 0
        remaining_for_embed = deadline - time.time()
        if batch_texts and remaining_for_embed > 3.0:
            embed_budget = min(remaining_for_embed * 0.45, 70.0)
            embed_deadline = time.monotonic() + max(embed_budget, 2.0)
            try:
                raw_vecs = embed_fn(
                    batch_texts,
                    effective_api_key,
                    model=embed_model,
                    output_dimensionality=embed_dim,
                    task_type="SEMANTIC_SIMILARITY",
                    deadline_monotonic=embed_deadline,
                )
            except Exception:
                raw_vecs = []

            if isinstance(raw_vecs, list) and len(raw_vecs) == len(batch_texts):
                for pos_idx, (new_i, _h) in enumerate(new_batch_positions):
                    norm_vec = _normalize_dense_vector(raw_vecs[pos_idx])
                    if norm_vec is not None and len(norm_vec) == embed_dim:
                        new_embeddings[new_i] = norm_vec
                        newly_embedded += 1

                for bf_offset, (_date_key, idx, inc_id, _emb_text, content_hash) in enumerate(to_backfill):
                    norm_vec = _normalize_dense_vector(raw_vecs[backfill_start + bf_offset])
                    if norm_vec is not None and len(norm_vec) == embed_dim:
                        canonical_embeddings[idx] = norm_vec
                        newly_embedded += 1
                        if inc_id:
                            embeddings_cache[inc_id] = {"hash": content_hash, "vec": norm_vec}
                            embeddings_cache_dirty = True

        corpus_mean, mean_count, mean_norm = compute_embedding_mean(canonical_embeddings, embed_dim)
        centering_active = corpus_mean is not None and mean_count >= MIN_CENTERING_CORPUS_SIZE
        if centering_active:
            canonical_scoring_embeddings = [
                center_and_normalize_vector(v, corpus_mean) if v is not None else None
                for v in canonical_embeddings
            ]
            new_scoring_embeddings = [
                center_and_normalize_vector(v, corpus_mean) if v is not None else None
                for v in new_embeddings
            ]
            centering_status = f"on (n={mean_count}, ||mu||={mean_norm:.2f})"
        else:
            canonical_scoring_embeddings = list(canonical_embeddings)
            new_scoring_embeddings = list(new_embeddings)
            centering_status = f"off (n={mean_count}<{MIN_CENTERING_CORPUS_SIZE})"

        print(
            f"  [DEDUP EMBEDDINGS] Cached: {cached_hits}/{len(canonical_catalog)} | "
            f"Computed: {newly_embedded}/{len(batch_texts)} (backfill cap={MAX_EXISTING_EMBED_BACKFILL_PER_RUN}) | "
            f"Centering: {centering_status}"
        )

    llm_call_count = 0
    exact_match_count = 0
    merged_into_existing_count = 0
    newly_added_count = 0

    for new_batch_idx, new_inc in enumerate(new_incidents):
        new_urls = get_normalized_url_set(new_inc)
        exact_target_idx = None
        for u in new_urls:
            if u in url_to_index:
                exact_target_idx = url_to_index[u]
                break

        if exact_target_idx is None:
            norm_t = normalize_text(new_inc.get("title", ""))
            if norm_t and norm_t in title_to_index:
                exact_target_idx = title_to_index[norm_t]

        if exact_target_idx is not None:
            # Merge directly into existing canonical record (appends source_urls, preserves ID and original date)
            exact_milestone = {
                "evolution_type": "new_milestone" if new_inc.get("date") != canonical_catalog[exact_target_idx].get("date") else "redundant_copy",
                "milestone_phase": "follow_up" if (new_inc.get("date") or "") > (canonical_catalog[exact_target_idx].get("date") or "") else "initial_report",
                "summary_delta": (new_inc.get("summary") or "").strip().split(". ")[0] + ("." if not (new_inc.get("summary") or "").strip().endswith(".") else "")
            }
            canonical_catalog[exact_target_idx] = merge_duplicate_records(
                canonical_catalog[exact_target_idx], new_inc, milestone_info=exact_milestone
            )
            canonical_meta[exact_target_idx] = extract_incident_entity_metadata(canonical_catalog[exact_target_idx])
            for u in new_urls:
                url_to_index[u] = exact_target_idx
            exact_match_count += 1
            merged_into_existing_count += 1
            print(f"  [DEDUP EXACT MERGE] Appended source to '{canonical_catalog[exact_target_idx].get('incident_id')}' ({canonical_catalog[exact_target_idx].get('title')[:45]}...)")
            continue

        # Step 2: Incremental vector projection of new_inc against pre-computed IDF dictionary
        new_corpus = build_incident_corpus(new_inc)
        new_vec = vectorize_single_document(new_corpus, idf_dict, total_canonical_docs)
        new_meta = extract_incident_entity_metadata(new_inc)
        new_terms = set(new_vec.keys())
        new_emb = new_scoring_embeddings[new_batch_idx]

        # Collect candidate matches with effective_score >= 0.28, or shared entities with effective_score >= 0.20
        candidates = _score_candidate_against_pool(
            new_vec,
            new_terms,
            new_meta,
            new_emb,
            canonical_catalog,
            canonical_vectors,
            canonical_terms,
            canonical_meta,
            canonical_scoring_embeddings,
        )

        merged = False
        top_llm_failed = False
        # Step 3: Targeted LLM verification on Top-4 candidate matches within time budget
        if effective_api_key:
            for cand_rank, (eff_score, idx, candidate_inc, _shared_entities) in enumerate(candidates[:4]):
                # Strict deadline check before every LLM call (treat unverified candidates safely as novel records)
                remaining_time = deadline - time.time()
                if remaining_time <= 0.0 or (effective_time_budget_sec > 5.0 and remaining_time < 3.0):
                    print(f"  [DEDUP TIMEOUT SAFEGUARD] Approaching cumulative deadline ({remaining_time:.1f}s remaining). Skipping further LLM checks.")
                    break

                is_same, confidence, reasoning, milestone_info = verify_candidate_pair_llm(
                    candidate_inc,
                    new_inc,
                    api_key=effective_api_key,
                    deadline_monotonic=time.monotonic() + remaining_time,
                )
                llm_call_count += 1
                print(f"  [DEDUP LLM VERIFY] Candidate '{candidate_inc.get('incident_id')}' (Score: {eff_score:.2f}) vs New: Match={is_same} ({confidence:.2f}) | {reasoning}")

                if is_same and confidence >= MIN_MERGE_CONFIDENCE:
                    canonical_catalog[idx] = merge_duplicate_records(
                        candidate_inc, new_inc, milestone_info=milestone_info
                    )
                    canonical_meta[idx] = extract_incident_entity_metadata(canonical_catalog[idx])
                    for u in new_urls:
                        url_to_index[u] = idx
                    merged_into_existing_count += 1
                    merged = True
                    print(f"  [DEDUP LLM MERGE] Merged new report into existing '{candidate_inc.get('incident_id')}' ({candidate_inc.get('title')[:45]}...)")
                    break

                if cand_rank == 0 and reasoning == "LLM call failed":
                    top_llm_failed = True

        # Deterministic high-confidence fallback merge ONLY when LLM verification failed on the top candidate
        if not merged and top_llm_failed and candidates:
            top_eff_score, top_idx, top_candidate_inc, top_shared_entities = candidates[0]
            if _is_high_confidence_fallback_match(
                top_eff_score, new_meta, canonical_meta[top_idx], top_shared_entities
            ):
                fallback_summary_first = (new_inc.get("summary") or "").strip().split(". ")[0]
                if fallback_summary_first and not fallback_summary_first.endswith("."):
                    fallback_summary_first += "."
                fallback_milestone = {
                    "evolution_type": "new_milestone" if new_inc.get("date") != top_candidate_inc.get("date") else "redundant_copy",
                    "milestone_phase": "follow_up" if (new_inc.get("date") or "") > (top_candidate_inc.get("date") or "") else "initial_report",
                    "summary_delta": fallback_summary_first,
                }
                canonical_catalog[top_idx] = merge_duplicate_records(
                    top_candidate_inc, new_inc, milestone_info=fallback_milestone
                )
                canonical_meta[top_idx] = extract_incident_entity_metadata(canonical_catalog[top_idx])
                for u in new_urls:
                    url_to_index[u] = top_idx
                merged_into_existing_count += 1
                merged = True
                print(
                    f"  [DEDUP FALLBACK MERGE] Deterministic high-confidence merge (Score: {top_eff_score:.2f}) "
                    f"into existing '{top_candidate_inc.get('incident_id')}' ({top_candidate_inc.get('title')[:45]}...)"
                )

        if merged:
            continue

        # Step 4: Truly novel incident -> Assign unique ID, add to catalog, and update cached vectors in O(1)
        raw_inc_id = new_inc.get("incident_id")
        if not raw_inc_id or str(raw_inc_id) in existing_ids:
            new_id, max_seq = _next_unique_incident_id(new_inc.get("date"), existing_ids, max_seq)
            new_inc["incident_id"] = new_id
        else:
            inc_id_str = str(raw_inc_id)
            existing_ids.add(inc_id_str)
            seq = _extract_incident_seq_num(inc_id_str)
            if seq > max_seq:
                max_seq = seq

        new_idx = len(canonical_catalog)
        canonical_catalog.append(new_inc)
        canonical_vectors.append(new_vec)
        canonical_meta.append(new_meta)
        canonical_terms.append(new_terms)
        raw_new_emb = new_embeddings[new_batch_idx]
        scored_new_emb = new_scoring_embeddings[new_batch_idx]
        canonical_embeddings.append(raw_new_emb)
        canonical_scoring_embeddings.append(
            center_and_normalize_vector(raw_new_emb, corpus_mean)
            if (centering_active and raw_new_emb is not None and corpus_mean is not None)
            else scored_new_emb
        )
        if embeddings_enabled and raw_new_emb is not None and new_inc.get("incident_id"):
            embeddings_cache[str(new_inc["incident_id"])] = {
                "hash": new_embed_hashes[new_batch_idx],
                "vec": raw_new_emb,
            }
            embeddings_cache_dirty = True
        total_canonical_docs += 1
        for u in new_urls:
            url_to_index[u] = new_idx
        norm_t = normalize_text(new_inc.get("title", ""))
        if norm_t:
            title_to_index[norm_t] = new_idx
        newly_added_count += 1
        print(f"  [DEDUP NEW CANONICAL] Added novel incident '{new_inc.get('incident_id')}' ({new_inc.get('title')[:45]}...)")

    # Persist updated embeddings cache (pruning obsolete IDs) only when new embeddings were computed
    if embeddings_enabled and embeddings_cache_dirty:
        valid_ids = {
            str(inc.get("incident_id") or "").strip()
            for inc in canonical_catalog
            if inc.get("incident_id")
        }
        pruned_cache = {
            inc_id: entry
            for inc_id, entry in embeddings_cache.items()
            if inc_id in valid_ids
        }
        save_embeddings_cache(
            resolved_cache_path,
            pruned_cache,
            model=embed_model,
            dim=embed_dim,
        )

    print(f"\n[INCREMENTAL DEDUP TELEMETRY] Evaluated: {len(new_incidents)} | Merged: {merged_into_existing_count} (Exact: {exact_match_count}) | New: {newly_added_count} | LLM Calls: {llm_call_count}")
    return canonical_catalog


def sweep_catalog_file(
    incidents_path: str,
    *,
    api_key: Optional[str] = None,
    embeddings_cache_path: Optional[str] = None,
    min_score: float = 0.45,
    max_k_candidates: int = 4,
    backfill_cap: int = 300,
    time_budget_sec: float = 300.0,
    apply: bool = False,
) -> Tuple[int, int]:
    """
    Runs a full hybrid Mean-Centered + Decider deduplication sweep over a canonical incidents JSON file.
    Defaults to dry-run (`apply=False`) and refuses `--apply` without an active API key.
    Explicit `api_key=""` remains strictly offline even if GEMINI_API_KEY is present in `os.environ`.
    Returns `(initial_count, final_count)`.
    """
    if not os.path.exists(incidents_path):
        raise FileNotFoundError(f"Incidents file not found: {incidents_path}")

    with open(incidents_path, "r", encoding="utf-8") as f:
        incidents = json.load(f)
    if not isinstance(incidents, list):
        raise ValueError(f"Expected a JSON list in {incidents_path}")

    initial_count = len(incidents)
    effective_api_key = _resolve_effective_api_key(api_key)
    if apply and not effective_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is required for --apply so non-exact merges are Decider-verified."
        )

    cache_target = _resolve_embeddings_cache_path(embeddings_cache_path)
    consolidated = consolidate_dataset_hybrid(
        incidents,
        api_key=effective_api_key,
        max_k_candidates=max_k_candidates,
        min_candidate_score=min_score,
        embeddings_cache_path=cache_target,
        backfill_embeddings=bool(apply and effective_api_key),
        backfill_cap=backfill_cap,
        save_cache=bool(apply),
        time_budget_sec=time_budget_sec,
        dry_run=(not apply),
    )
    final_count = len(consolidated)

    if apply:
        abs_path = _atomic_write_json(incidents_path, consolidated)
        print(f"[CATALOG SWEEP APPLIED] Wrote {final_count} consolidated incidents to {abs_path}.")
    else:
        print(f"[CATALOG SWEEP DRY-RUN] Complete ({initial_count} -> {final_count}); no files modified.")

    return initial_count, final_count


def translate_catalog_file(
    incidents_path: str,
    *,
    api_key: Optional[str] = None,
    time_budget_sec: float = 300.0,
    apply: bool = False,
) -> Tuple[int, int]:
    """
    Scans `incidents_path` for non-English incidents or timeline milestones and translates
    all user-facing fields into English while preserving `source_urls`, IDs, dates, and enums.
    Defaults to dry-run (`apply=False`) and fails closed on `--apply` without `GEMINI_API_KEY`.
    Returns `(flagged_count, translated_count)`.
    """
    if not os.path.exists(incidents_path):
        raise FileNotFoundError(f"Incidents file not found: {incidents_path}")

    with open(incidents_path, "r", encoding="utf-8") as f:
        incidents = json.load(f)
    if not isinstance(incidents, list):
        raise ValueError(f"Expected a JSON list in {incidents_path}")

    flagged_indices = [
        idx for idx, rec in enumerate(incidents)
        if isinstance(rec, dict) and record_needs_english_translation(rec)
    ]
    flagged_count = len(flagged_indices)

    effective_api_key = _resolve_effective_api_key(api_key)
    if apply and not effective_api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is required for --translate-catalog --apply."
        )

    if not apply:
        print(f"[CATALOG TRANSLATE DRY-RUN] Flagged {flagged_count}/{len(incidents)} incident(s) with non-English text:")
        for idx in flagged_indices[:25]:
            rec = incidents[idx]
            print(f"  - {rec.get('incident_id')}: {str(rec.get('title') or '')[:70]}")
        return flagged_count, 0

    deadline_monotonic = time.monotonic() + max(5.0, float(time_budget_sec or 300.0))
    translated_count = 0
    for idx in flagged_indices:
        if (deadline_monotonic - time.monotonic()) < 2.0:
            print("[CATALOG TRANSLATE TIMEOUT] Approaching time budget; stopping translation loop cleanly.")
            break
        updated, did_translate = ensure_english_incident_fields(
            incidents[idx],
            api_key=effective_api_key,
            deadline_monotonic=deadline_monotonic,
        )
        if did_translate:
            incidents[idx] = updated
            translated_count += 1
            print(
                f"  [CATALOG TRANSLATED] {updated.get('incident_id')}: "
                f"'{str(updated.get('title') or '')[:60]}'"
            )

    if translated_count > 0:
        abs_path = _atomic_write_json(incidents_path, incidents)
        print(f"[CATALOG TRANSLATE APPLIED] Translated {translated_count}/{flagged_count} incident(s) in {abs_path}.")
    else:
        print(f"[CATALOG TRANSLATE] No changes written (flagged={flagged_count}, translated=0).")

    return flagged_count, translated_count


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for offline inspection, English normalization, or Decider-verified catalog sweeps."""
    parser = argparse.ArgumentParser(
        description="AIIM Hybrid Deduplication Engine & Historical Catalog Sweep CLI"
    )
    parser.add_argument(
        "--sweep-catalog",
        action="store_true",
        help="Run a hybrid catalog-wide deduplication sweep across incidents.json.",
    )
    parser.add_argument(
        "--translate-catalog",
        action="store_true",
        help="Detect and translate non-English titles, summaries, or timeline items into English.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Persist consolidated/translated incidents and updated cache (requires GEMINI_API_KEY).",
    )
    parser.add_argument(
        "--incidents-path",
        default=os.path.join(os.path.dirname(__file__), "..", "src", "data", "incidents.json"),
        help="Path to canonical incidents JSON catalog.",
    )
    parser.add_argument(
        "--embeddings-cache",
        default=None,
        help="Optional override path for incident_embeddings_cache.json.",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.45,
        help="Minimum hybrid similarity + boost threshold for candidate verification (default: 0.45).",
    )
    parser.add_argument(
        "--max-k",
        type=int,
        default=4,
        help="Top-K unmerged neighbors evaluated per incident (default: 4).",
    )
    parser.add_argument(
        "--backfill-cap",
        type=int,
        default=300,
        help="Maximum uncached historical embeddings to backfill during --apply (default: 300).",
    )
    parser.add_argument(
        "--time-budget-sec",
        type=float,
        default=300.0,
        help="Cumulative LLM verification time budget in seconds (default: 300.0).",
    )
    args = parser.parse_args(argv)
    if not args.sweep_catalog and not args.translate_catalog:
        parser.print_help()
        return 0

    try:
        if args.translate_catalog:
            translate_catalog_file(
                args.incidents_path,
                time_budget_sec=args.time_budget_sec,
                apply=bool(args.apply),
            )
        if args.sweep_catalog:
            sweep_catalog_file(
                args.incidents_path,
                embeddings_cache_path=args.embeddings_cache,
                min_score=args.min_score,
                max_k_candidates=args.max_k,
                backfill_cap=args.backfill_cap,
                time_budget_sec=args.time_budget_sec,
                apply=bool(args.apply),
            )
        return 0
    except Exception as exc:
        prefix = "[CATALOG TRANSLATE ERROR]" if args.translate_catalog and not args.sweep_catalog else "[CATALOG SWEEP ERROR]"
        print(f"{prefix} {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

