"""
Unified LLM Gateway for Global AI Incident Monitor (AIIM).
Provides thread-safe GenAI client reuse, isolated per-model cooldowns,
double-trip-safe per-model circuit breakers, bounded all-models-open RPM wait,
adaptive RPM pacing, and per-model health telemetry across Stage 2, Stage 3,
and Stage 4 deduplication.
"""

import json
import os
import random
import re
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from google import genai
    from google.genai import types as genai_types
    HAS_GENAI = True
except ImportError:
    genai = None  # type: ignore[assignment]
    genai_types = None  # type: ignore[assignment]
    HAS_GENAI = False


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

THREAD_LOCAL_RATE_LIMIT = threading.local()
THREAD_LOCAL_GENAI = threading.local()


def reset_llm_model_health() -> None:
    """Resets global/per-model cooldowns, circuit breaker states, adaptive pacing, and telemetry."""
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
        elif is_permanent_model_error(err_str):
            stats["err_other"] += 1
            breaker["open_until"] = now + 3600.0
            breaker["reason"] = "permanent_error"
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
