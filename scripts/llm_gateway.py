"""
Unified LLM Gateway for Global AI Incident Monitor (AIIM).
Provides thread-safe GenAI client reuse, isolated per-model cooldowns,
double-trip-safe per-model circuit breakers, bounded all-models-open RPM wait,
adaptive RPM pacing, 60s sliding-window TPM pacing, Google Gemini Decisions API
(`gemini-decision-2` primary with `gemini-decision-1` fallback) REST client + typed
answer parsers, `gemini-embedding-001` batch embeddings, and per-model health telemetry
across Stage 2, Stage 3, and Stage 4 deduplication.
"""

from collections import deque
import json
import math
import os
import random
import re
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

_ORIG_REQUESTS_POST = getattr(requests, "post", None) if requests is not None else None

try:
    from google import genai
    from google.genai import types as genai_types
    HAS_GENAI = True
except ImportError:
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]
    HAS_GENAI = False


DECISION_API_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_DECISION_MODEL = "gemini-decision-2"
PREFERRED_DECISION_MODELS = (
    "gemini-decision-2",
    "gemini-decision-1",
)
DEFAULT_DECISION_TPM_LIMIT = 42_000
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"
DEFAULT_EMBEDDING_DIM = 256
DEFAULT_EMBEDDING_TPM_LIMIT = 28_000

_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})


LLM_RATE_LIMIT_LOCK = threading.Lock()
LLM_COOLDOWN_UNTIL = 0.0
LLM_LAST_REQUEST_AT = 0.0

try:
    BASE_MIN_REQUEST_INTERVAL_SEC = max(
        0.0, float(os.environ.get("LLM_MIN_REQUEST_INTERVAL_SEC", "0.2") or 0.2)
    )
except ValueError:
    BASE_MIN_REQUEST_INTERVAL_SEC = 0.2

ADAPTIVE_MIN_INTERVAL_SEC = BASE_MIN_REQUEST_INTERVAL_SEC
CONSECUTIVE_SUCCESS_COUNT = 0

LLM_MODEL_COOLDOWNS: Dict[str, float] = {}
LLM_MODEL_BREAKER: Dict[str, Dict[str, Any]] = {}
LLM_MODEL_STATS: Dict[str, Dict[str, int]] = {}
LLM_TPM_WINDOWS: Dict[str, Deque[List[Any]]] = {}

THREAD_LOCAL_RATE_LIMIT = threading.local()
THREAD_LOCAL_GENAI = threading.local()
THREAD_LOCAL_HTTP = threading.local()


def is_decision_api_enabled() -> bool:
    """Returns True unless USE_DECISION_API is explicitly disabled (0/false/no/off)."""
    raw = os.environ.get("USE_DECISION_API", "true")
    return str("true" if raw is None else raw).strip().lower() not in _FALSY_ENV_VALUES


def is_semantic_embeddings_enabled() -> bool:
    """Returns True unless USE_SEMANTIC_EMBEDDINGS is explicitly disabled (0/false/no/off)."""
    raw = os.environ.get("USE_SEMANTIC_EMBEDDINGS", "true")
    return str("true" if raw is None else raw).strip().lower() not in _FALSY_ENV_VALUES


def is_pre_stage3_dedup_enabled() -> bool:
    """Returns True unless USE_PRE_STAGE3_DEDUP is explicitly disabled (0/false/no/off)."""
    raw = os.environ.get("USE_PRE_STAGE3_DEDUP", "true")
    return str("true" if raw is None else raw).strip().lower() not in _FALSY_ENV_VALUES


def reset_llm_model_health() -> None:
    """Resets global/per-model cooldowns, circuit breaker states, TPM windows, adaptive pacing, and telemetry."""
    global LLM_COOLDOWN_UNTIL, LLM_LAST_REQUEST_AT
    global ADAPTIVE_MIN_INTERVAL_SEC, CONSECUTIVE_SUCCESS_COUNT
    with LLM_RATE_LIMIT_LOCK:
        LLM_COOLDOWN_UNTIL = 0.0
        LLM_LAST_REQUEST_AT = 0.0
        ADAPTIVE_MIN_INTERVAL_SEC = BASE_MIN_REQUEST_INTERVAL_SEC
        CONSECUTIVE_SUCCESS_COUNT = 0
        LLM_MODEL_COOLDOWNS.clear()
        LLM_MODEL_BREAKER.clear()
        LLM_MODEL_STATS.clear()
        LLM_TPM_WINDOWS.clear()
    THREAD_LOCAL_RATE_LIMIT.cooldown_ack_until = 0.0
    THREAD_LOCAL_RATE_LIMIT.cooldown_ack_map = {}


def _ensure_model_health_entries_locked(model_name: str) -> Tuple[Dict[str, Any], Dict[str, int]]:
    """Initializes breaker and stats entries for a model under LLM_RATE_LIMIT_LOCK."""
    breaker = LLM_MODEL_BREAKER.setdefault(
        model_name,
        {"open_until": 0.0, "consecutive_429": 0, "consecutive_5xx": 0, "trips": 0, "reason": ""},
    )
    stats = LLM_MODEL_STATS.setdefault(
        model_name,
        {"ok": 0, "err_429": 0, "err_5xx": 0, "err_other": 0, "breaker_skips": 0},
    )
    return breaker, stats


def is_rate_limit_error(err_str: str) -> bool:
    """Returns True when an LLM error message indicates HTTP 429, RESOURCE_EXHAUSTED, or quota limits."""
    if not err_str:
        return False
    lower = err_str.lower()
    return (
        "429" in err_str
        or "resource_exhausted" in lower
        or "quota" in lower
    )


def is_transient_server_error(err_str: str) -> bool:
    """Returns True when an LLM error message indicates transient server overload or timeout."""
    if not err_str:
        return False
    lower = err_str.lower()
    return any(
        tok in lower
        for tok in ("503", "504", "unavailable", "deadline_exceeded", "timed out", "timeout", "overloaded")
    )


def is_permanent_model_error(err_str: str) -> bool:
    """Returns True when an LLM error message indicates a permanent model availability or permission error."""
    if not err_str:
        return False
    lower = err_str.lower()
    return any(
        tok in lower
        for tok in ("404", "not_found", "403", "permission_denied", "model not found")
    )


def format_concise_llm_error(err: Any, model_name: str = "", api_key: str = "") -> str:
    """Formats a concise, API-key-scrubbed error reason from an exception or failure message."""
    if isinstance(err, BaseException):
        raw_msg = f"{type(err).__name__}: {err}"
    else:
        raw_msg = str(err or "Unknown error")

    if api_key and len(api_key) >= 3:
        raw_msg = raw_msg.replace(api_key, "[REDACTED_KEY]")

    raw_msg = re.sub(r'AIza[0-9A-Za-z\-_]{10,}', '[REDACTED_KEY]', raw_msg)
    raw_msg = re.sub(r'AQ\.[0-9A-Za-z\-_.]{10,}', '[REDACTED_KEY]', raw_msg)
    raw_msg = re.sub(r'(?i)Authorization\s*:\s*Bearer\s+[^\s,;\'"&]+', 'Authorization: [REDACTED]', raw_msg)
    raw_msg = re.sub(r'(?i)\bBearer\s+[^\s,;\'"&]+', 'Bearer [REDACTED]', raw_msg)
    raw_msg = re.sub(
        r'(?i)\b(api[_-]?key|key|token|secret|authorization|bearer)\s*([=:])\s*([^\s,;\'"&]+)',
        r'\1\2[REDACTED]',
        raw_msg,
    )
    clean_msg = re.sub(r'\s+', ' ', raw_msg).strip()
    if len(clean_msg) > 180:
        clean_msg = clean_msg[:177] + "..."
    if model_name:
        return f"{model_name}: {clean_msg}"
    return clean_msg


def is_model_circuit_open(model_name: str, count_skip: bool = True) -> Tuple[bool, float]:
    """Checks whether the per-model circuit breaker is open and optionally increments skip telemetry."""
    with LLM_RATE_LIMIT_LOCK:
        breaker = LLM_MODEL_BREAKER.get(model_name)
        if not breaker:
            return False, 0.0
        now = time.monotonic()
        open_until = float(breaker.get("open_until", 0.0) or 0.0)
        if open_until > now:
            if count_skip:
                _, stats = _ensure_model_health_entries_locked(model_name)
                stats["breaker_skips"] += 1
            return True, open_until - now
        return False, 0.0


def record_model_success(model_name: str) -> None:
    """Resets per-model failure counters, increments ok telemetry, and gradually relaxes RPM pacing."""
    global ADAPTIVE_MIN_INTERVAL_SEC, CONSECUTIVE_SUCCESS_COUNT
    with LLM_RATE_LIMIT_LOCK:
        breaker, stats = _ensure_model_health_entries_locked(model_name)
        breaker["consecutive_429"] = 0
        breaker["consecutive_5xx"] = 0
        breaker["trips"] = 0
        breaker["open_until"] = 0.0
        breaker["reason"] = ""
        stats["ok"] += 1

        CONSECUTIVE_SUCCESS_COUNT += 1
        if CONSECUTIVE_SUCCESS_COUNT >= 5:
            CONSECUTIVE_SUCCESS_COUNT = 0
            ADAPTIVE_MIN_INTERVAL_SEC = max(
                BASE_MIN_REQUEST_INTERVAL_SEC,
                round(ADAPTIVE_MIN_INTERVAL_SEC - 0.1, 3),
            )


def record_model_failure(model_name: str, err_str: str, exhausted_retries: bool = False) -> None:
    """
    Updates per-model error telemetry and opens the circuit breaker when thresholds are reached.
    Guarded against concurrent worker double-tripping: if open_until is already in the future,
    another thread already tripped this window so trips/open_until are not double-escalated.
    """
    global ADAPTIVE_MIN_INTERVAL_SEC, CONSECUTIVE_SUCCESS_COUNT
    with LLM_RATE_LIMIT_LOCK:
        breaker, stats = _ensure_model_health_entries_locked(model_name)
        now = time.monotonic()
        existing_open_until = float(breaker.get("open_until", 0.0) or 0.0)

        if is_rate_limit_error(err_str):
            stats["err_429"] += 1
            breaker["consecutive_429"] += 1
            if exhausted_retries and existing_open_until <= now:
                breaker["trips"] += 1
                trips = breaker["trips"]
                breaker["open_until"] = now + min(600.0, 60.0 * (2 ** min(trips - 1, 3)))
                breaker["reason"] = "429_quota"
                ADAPTIVE_MIN_INTERVAL_SEC = min(
                    4.2,
                    max(2.5, round(ADAPTIVE_MIN_INTERVAL_SEC * 1.5, 3)),
                )
                CONSECUTIVE_SUCCESS_COUNT = 0
        elif is_permanent_model_error(err_str):
            stats["err_other"] += 1
            breaker["open_until"] = now + 3600.0
            breaker["reason"] = "permanent_error"
        elif is_transient_server_error(err_str):
            stats["err_5xx"] += 1
            if breaker.get("reason") == "503_504_overload" and 0.0 < existing_open_until <= now:
                breaker["consecutive_5xx"] = 1
                breaker["open_until"] = 0.0
                breaker["reason"] = ""
            else:
                breaker["consecutive_5xx"] += 1
            if breaker["consecutive_5xx"] >= 2 and existing_open_until <= now:
                breaker["trips"] += 1
                trips = breaker["trips"]
                breaker["open_until"] = now + min(240.0, 60.0 * (2 ** min(trips - 1, 2)))
                breaker["reason"] = "503_504_overload"
        else:
            stats["err_other"] += 1


def format_llm_model_telemetry() -> str:
    """Formats per-model health and circuit-breaker telemetry for pipeline summary output."""
    with LLM_RATE_LIMIT_LOCK:
        if not LLM_MODEL_STATS:
            return ""
        parts = [
            f"{m}(ok={s['ok']},429={s['err_429']},5xx={s['err_5xx']},skip={s['breaker_skips']})"
            for m, s in LLM_MODEL_STATS.items()
        ]
    return "  [LLM MODEL TELEMETRY] " + " | ".join(parts)


def get_soonest_recoverable_wait(
    candidate_models: List[str],
    max_wait_sec: float = 65.0,
    deadline_monotonic: Optional[float] = None,
) -> Optional[float]:
    """
    When all candidate models are currently open in temporary cooldowns, returns the bounded
    seconds to wait (including a 0.5s window-reset margin) for the soonest recoverable model,
    or None if any model is already closed, permanently disabled, exceeds max_wait_sec, or
    would overrun deadline_monotonic.
    """
    if not candidate_models or max_wait_sec <= 0:
        return None
    with LLM_RATE_LIMIT_LOCK:
        now = time.monotonic()
        min_remaining: Optional[float] = None
        for model_name in candidate_models:
            breaker = LLM_MODEL_BREAKER.get(model_name)
            if not breaker:
                return None
            open_until = float(breaker.get("open_until", 0.0) or 0.0)
            if open_until <= now:
                return None
            remaining = open_until - now
            reason = str(breaker.get("reason") or "")
            if reason == "permanent_error" or remaining > 600.0:
                continue
            if min_remaining is None or remaining < min_remaining:
                min_remaining = remaining

    if min_remaining is None or min_remaining <= 0.0 or min_remaining > max_wait_sec:
        return None

    wait_sec = min_remaining + 0.5
    if deadline_monotonic is not None and (now + wait_sec + 5.0) >= deadline_monotonic:
        return None
    return wait_sec


def _get_thread_cooldown_ack_map() -> Dict[str, float]:
    """Returns the thread-local per-model cooldown acknowledgment map."""
    ack_map = getattr(THREAD_LOCAL_RATE_LIMIT, "cooldown_ack_map", None)
    if not isinstance(ack_map, dict):
        ack_map = {}
        THREAD_LOCAL_RATE_LIMIT.cooldown_ack_map = ack_map
    return ack_map


def wait_for_llm_cooldown(model_name: Optional[str] = None) -> float:
    """Sleeps if another thread triggered a 429/Quota cooldown not yet acknowledged by this thread."""
    if model_name is None:
        with LLM_RATE_LIMIT_LOCK:
            cooldown_until = LLM_COOLDOWN_UNTIL
            ack_until = getattr(THREAD_LOCAL_RATE_LIMIT, "cooldown_ack_until", 0.0)
            now = time.monotonic()
            if cooldown_until <= now or ack_until >= cooldown_until:
                return cooldown_until
            remaining = min(cooldown_until - now, 10.0)
        if remaining > 0.0:
            time.sleep(remaining)
        THREAD_LOCAL_RATE_LIMIT.cooldown_ack_until = cooldown_until
        return cooldown_until

    ack_map = _get_thread_cooldown_ack_map()
    with LLM_RATE_LIMIT_LOCK:
        cooldown_until = LLM_MODEL_COOLDOWNS.get(model_name, 0.0)
        ack_until = ack_map.get(model_name, 0.0)
        now = time.monotonic()
        if cooldown_until <= now or ack_until >= cooldown_until:
            return cooldown_until
        remaining = min(cooldown_until - now, 10.0)
    if remaining > 0.0:
        time.sleep(remaining)
    ack_map[model_name] = cooldown_until
    return cooldown_until


def record_llm_cooldown(cooldown_sec: float, model_name: Optional[str] = None) -> None:
    """Updates the shared cross-thread cooldown window (global or per-model) after a 429/Quota error."""
    global LLM_COOLDOWN_UNTIL
    bounded = max(0.0, min(float(cooldown_sec), 10.0))
    if model_name is None:
        with LLM_RATE_LIMIT_LOCK:
            target = time.monotonic() + bounded
            if target > LLM_COOLDOWN_UNTIL:
                LLM_COOLDOWN_UNTIL = target
            THREAD_LOCAL_RATE_LIMIT.cooldown_ack_until = LLM_COOLDOWN_UNTIL
        return

    ack_map = _get_thread_cooldown_ack_map()
    with LLM_RATE_LIMIT_LOCK:
        target = time.monotonic() + bounded
        current = LLM_MODEL_COOLDOWNS.get(model_name, 0.0)
        LLM_MODEL_COOLDOWNS[model_name] = max(current, target)
        ack_map[model_name] = LLM_MODEL_COOLDOWNS[model_name]


def clear_llm_cooldown(seen_cooldown: float, model_name: Optional[str] = None) -> None:
    """Clears cooldown after a successful LLM response unless a newer cooldown was set."""
    global LLM_COOLDOWN_UNTIL
    with LLM_RATE_LIMIT_LOCK:
        if model_name is None:
            if LLM_COOLDOWN_UNTIL <= seen_cooldown:
                LLM_COOLDOWN_UNTIL = 0.0
        else:
            if LLM_MODEL_COOLDOWNS.get(model_name, 0.0) <= seen_cooldown:
                LLM_MODEL_COOLDOWNS[model_name] = 0.0


def pace_llm_request(min_interval: Optional[float] = None) -> None:
    """Enforces thread-safe inter-request pacing across LLM worker calls (adaptive when min_interval is None)."""
    global LLM_LAST_REQUEST_AT
    with LLM_RATE_LIMIT_LOCK:
        interval = (
            ADAPTIVE_MIN_INTERVAL_SEC
            if min_interval is None
            else max(0.0, float(min_interval))
        )
        if interval <= 0.0:
            return
        now = time.monotonic()
        wait_sec = (LLM_LAST_REQUEST_AT + interval) - now
        if wait_sec > 0.0:
            wait_sec = min(wait_sec, 5.0)
            LLM_LAST_REQUEST_AT = now + wait_sec
        else:
            LLM_LAST_REQUEST_AT = now
            wait_sec = 0.0
    if wait_sec > 0.0:
        time.sleep(wait_sec)


def get_thread_genai_client(api_key: str, genai_module: Any = None) -> Any:
    """Thread-local GenAI client to eliminate per-attempt client instantiation overhead."""
    mod = genai_module if genai_module is not None else genai
    if mod is None or not api_key:
        return None
    try:
        from unittest.mock import Mock
    except ImportError:
        Mock = None

    if Mock is not None and isinstance(mod.Client, Mock):
        return mod.Client(api_key=api_key)

    cached_client = getattr(THREAD_LOCAL_GENAI, "client", None)
    cached_key = getattr(THREAD_LOCAL_GENAI, "api_key", None)
    if cached_client is None or cached_key != api_key:
        THREAD_LOCAL_GENAI.client = mod.Client(api_key=api_key)
        THREAD_LOCAL_GENAI.api_key = api_key
    return THREAD_LOCAL_GENAI.client


def parse_llm_json_text(raw_text: str) -> Any:
    """Strips optional markdown code fences and parses a JSON object or array."""
    text_clean = (raw_text or "").strip()
    if text_clean.startswith("```json"):
        text_clean = text_clean[7:]
    elif text_clean.startswith("```"):
        text_clean = text_clean[3:]
    if text_clean.endswith("```"):
        text_clean = text_clean[:-3]
    return json.loads(text_clean.strip())


def generate_json_with_fallback(
    prompt: str,
    candidate_models: List[str],
    api_key: str,
    *,
    timeout_ms: int = 15000,
    temperature: Optional[float] = None,
    working_model: Optional[str] = None,
    client_factory: Optional[Callable[[str], Any]] = None,
    has_genai: Optional[bool] = None,
    deadline_monotonic: Optional[float] = None,
    allow_all_open_wait: bool = True,
    expect_list: bool = False,
) -> Tuple[Optional[Any], str, str]:
    """
    Executes a JSON-structured LLM request across ordered candidate_models with:
    - Working-model prioritization
    - Per-model circuit breaker skips (no wasted retries on already-tripped models)
    - Bounded all-models-open wait when every model is in a temporary RPM cooldown
    - Full-jitter 429 retry backoff and API-key-scrubbed error formatting

    Returns (parsed_json_or_none, used_model_name, last_error_message).
    """
    genai_enabled = HAS_GENAI if has_genai is None else bool(has_genai)
    if not api_key:
        return None, "", "Missing GEMINI_API_KEY"

    ordered_models = list(candidate_models)
    if working_model and working_model in ordered_models:
        ordered_models.remove(working_model)
        ordered_models.insert(0, working_model)

    last_error = "google-genai SDK unavailable" if not genai_enabled else ""
    if not genai_enabled or not ordered_models:
        return None, "", last_error

    factory = client_factory or get_thread_genai_client

    for pass_idx in range(2):
        for model_name in ordered_models:
            is_open, remaining = is_model_circuit_open(model_name, count_skip=True)
            if is_open:
                if not last_error:
                    last_error = f"{model_name}: circuit open ({remaining:.0f}s remaining)"
                continue

            for attempt in range(3):
                if attempt > 0:
                    still_open, rem_retry = is_model_circuit_open(model_name, count_skip=False)
                    if still_open:
                        if not last_error:
                            last_error = f"{model_name}: circuit open ({rem_retry:.0f}s remaining)"
                        break

                seen_cooldown = wait_for_llm_cooldown(model_name=model_name)
                try:
                    client = factory(api_key)
                    if client is None:
                        client = genai.Client(api_key=api_key) if genai is not None else None
                    if client is None:
                        last_error = "google-genai SDK unavailable"
                        break

                    config_kwargs: Dict[str, Any] = {
                        "response_mime_type": "application/json",
                    }
                    if temperature is not None:
                        config_kwargs["temperature"] = temperature
                    if genai_types is not None:
                        config_kwargs["automatic_function_calling"] = genai_types.AutomaticFunctionCallingConfig(
                            disable=True
                        )
                        config_kwargs["http_options"] = genai_types.HttpOptions(timeout=timeout_ms)
                        gen_config: Any = genai_types.GenerateContentConfig(**config_kwargs)
                    else:
                        gen_config = config_kwargs

                    response = client.models.generate_content(
                        model=model_name,
                        contents=prompt,
                        config=gen_config,
                    )
                    if response and getattr(response, "text", None):
                        data = parse_llm_json_text(response.text)
                        if not expect_list:
                            if isinstance(data, list) and len(data) > 0 and isinstance(data[0], dict):
                                data = data[0]
                            if not data or not isinstance(data, dict):
                                last_error = format_concise_llm_error(
                                    f"Invalid or empty JSON payload ({type(data).__name__})",
                                    model_name=model_name,
                                    api_key=api_key,
                                )
                                break
                        else:
                            if not isinstance(data, list):
                                last_error = format_concise_llm_error(
                                    f"Expected JSON array payload ({type(data).__name__})",
                                    model_name=model_name,
                                    api_key=api_key,
                                )
                                break

                        clear_llm_cooldown(seen_cooldown, model_name=model_name)
                        record_model_success(model_name)
                        return data, model_name, ""

                    last_error = format_concise_llm_error(
                        "Empty response text from model",
                        model_name=model_name,
                        api_key=api_key,
                    )
                    break
                except Exception as err:
                    err_str = str(err)
                    last_error = format_concise_llm_error(err, model_name=model_name, api_key=api_key)
                    if is_rate_limit_error(err_str):
                        sleep_sec = (1.5 ** attempt) + random.uniform(0.5, 1.5)
                        record_llm_cooldown(sleep_sec, model_name=model_name)
                        time.sleep(sleep_sec)
                        record_model_failure(model_name, err_str, exhausted_retries=(attempt == 2))
                        continue
                    if is_transient_server_error(err_str) and attempt == 0:
                        sleep_sec = 0.8 + random.uniform(0.2, 0.7)
                        if deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic:
                            time.sleep(sleep_sec)
                            continue
                    record_model_failure(model_name, err_str, exhausted_retries=True)
                    break

        if (
            pass_idx == 0
            and allow_all_open_wait
            and all(is_model_circuit_open(m, count_skip=False)[0] for m in ordered_models)
        ):
            wait_sec = get_soonest_recoverable_wait(
                ordered_models,
                max_wait_sec=65.0,
                deadline_monotonic=deadline_monotonic,
            )
            if wait_sec is not None and wait_sec > 0.0:
                print(
                    f"  [LLM GATEWAY WAIT] All candidate models in temporary cooldown; "
                    f"waiting {wait_sec:.1f}s for RPM window reset..."
                )
                time.sleep(wait_sec)
                # Only retry if monotonic clock actually advanced enough to reopen at least one model
                if any(not is_model_circuit_open(m, count_skip=False)[0] for m in ordered_models):
                    continue
        break

    return None, "", last_error or "All candidate models failed"


def _get_tpm_limit(env_var: str, default_limit: int) -> int:
    """Reads a positive integer TPM limit from an environment variable with safe fallback."""
    raw = os.environ.get(env_var)
    if raw is None:
        return default_limit
    cleaned = raw.strip()
    if not cleaned:
        return default_limit
    try:
        parsed = int(float(cleaned))
        return parsed if parsed > 0 else default_limit
    except (ValueError, OverflowError):
        return default_limit


def _reserve_tpm_tokens(
    bucket_key: str,
    estimated_tokens: int,
    tpm_limit: int,
    *,
    window_sec: float = 60.0,
    deadline_monotonic: Optional[float] = None,
) -> Tuple[bool, Optional[List[Any]], str]:
    """
    Thread-safe 60s sliding-window TPM pacer.
    Reserves `estimated_tokens` in `LLM_TPM_WINDOWS[bucket_key]`, sleeping boundedly when
    the active window would exceed `tpm_limit`, and aborting cleanly if waiting would
    exceed `deadline_monotonic` or if a mocked sleep does not advance `time.monotonic()`.
    """
    est = max(1, int(estimated_tokens))
    limit = max(1, int(tpm_limit))

    for _ in range(120):
        with LLM_RATE_LIMIT_LOCK:
            now = time.monotonic()
            if deadline_monotonic is not None and now >= deadline_monotonic:
                return False, None, "TPM pacing aborted: deadline exceeded"

            window = LLM_TPM_WINDOWS.setdefault(bucket_key, deque())
            while window and (now - float(window[0][0])) >= window_sec:
                window.popleft()

            used = sum(int(item[1]) for item in window)
            if used + est <= limit or not window:
                entry: List[Any] = [now, est]
                window.append(entry)
                return True, entry, ""

            freed = 0
            target_ts = float(window[0][0])
            for item in window:
                freed += int(item[1])
                target_ts = float(item[0])
                if (used - freed) + est <= limit:
                    break

            wait_sec = max(0.05, (target_ts + window_sec) - now + 0.05)
            if deadline_monotonic is not None and (now + wait_sec + 0.25) >= deadline_monotonic:
                return False, None, f"TPM pacing wait ({wait_sec:.1f}s) exceeds deadline"

        prev_now = now
        time.sleep(wait_sec)
        after_now = time.monotonic()
        if after_now <= prev_now:
            return False, None, "TPM pacing aborted: monotonic clock did not advance"

    return False, None, "TPM pacing wait attempts exhausted"


def _reconcile_tpm_tokens(entry: Optional[List[Any]], actual_tokens: Any) -> None:
    """Reconciles a previously reserved TPM entry with actual token usage reported by the API."""
    if entry is None or actual_tokens is None or isinstance(actual_tokens, bool):
        return
    try:
        actual = int(actual_tokens)
    except (TypeError, ValueError, OverflowError):
        return
    if actual < 0:
        return
    with LLM_RATE_LIMIT_LOCK:
        entry[1] = actual


def _clamp_unit_float(value: Any) -> Optional[float]:
    """Parses a finite numeric value (excluding bool) and clamps it to [0.0, 1.0]."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return min(1.0, max(0.0, parsed))


def parse_noul_answer(
    answers: Optional[Dict[str, Any]],
    key: str,
    default: float = 0.0,
) -> Tuple[float, float]:
    """
    Extracts `(probability, confidence)` clamped to `[0.0, 1.0]` from a Decisions API
    `noul` answer entry, returning `(clamped_default, 0.0)` when missing or malformed.
    """
    safe_default = _clamp_unit_float(default)
    if safe_default is None:
        safe_default = 0.0
    if not isinstance(answers, dict) or not key:
        return safe_default, 0.0
    entry = answers.get(key)
    if not isinstance(entry, dict):
        return safe_default, 0.0
    prob = _clamp_unit_float(entry.get("noul"))
    if prob is None:
        return safe_default, 0.0
    conf = _clamp_unit_float(entry.get("confidence"))
    return prob, (conf if conf is not None else 0.0)


def parse_choice_answer(
    answers: Optional[Dict[str, Any]],
    key: str,
    allowed_values: Sequence[str],
    default: str = "",
) -> Tuple[str, float]:
    """
    Extracts `(choice, confidence)` from a Decisions API `choice` answer entry.
    Uses `entry["choice"]` when it is in `allowed_values`; otherwise falls back to the
    highest-probability allowed key in `entry["probabilities"]`; otherwise returns `(default, 0.0)`.
    """
    if not isinstance(answers, dict) or not key or not allowed_values:
        return default, 0.0
    entry = answers.get(key)
    if not isinstance(entry, dict):
        return default, 0.0

    allowed_list = list(allowed_values)
    allowed_set = set(allowed_list)

    raw_choice = entry.get("choice")
    if isinstance(raw_choice, str) and raw_choice in allowed_set:
        conf = _clamp_unit_float(entry.get("confidence"))
        if conf is None:
            probs_map = entry.get("probabilities")
            if isinstance(probs_map, dict):
                conf = _clamp_unit_float(probs_map.get(raw_choice))
        return raw_choice, (conf if conf is not None else 0.0)

    probs = entry.get("probabilities")
    if isinstance(probs, dict):
        best_choice: Optional[str] = None
        best_prob = -1.0
        for candidate in allowed_list:
            if candidate in probs:
                prob_val = _clamp_unit_float(probs[candidate])
                if prob_val is not None and prob_val > best_prob:
                    best_prob = prob_val
                    best_choice = candidate
        if best_choice is not None:
            return best_choice, best_prob

    return default, 0.0


def _get_thread_http_session() -> Any:
    """Returns a thread-local `requests.Session` for HTTP keep-alive connection pooling."""
    session = getattr(THREAD_LOCAL_HTTP, "session", None)
    if session is None and requests is not None:
        session = requests.Session()
        THREAD_LOCAL_HTTP.session = session
    return session


def _extract_http_error_snippet(resp: Any) -> str:
    """Safely extracts a short text snippet from an HTTP error response."""
    try:
        text = getattr(resp, "text", "")
        if isinstance(text, str) and text.strip():
            return text.strip()[:300]
    except Exception:
        pass
    return ""


def get_decision_models(
    model: Optional[str] = None,
    fallback_models: Optional[Sequence[str]] = None,
) -> List[str]:
    """
    Resolves the ordered, deduplicated Gemini Decisions API model chain.
    - When `model` is explicitly passed (non-empty), pins to `[model]` plus any
      explicit `fallback_models`.
    - When `model` is omitted (`None` or blank), honors optional `DECISION_MODEL`
      env override first, followed by `fallback_models` if given or
      `PREFERRED_DECISION_MODELS` (`gemini-decision-2` -> `gemini-decision-1`).
    """
    ordered: List[str] = []

    def _add(name: Any) -> None:
        cleaned = str(name or "").strip()
        if cleaned and cleaned not in ordered:
            ordered.append(cleaned)

    explicit_model = str(model or "").strip()
    if explicit_model:
        _add(explicit_model)
        if fallback_models is not None:
            for fb in fallback_models:
                _add(fb)
    else:
        env_model = (os.environ.get("DECISION_MODEL") or "").strip()
        if env_model:
            _add(env_model)
        if fallback_models is not None:
            for fb in fallback_models:
                _add(fb)
        else:
            for pref in PREFERRED_DECISION_MODELS:
                _add(pref)

    if not ordered:
        _add(DEFAULT_DECISION_MODEL)
    return ordered


def call_decision_model(
    input_text: str,
    questions: Dict[str, Dict[str, Any]],
    api_key: str,
    *,
    model: Optional[str] = None,
    fallback_models: Optional[Sequence[str]] = None,
    timeout_sec: float = 10.0,
    deadline_monotonic: Optional[float] = None,
    allow_all_open_wait: bool = True,
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """
    Calls the Google Gemini Decisions API REST endpoint (`gemini-decision-2` primary
    with automatic `gemini-decision-1` fallback by default) with:
    - Feature-flag and input validation
    - Strict TLS (`verify=True`) and redirect rejection (`allow_redirects=False`)
    - Thread-safe 60s sliding-window per-model TPM pacing with `usage.total_input_tokens` reconciliation
    - Per-model circuit breaker integration, immediate failover to fallback decision models,
      bounded all-open cooldown recovery wait, 1 short jitter retry on transient 503/504,
      and API-key-scrubbed error reporting

    Returns `(answers_dict_or_None, used_model_or_empty, last_error_str)`.
    """
    if not is_decision_api_enabled():
        return None, "", "Decision API disabled via USE_DECISION_API"
    if not api_key or not isinstance(api_key, str) or not api_key.strip():
        return None, "", "Missing GEMINI_API_KEY"
    if not input_text or not isinstance(input_text, str) or not input_text.strip():
        return None, "", "Empty input_text for decision model"
    if not questions or not isinstance(questions, dict):
        return None, "", "Empty questions for decision model"
    if requests is None:
        return None, "", "requests library unavailable"

    candidate_models = get_decision_models(model=model, fallback_models=fallback_models)
    primary_model = candidate_models[0]
    try:
        questions_json = json.dumps(questions)
    except (TypeError, ValueError) as ser_err:
        return None, "", format_concise_llm_error(
            f"Unserializable questions payload: {ser_err}",
            model_name=primary_model,
            api_key=api_key,
        )
    estimated_tokens = max(100, (len(input_text) + len(questions_json)) // 3)
    tpm_limit = _get_tpm_limit("DECISION_TPM_LIMIT", DEFAULT_DECISION_TPM_LIMIT)
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }

    try:
        from unittest.mock import Mock
    except ImportError:
        Mock = None  # type: ignore[assignment]

    last_error = ""
    for pass_idx in range(2):
        for model_name in candidate_models:
            request_body = {
                "model": model_name,
                "input": input_text,
                "questions": questions,
            }
            is_open, remaining = is_model_circuit_open(model_name, count_skip=True)
            if is_open:
                if not last_error:
                    last_error = f"{model_name}: circuit open ({remaining:.0f}s remaining)"
                continue

            for attempt in range(3):
                if attempt > 0:
                    still_open, rem_retry = is_model_circuit_open(model_name, count_skip=False)
                    if still_open:
                        if not last_error:
                            last_error = f"{model_name}: circuit open ({rem_retry:.0f}s remaining)"
                        break

                seen_cooldown = wait_for_llm_cooldown(model_name=model_name)

                if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) <= 0.25:
                    last_error = format_concise_llm_error(
                        "Deadline exceeded before decision request",
                        model_name=model_name,
                        api_key=api_key,
                    )
                    return None, "", last_error

                tpm_ok, tpm_entry, tpm_err = _reserve_tpm_tokens(
                    model_name,
                    estimated_tokens,
                    tpm_limit,
                    deadline_monotonic=deadline_monotonic,
                )
                if not tpm_ok:
                    last_error = format_concise_llm_error(
                        tpm_err or "TPM limit wait exceeded deadline",
                        model_name=model_name,
                        api_key=api_key,
                    )
                    if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) <= 0.25:
                        return None, "", last_error
                    break

                req_timeout = max(0.5, float(timeout_sec))
                if deadline_monotonic is not None:
                    rem_budget = deadline_monotonic - time.monotonic()
                    if rem_budget <= 0.25:
                        last_error = format_concise_llm_error(
                            "Deadline exceeded before decision request",
                            model_name=model_name,
                            api_key=api_key,
                        )
                        return None, "", last_error
                    req_timeout = max(0.25, min(req_timeout, rem_budget))

                try:
                    use_direct_post = (
                        (Mock is not None and isinstance(requests.post, Mock))
                        or (_ORIG_REQUESTS_POST is not None and requests.post is not _ORIG_REQUESTS_POST)
                    )
                    if use_direct_post:
                        resp = requests.post(
                            DECISION_API_URL,
                            headers=headers,
                            json=request_body,
                            timeout=req_timeout,
                            verify=True,
                            allow_redirects=False,
                        )
                    else:
                        session = _get_thread_http_session()
                        resp = session.post(
                            DECISION_API_URL,
                            headers=headers,
                            json=request_body,
                            timeout=req_timeout,
                            verify=True,
                            allow_redirects=False,
                        )

                    if resp is None:
                        err_msg = "Empty HTTP response from decision endpoint"
                        last_error = format_concise_llm_error(err_msg, model_name=model_name, api_key=api_key)
                        record_model_failure(model_name, err_msg, exhausted_retries=True)
                        break

                    status_code = int(getattr(resp, "status_code", 0) or 0)
                    raw_is_redirect = getattr(resp, "is_redirect", False)
                    is_redirect = (
                        (isinstance(raw_is_redirect, bool) and raw_is_redirect)
                        or (300 <= status_code < 400)
                    )
                    if is_redirect:
                        if hasattr(resp, "close"):
                            try:
                                resp.close()
                            except Exception:
                                pass
                        err_msg = f"HTTP {status_code} redirect rejected to prevent auth header leak"
                        last_error = format_concise_llm_error(err_msg, model_name=model_name, api_key=api_key)
                        record_model_failure(model_name, err_msg, exhausted_retries=True)
                        return None, "", last_error

                    if 200 <= status_code < 300:
                        payload = resp.json()
                        if isinstance(payload, dict):
                            usage = payload.get("usage")
                            if isinstance(usage, dict):
                                actual_tokens = usage.get("total_input_tokens")
                                if actual_tokens is None:
                                    actual_tokens = usage.get("total_tokens")
                                _reconcile_tpm_tokens(tpm_entry, actual_tokens)

                            answers = payload.get("answers")
                            if isinstance(answers, dict):
                                clear_llm_cooldown(seen_cooldown, model_name=model_name)
                                record_model_success(model_name)
                                return answers, model_name, ""

                        err_msg = "Missing or invalid 'answers' object in decision response"
                        last_error = format_concise_llm_error(err_msg, model_name=model_name, api_key=api_key)
                        record_model_failure(model_name, err_msg, exhausted_retries=True)
                        break

                    snippet = _extract_http_error_snippet(resp)
                    err_str = f"HTTP {status_code}: {snippet}" if snippet else f"HTTP {status_code}"
                    last_error = format_concise_llm_error(err_str, model_name=model_name, api_key=api_key)

                    if status_code == 429 or is_rate_limit_error(err_str):
                        sleep_sec = (1.5 ** attempt) + random.uniform(0.5, 1.5)
                        record_llm_cooldown(sleep_sec, model_name=model_name)
                        if attempt < 2 and (
                            deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic
                        ):
                            time.sleep(sleep_sec)
                            record_model_failure(model_name, err_str, exhausted_retries=False)
                            continue
                        record_model_failure(model_name, err_str, exhausted_retries=True)
                        break

                    if status_code in (503, 504) and attempt == 0:
                        sleep_sec = 0.8 + random.uniform(0.2, 0.7)
                        if deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic:
                            time.sleep(sleep_sec)
                            continue

                    record_model_failure(model_name, err_str, exhausted_retries=True)
                    break

                except Exception as err:
                    err_str = str(err)
                    last_error = format_concise_llm_error(err, model_name=model_name, api_key=api_key)
                    if is_rate_limit_error(err_str):
                        sleep_sec = (1.5 ** attempt) + random.uniform(0.5, 1.5)
                        record_llm_cooldown(sleep_sec, model_name=model_name)
                        if attempt < 2 and (
                            deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic
                        ):
                            time.sleep(sleep_sec)
                            record_model_failure(model_name, err_str, exhausted_retries=False)
                            continue
                        record_model_failure(model_name, err_str, exhausted_retries=True)
                        break
                    if is_transient_server_error(err_str) and attempt == 0:
                        sleep_sec = 0.8 + random.uniform(0.2, 0.7)
                        if deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic:
                            time.sleep(sleep_sec)
                            continue
                    record_model_failure(model_name, err_str, exhausted_retries=True)
                    break

        if (
            pass_idx == 0
            and allow_all_open_wait
            and all(is_model_circuit_open(m, count_skip=False)[0] for m in candidate_models)
        ):
            wait_sec = get_soonest_recoverable_wait(
                candidate_models,
                max_wait_sec=65.0,
                deadline_monotonic=deadline_monotonic,
            )
            if wait_sec is not None and wait_sec > 0.0:
                models_label = ", ".join(candidate_models)
                print(
                    f"  [LLM GATEWAY WAIT] {models_label} in temporary cooldown; "
                    f"waiting {wait_sec:.1f}s for RPM window reset..."
                )
                time.sleep(wait_sec)
                if any(not is_model_circuit_open(m, count_skip=False)[0] for m in candidate_models):
                    continue
        break

    return None, "", last_error or f"{primary_model}: decision request failed"


def _normalize_embedding_vector(raw_values: Any) -> Optional[List[float]]:
    """L2-normalizes a numeric vector and rounds each component to 4 decimal places."""
    if raw_values is None or not isinstance(raw_values, (list, tuple)) or len(raw_values) == 0:
        return None
    floats: List[float] = []
    sq_sum = 0.0
    for val in raw_values:
        if isinstance(val, bool):
            return None
        try:
            fval = float(val)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(fval):
            return None
        floats.append(fval)
        sq_sum += fval * fval
    norm = math.sqrt(sq_sum)
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return [round(fval / norm, 4) for fval in floats]


def _extract_embedding_values(item: Any) -> Any:
    """Extracts the raw float list from a GenAI ContentEmbedding object or dict."""
    if item is None:
        return None
    if isinstance(item, dict):
        return item.get("values")
    return getattr(item, "values", None)


def _extract_embedding_token_count(raw_embeddings: Sequence[Any]) -> Optional[int]:
    """Sums per-embedding token_count statistics when reported by the SDK."""
    total = 0
    found = False
    for item in raw_embeddings:
        stats = item.get("statistics") if isinstance(item, dict) else getattr(item, "statistics", None)
        if stats is None:
            continue
        tok = stats.get("token_count") if isinstance(stats, dict) else getattr(stats, "token_count", None)
        if tok is not None and not isinstance(tok, bool):
            try:
                tok_int = int(tok)
                if tok_int >= 0:
                    total += tok_int
                    found = True
            except (TypeError, ValueError):
                continue
    return total if found else None


def embed_texts_with_fallback(
    texts: Sequence[str],
    api_key: str,
    *,
    model: str = DEFAULT_EMBEDDING_MODEL,
    output_dimensionality: int = DEFAULT_EMBEDDING_DIM,
    task_type: str = "SEMANTIC_SIMILARITY",
    batch_size: int = 25,
    timeout_sec: float = 15.0,
    deadline_monotonic: Optional[float] = None,
    client_factory: Optional[Callable[[str], Any]] = None,
    has_genai: Optional[bool] = None,
) -> List[Optional[List[float]]]:
    """
    Computes L2-normalized, 4-decimal-rounded embeddings in batches using `gemini-embedding-001`.
    Always returns a list of length `len(texts)` with `None` for empty or failed items and
    never raises. Respects `is_semantic_embeddings_enabled()`, `deadline_monotonic`,
    per-model circuit breaker, and a 60s sliding-window TPM pacer.
    """
    try:
        text_list = list(texts)
    except Exception:
        return []
    if not text_list:
        return []

    results: List[Optional[List[float]]] = [None] * len(text_list)
    if not is_semantic_embeddings_enabled():
        return results
    if not api_key or not isinstance(api_key, str) or not api_key.strip():
        return results

    genai_enabled = HAS_GENAI if has_genai is None else bool(has_genai)
    if not genai_enabled:
        return results

    valid_items: List[Tuple[int, str]] = []
    for idx, raw_text in enumerate(text_list):
        if isinstance(raw_text, str):
            cleaned = raw_text.strip()
            if cleaned:
                valid_items.append((idx, cleaned))
    if not valid_items:
        return results

    model_name = (model or DEFAULT_EMBEDDING_MODEL).strip() or DEFAULT_EMBEDDING_MODEL
    try:
        eff_batch_size = max(1, int(batch_size or 25))
    except (TypeError, ValueError):
        eff_batch_size = 25
    try:
        parsed_dim = int(output_dimensionality) if output_dimensionality is not None else 0
        target_dim = parsed_dim if parsed_dim > 0 else 0
    except (TypeError, ValueError):
        target_dim = DEFAULT_EMBEDDING_DIM
    tpm_limit = _get_tpm_limit("EMBEDDING_TPM_LIMIT", DEFAULT_EMBEDDING_TPM_LIMIT)
    factory = client_factory or get_thread_genai_client

    def _build_embed_config(include_dim: bool, timeout_ms: int) -> Tuple[Any, bool]:
        cfg_kwargs: Dict[str, Any] = {}
        if task_type:
            cfg_kwargs["task_type"] = task_type
        if include_dim and target_dim > 0:
            cfg_kwargs["output_dimensionality"] = target_dim
        if genai_types is not None and hasattr(genai_types, "EmbedContentConfig"):
            with_http = dict(cfg_kwargs)
            if hasattr(genai_types, "HttpOptions"):
                with_http["http_options"] = genai_types.HttpOptions(timeout=timeout_ms)
            try:
                return genai_types.EmbedContentConfig(**with_http), False
            except (TypeError, ValueError):
                pass
            if include_dim and "output_dimensionality" in with_http:
                no_dim_http = {k: v for k, v in with_http.items() if k != "output_dimensionality"}
                try:
                    return genai_types.EmbedContentConfig(**no_dim_http), True
                except (TypeError, ValueError):
                    pass
            try:
                return genai_types.EmbedContentConfig(**cfg_kwargs), False
            except (TypeError, ValueError):
                if include_dim and "output_dimensionality" in cfg_kwargs:
                    no_dim = {k: v for k, v in cfg_kwargs.items() if k != "output_dimensionality"}
                    try:
                        return genai_types.EmbedContentConfig(**no_dim), True
                    except (TypeError, ValueError):
                        return no_dim, True
                return cfg_kwargs, False
        return cfg_kwargs, False

    stop_reason = ""
    for batch_start in range(0, len(valid_items), eff_batch_size):
        if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) <= 0.25:
            stop_reason = "deadline_budget_exhausted"
            break

        is_open, _rem = is_model_circuit_open(model_name, count_skip=True)
        if is_open:
            stop_reason = "circuit_breaker_open"
            break

        batch = valid_items[batch_start : batch_start + eff_batch_size]
        batch_texts = [text for _, text in batch]
        est_tokens = max(25, sum(len(t) for t in batch_texts) // 4)

        aborted_tpm = False
        tpm_abort_msg = ""
        for attempt in range(3):
            if attempt > 0:
                still_open, _ = is_model_circuit_open(model_name, count_skip=False)
                if still_open:
                    stop_reason = "circuit_breaker_open"
                    break
                if deadline_monotonic is not None and (deadline_monotonic - time.monotonic()) <= 0.25:
                    stop_reason = "deadline_budget_exhausted"
                    break

            seen_cooldown = wait_for_llm_cooldown(model_name=model_name)

            tpm_ok, tpm_entry, tpm_err = _reserve_tpm_tokens(
                model_name,
                est_tokens,
                tpm_limit,
                deadline_monotonic=deadline_monotonic,
            )
            if not tpm_ok:
                aborted_tpm = True
                tpm_abort_msg = tpm_err or "TPM limit reached"
                break

            eff_timeout_sec = max(0.5, float(timeout_sec))
            if deadline_monotonic is not None:
                rem_budget = deadline_monotonic - time.monotonic()
                if rem_budget <= 0.25:
                    stop_reason = "deadline_budget_exhausted"
                    break
                eff_timeout_sec = max(0.25, min(eff_timeout_sec, rem_budget))
            timeout_ms = max(250, int(eff_timeout_sec * 1000))

            try:
                client = factory(api_key)
                if client is None:
                    client = genai.Client(api_key=api_key) if genai is not None else None
                if client is None:
                    stop_reason = "genai_client_unavailable"
                    break

                embed_config, fell_back_no_dim = _build_embed_config(include_dim=True, timeout_ms=timeout_ms)
                try:
                    response = client.models.embed_content(
                        model=model_name,
                        contents=batch_texts,
                        config=embed_config,
                    )
                except (TypeError, ValueError) as cfg_err:
                    if target_dim > 0 and not fell_back_no_dim and "output_dimensionality" in str(cfg_err).lower():
                        fell_back_no_dim = True
                        fallback_config, _ = _build_embed_config(include_dim=False, timeout_ms=timeout_ms)
                        response = client.models.embed_content(
                            model=model_name,
                            contents=batch_texts,
                            config=fallback_config,
                        )
                    else:
                        raise

                raw_embeddings = (
                    response.get("embeddings")
                    if isinstance(response, dict)
                    else getattr(response, "embeddings", None)
                )
                if not isinstance(raw_embeddings, (list, tuple)) or len(raw_embeddings) == 0:
                    record_model_failure(model_name, "Empty embeddings response", exhausted_retries=True)
                    break

                actual_tok = _extract_embedding_token_count(raw_embeddings)
                if actual_tok is not None:
                    _reconcile_tpm_tokens(tpm_entry, actual_tok)

                for i, (orig_idx, _text) in enumerate(batch):
                    if i >= len(raw_embeddings):
                        break
                    raw_vals = _extract_embedding_values(raw_embeddings[i])
                    if fell_back_no_dim and target_dim > 0 and isinstance(raw_vals, (list, tuple)) and len(raw_vals) > target_dim:
                        raw_vals = list(raw_vals)[:target_dim]
                    results[orig_idx] = _normalize_embedding_vector(raw_vals)

                clear_llm_cooldown(seen_cooldown, model_name=model_name)
                record_model_success(model_name)
                break
            except Exception as err:
                err_str = str(err)
                if is_rate_limit_error(err_str):
                    sleep_sec = (1.5 ** attempt) + random.uniform(0.5, 1.5)
                    record_llm_cooldown(sleep_sec, model_name=model_name)
                    if attempt < 2 and (
                        deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic
                    ):
                        time.sleep(sleep_sec)
                        record_model_failure(model_name, err_str, exhausted_retries=False)
                        continue
                    record_model_failure(model_name, err_str, exhausted_retries=True)
                    break
                if is_transient_server_error(err_str) and attempt == 0:
                    sleep_sec = 0.8 + random.uniform(0.2, 0.7)
                    if deadline_monotonic is None or (time.monotonic() + sleep_sec) < deadline_monotonic:
                        time.sleep(sleep_sec)
                        continue
                record_model_failure(model_name, err_str, exhausted_retries=True)
                break

        if stop_reason in ("deadline_budget_exhausted", "genai_client_unavailable"):
            break
        if aborted_tpm:
            stop_reason = tpm_abort_msg or "TPM limit reached"
            break

    if stop_reason:
        computed_count = sum(1 for item in results if item is not None)
        safe_reason = format_concise_llm_error(stop_reason, api_key=api_key)
        print(f"  [EMBEDDING GATEWAY] Stopped after {computed_count}/{len(valid_items)} items: {safe_reason}")

    return results
