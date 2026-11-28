"""Config-driven model client (config/models.yaml) with fallback, real usage metadata and spans."""
import os
import logging
import random
import re
import threading
import time
from datetime import date, datetime, timezone
from typing import List, Optional

import requests
import yaml
from pydantic import BaseModel, ConfigDict

from app.observability.tracer import span, new_trace_id


class TokenUsage(BaseModel):
    """Token counts as the provider reported them. None = the provider did not report it (unknown, NOT zero).

    Semantics (verified against the provider SDK/API shapes, see tests/test_provider_usage.py):
      prompt_tokens       total input tokens, INCLUDING cached_input_tokens (both Gemini and OpenAI count it this way)
      cached_input_tokens the subset of prompt_tokens served from the provider's prompt cache
      completion_tokens   output tokens; for Gemini this includes thinking tokens (billed as output)
    """
    model_config = ConfigDict(frozen=True)
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    provider_total_tokens: Optional[int] = None
    usage_reported: bool = False  # False: the response carried no usage block at all


class LLMResult(BaseModel):
    """Typed result of one model call. Token counts come from provider usage metadata; None = unknown."""
    model_config = ConfigDict(frozen=True)
    text: str
    model: str
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    cached_input_tokens: Optional[int] = None
    provider_total_tokens: Optional[int] = None
    usage_reported: bool = False
    latency_ms: float = 0.0
    cost_usd: Optional[float] = None  # None = not priceable (unknown model or unknown tokens); never a silent 0
    cost_status: str = "unknown"      # "ok" | "unknown_model" | "unknown_tokens" | "mock"
    mock: bool = False


class PricingEntry(BaseModel):
    model_config = ConfigDict(frozen=True)
    input_per_mtok: float
    output_per_mtok: float
    cached_input_per_mtok: Optional[float] = None  # None = no verified cached-input price for this entry
    effective_from: date = date.min  # the newest entry whose date <= today applies
    min_prompt_tokens: int = 0       # prompt-size tier: entry applies to prompts >= this many tokens
    max_prompt_tokens: Optional[int] = None  # ... and <= this (None = no upper bound)
    source: str = ""                 # where the number was read from
    verified_on: Optional[date] = None  # the date the number was checked against that source


# USD per 1M tokens, standard paid tier. Each entry names its source and the date it was last checked.
#   Gemini: https://aistudio.google.com/docs/pricing (checked 2026-11-28). Prices: input, output (incl. thinking),
#           context-cache input. gemini-3.8-flash changes on 2027-01-01 (the page: "$1.50 starting January 1, 2027").
#           gemini-2.5-pro has a second tier above 200k prompt tokens; a prompt above 200k with no tier -> cost unknown.
#   OpenAI: https://developers.openai.com/api/docs/pricing (checked 2026-11-28). Standard table: input, cached input, output.
#   llama3.2: self-hosted through Ollama, so no provider charge. Recorded as a deliberate 0 price (not an unknown).
# gemini-2.5-* is kept only for historical traces: Google routes it away on 2026-12-01 (see the same page).
GEMINI_SRC = "https://aistudio.google.com/docs/pricing"
OPENAI_SRC = "https://developers.openai.com/api/docs/pricing"
PRICE_CHECKED = date(2026, 11, 28)
PRICING: dict[str, List[PricingEntry]] = {
    "gemini-3.5-flash-lite": [PricingEntry(input_per_mtok=0.30, output_per_mtok=2.50, cached_input_per_mtok=0.03,
                                           source=GEMINI_SRC, verified_on=PRICE_CHECKED)],
    "gemini-3.8-flash": [
        PricingEntry(input_per_mtok=0.75, output_per_mtok=3.75, cached_input_per_mtok=0.075,
                     source=GEMINI_SRC, verified_on=PRICE_CHECKED),
        PricingEntry(input_per_mtok=1.50, output_per_mtok=7.50, cached_input_per_mtok=0.15,
                     effective_from=date(2027, 1, 1), source=GEMINI_SRC, verified_on=PRICE_CHECKED)],
    "gemini-2.5-flash": [PricingEntry(input_per_mtok=0.30, output_per_mtok=2.50, cached_input_per_mtok=0.03,
                                      source=GEMINI_SRC, verified_on=PRICE_CHECKED)],
    "gemini-2.5-pro": [
        PricingEntry(input_per_mtok=1.25, output_per_mtok=10.00, cached_input_per_mtok=0.125, max_prompt_tokens=200_000,
                     source=GEMINI_SRC, verified_on=PRICE_CHECKED),
        PricingEntry(input_per_mtok=2.50, output_per_mtok=15.00, cached_input_per_mtok=0.25, min_prompt_tokens=200_001,
                     source=GEMINI_SRC, verified_on=PRICE_CHECKED)],
    "gpt-4o-mini": [PricingEntry(input_per_mtok=0.15, output_per_mtok=0.60, cached_input_per_mtok=0.075,
                                 source=OPENAI_SRC, verified_on=PRICE_CHECKED)],
    "gpt-4o": [PricingEntry(input_per_mtok=2.50, output_per_mtok=10.00, cached_input_per_mtok=1.25,
                            source=OPENAI_SRC, verified_on=PRICE_CHECKED)],
    "llama3.2": [PricingEntry(input_per_mtok=0.0, output_per_mtok=0.0, cached_input_per_mtok=0.0,
                              source="self-hosted (Ollama): no provider charge", verified_on=PRICE_CHECKED)],
}

_UNPRICED_LOGGED: set[str] = set()


def _price(model: str, prompt_tokens: Optional[int], completion_tokens: Optional[int],
           today: Optional[date] = None, cached_tokens: Optional[int] = None) -> tuple[Optional[float], str]:
    """(USD or None, status). Status: ok | unknown_model | unknown_tokens | no_cache_price | no_tier.
    None is returned instead of a guessed number. A diagnostic is logged once per model and reason."""
    today = today or date.today()

    def _unknown(reason: str, detail: str) -> tuple[None, str]:
        key = f"{model}:{reason}"
        if key not in _UNPRICED_LOGGED:
            _UNPRICED_LOGGED.add(key)
            logging.warning("Cost not recorded for model %s (%s): %s. Telemetry shows cost as unknown, not $0.",
                            model, reason, detail)
        return None, reason

    if model not in PRICING:
        return _unknown("unknown_model", "no price entry in PRICING for this model id")
    if prompt_tokens is None or completion_tokens is None:
        return None, "unknown_tokens"  # provider did not report counts: nothing to price, not a warning
    applicable = [e for e in PRICING[model]
                  if e.effective_from <= today
                  and (e.max_prompt_tokens is None or prompt_tokens <= e.max_prompt_tokens)
                  and prompt_tokens >= e.min_prompt_tokens]
    if not applicable:
        return _unknown("no_tier", f"no price tier covers a {prompt_tokens}-token prompt")
    p = max(applicable, key=lambda e: e.effective_from)
    cached = cached_tokens or 0
    if cached and p.cached_input_per_mtok is None:
        return _unknown("no_cache_price", "cached input tokens reported but no cached-input price is recorded")
    cached_rate = p.cached_input_per_mtok if p.cached_input_per_mtok is not None else p.input_per_mtok
    uncached = max(prompt_tokens - cached, 0)
    usd = (uncached * p.input_per_mtok + cached * cached_rate + completion_tokens * p.output_per_mtok) / 1_000_000
    return usd, "ok"


def _cost(model: str, prompt_tokens: Optional[int], completion_tokens: Optional[int],
          today: Optional[date] = None, cached_tokens: Optional[int] = None) -> Optional[float]:
    """USD cost of one call, or None when it cannot be priced (see _price for the reason)."""
    return _price(model, prompt_tokens, completion_tokens, today, cached_tokens)[0]


# ---------------------------------------------------------------- provider usage extraction (pure, unit-tested)
def _gemini_usage(usage: object) -> TokenUsage:
    """google.genai UsageMetadata. No usage block -> unknown. Inside a present block Gemini omits zero-valued counts
    (protobuf default), so an absent candidates / thoughts / cached count there is 0; an absent prompt count is unknown."""
    if usage is None:
        return TokenUsage(usage_reported=False)
    pt = getattr(usage, "prompt_token_count", None)
    cand = getattr(usage, "candidates_token_count", None) or 0
    thoughts = getattr(usage, "thoughts_token_count", None) or 0
    cached = getattr(usage, "cached_content_token_count", None) or 0
    return TokenUsage(prompt_tokens=pt, completion_tokens=cand + thoughts, cached_input_tokens=cached,
                      provider_total_tokens=getattr(usage, "total_token_count", None), usage_reported=True)


def _openai_usage(data: dict) -> TokenUsage:
    """Chat Completions `usage`. prompt_tokens includes prompt_tokens_details.cached_tokens."""
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return TokenUsage(usage_reported=False)
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    return TokenUsage(prompt_tokens=usage.get("prompt_tokens"), completion_tokens=usage.get("completion_tokens"),
                      cached_input_tokens=cached, provider_total_tokens=usage.get("total_tokens"), usage_reported=True)


def _ollama_usage(data: dict) -> TokenUsage:
    """/api/generate counts. Ollama omits prompt_eval_count when it reused a cached prompt: that stays unknown."""
    if "prompt_eval_count" not in data and "eval_count" not in data:
        return TokenUsage(usage_reported=False)
    return TokenUsage(prompt_tokens=data.get("prompt_eval_count"), completion_tokens=data.get("eval_count"),
                      usage_reported=True)


_TOTAL_MISMATCH_LOGGED: set[str] = set()


def _result(text: str, model_id: str, u: TokenUsage, t0: float) -> LLMResult:
    """Build the typed result, price it, and check the provider's own total against prompt + completion."""
    if (u.prompt_tokens is not None and u.completion_tokens is not None and u.provider_total_tokens is not None
            and u.provider_total_tokens != u.prompt_tokens + u.completion_tokens and model_id not in _TOTAL_MISMATCH_LOGGED):
        _TOTAL_MISMATCH_LOGGED.add(model_id)
        logging.warning("Provider total_tokens (%s) differs from prompt+completion (%s) for %s; telemetry keeps both.",
                        u.provider_total_tokens, u.prompt_tokens + u.completion_tokens, model_id)
    cost, status = _price(model_id, u.prompt_tokens, u.completion_tokens, cached_tokens=u.cached_input_tokens)
    return LLMResult(text=text, model=model_id, prompt_tokens=u.prompt_tokens, completion_tokens=u.completion_tokens,
                     cached_input_tokens=u.cached_input_tokens, provider_total_tokens=u.provider_total_tokens,
                     usage_reported=u.usage_reported, latency_ms=round((time.perf_counter() - t0) * 1000, 2),
                     cost_usd=cost, cost_status=status)


# ---------------------------------------------------------------- model health (visible failures)
# Why this exists: a provider can fail (bad key, outage, injected fault) and the fallback silently hides it, so the
# app "works" while traces show an unexplained mix of vendors. Every outcome is counted with its reason, and the
# status is exposed (no secrets) so a degraded primary is noticed, not discovered later.
class ModelHealth(BaseModel):
    model_config = ConfigDict(frozen=True)
    model: str
    ok: int = 0
    failed: int = 0
    last_error: Optional[str] = None
    last_error_at: Optional[datetime] = None
    last_ok_at: Optional[datetime] = None


class LLMStatus(BaseModel):
    model_config = ConfigDict(frozen=True)
    models: List[ModelHealth]
    fallback_calls: int  # calls answered by a fallback model because the primary failed
    credentials: dict[str, str]  # provider -> "ok" | "rejected (HTTP 400)" | "not set" | "unreachable" | "not checked"


_HEALTH: dict[str, ModelHealth] = {}
_FALLBACKS = 0
_CREDS: dict[str, str] = {}
_LOCK = threading.Lock()

# Resilience knobs. A provider that fails BREAKER_THRESHOLD times in a row is skipped for BREAKER_COOLDOWN_S so a dead
# provider is not waited on (timeouts) by every message; after the cooldown the next call probes it again. Only routes
# that HAVE a fallback use the breaker; eval-only "mix" routes (no fallback) must see every failure, so they skip it.
LLM_TIMEOUT_S = float(os.getenv("LLM_TIMEOUT_SECONDS", "15"))
RETRY_DELAY_S = 0.4
BREAKER_THRESHOLD = 3
BREAKER_COOLDOWN_S = 30.0
_CONSEC: dict[str, int] = {}
_OPEN_UNTIL: dict[str, float] = {}


def gemini_safety_config():
    """Gemini's built-in safety filters, set explicitly on every Gemini request.

    HARM_CATEGORY_JAILBREAK is Gemini's own jailbreak detector (the model-side layer behind app/safety/injection_guard.py).
    DANGEROUS_CONTENT is relaxed to BLOCK_ONLY_HIGH so medicine and lab-test wording is not blocked as "dangerous".
    Thresholds are a judgement call: tune them here, not per call.
    """
    from google.genai import types as gtypes
    thresholds = {
        gtypes.HarmCategory.HARM_CATEGORY_HARASSMENT: gtypes.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        gtypes.HarmCategory.HARM_CATEGORY_HATE_SPEECH: gtypes.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        gtypes.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT: gtypes.HarmBlockThreshold.BLOCK_MEDIUM_AND_ABOVE,
        gtypes.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT: gtypes.HarmBlockThreshold.BLOCK_ONLY_HIGH,
        gtypes.HarmCategory.HARM_CATEGORY_JAILBREAK: gtypes.HarmBlockThreshold.BLOCK_LOW_AND_ABOVE,
    }
    return gtypes.GenerateContentConfig(
        safety_settings=[gtypes.SafetySetting(category=c, threshold=t) for c, t in thresholds.items()])


def _is_transient(exc: BaseException) -> bool:
    """Worth one quick retry: a dropped connection, rate limit (429) or provider 5xx. Not a timeout (retrying a
    15 s hang doubles the member's wait) and not a 4xx such as a rejected key."""
    if isinstance(exc, (requests.exceptions.Timeout, TimeoutError)):
        return False
    if isinstance(exc, (requests.exceptions.ConnectionError, ConnectionError)):
        return True
    try:
        from google.genai.errors import APIError, ServerError
        if isinstance(exc, ServerError):
            return True
        if isinstance(exc, APIError):
            if getattr(exc, "code", None) in (429, 500, 502, 503, 504):
                return True
            if getattr(exc, "code", None) and 400 <= exc.code < 500:
                return False
    except ImportError:
        pass
    return bool(re.search(r"\b(429|500|502|503|504)\b", str(exc))) or bool(re.search(r"returned (429|5\d\d)\b", str(exc)))


def _breaker_open(model: str) -> bool:
    with _LOCK:
        return _OPEN_UNTIL.get(model, 0.0) > time.monotonic()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reason(exc: BaseException) -> str:
    """Short, safe failure reason: class + message, truncated, with any configured API key scrubbed. Provider response
    bodies are never included by the callers (they can echo the request)."""
    text = f"{type(exc).__name__}: {exc}"
    for var in ("GEMINI_API_KEY", "OPENAI_API_KEY"):
        key = os.getenv(var)
        if key:
            text = text.replace(key, "<key>")
    return text[:160]


def _record(model: str, ok: bool, error: Optional[str] = None, fallback: bool = False) -> None:
    global _FALLBACKS
    with _LOCK:
        h = _HEALTH.get(model) or ModelHealth(model=model)
        if ok:
            h = h.model_copy(update={"ok": h.ok + 1, "last_ok_at": _now()})
            if fallback:
                _FALLBACKS += 1
        else:
            h = h.model_copy(update={"failed": h.failed + 1, "last_error": error, "last_error_at": _now()})
        _HEALTH[model] = h
        if ok:
            _CONSEC[model] = 0
            _OPEN_UNTIL.pop(model, None)
        else:
            _CONSEC[model] = _CONSEC.get(model, 0) + 1
            if _CONSEC[model] >= BREAKER_THRESHOLD:
                _OPEN_UNTIL[model] = time.monotonic() + BREAKER_COOLDOWN_S
                logging.error("Circuit open for %s after %d consecutive failures: skipping it for %.0fs.",
                              model, _CONSEC[model], BREAKER_COOLDOWN_S)


def llm_status() -> LLMStatus:
    with _LOCK:
        return LLMStatus(models=sorted(_HEALTH.values(), key=lambda h: h.model), fallback_calls=_FALLBACKS,
                         credentials=dict(_CREDS) or {"gemini": "not checked", "openai": "not checked"})


def reset_llm_status() -> None:
    global _FALLBACKS
    with _LOCK:
        _HEALTH.clear()
        _CREDS.clear()
        _CONSEC.clear()
        _OPEN_UNTIL.clear()
        _FALLBACKS = 0


def check_credentials(timeout: float = 8.0) -> dict[str, str]:
    """Ask each configured provider's own (free) model-list endpoint whether the key is accepted. Never raises, never
    logs the key, and sends it only to that provider. Run at server start so a bad key is a loud, specific message
    ("GEMINI_API_KEY rejected (HTTP 400)") instead of a mystery fallback to another vendor later."""
    checks = {
        "gemini": (os.getenv("GEMINI_API_KEY"), "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
                   lambda k: {"x-goog-api-key": k}),
        "openai": (os.getenv("OPENAI_API_KEY"), "https://api.openai.com/v1/models",
                   lambda k: {"Authorization": f"Bearer {k}"}),
    }
    out: dict[str, str] = {}
    for name, (key, url, headers) in checks.items():
        if not key:
            out[name] = "not set"
            continue
        try:
            status = requests.get(url, headers=headers(key), timeout=timeout).status_code
            out[name] = "ok" if status == 200 else (f"rejected (HTTP {status})" if status in (400, 401, 403)
                                                    else f"error (HTTP {status})")
        except Exception as e:  # noqa: BLE001 - startup check must never crash the server
            out[name] = f"unreachable ({type(e).__name__})"
        if out[name] != "ok":
            logging.error("LLM credential check: %s key is %s. Calls to %s models will fail over to the other "
                          "provider.", name.upper(), out[name], name)
    with _LOCK:
        _CREDS.clear()
        _CREDS.update(out)
    return out


class ModelClient:
    def __init__(self, config_path: Optional[str] = None, quality_optimized: bool = False,
                 node: Optional[str] = None):
        """`node` selects a routing entry in models.yaml (e.g. 'voice'); defaults by quality flag.
        Can also be set via MODEL_CONFIG_PATH and MODEL_NODE environment variables."""
        self.config_path = config_path or os.getenv("MODEL_CONFIG_PATH", "config/models.yaml")
        self.config = self._load_config()
        self.nodes = {n["name"]: n for n in self.config.get("routing", {}).get("nodes", [])}
        self.quality_optimized = quality_optimized
        self.node = node

    def _load_config(self) -> dict:
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except Exception as e:
            logging.error(f"Failed to load model config: {e}")
            return {}

    def call_model(self, prompt: str, trace_id: Optional[str] = None) -> str:
        return self.generate(prompt, trace_id).text

    def generate(self, prompt: str, trace_id: Optional[str] = None) -> LLMResult:
        trace_id = trace_id or new_trace_id()
        node_name = self.node or os.getenv("MODEL_NODE") or ("quality_optimized" if self.quality_optimized else "cost_optimized")
        node_config = self.nodes.get(node_name)
        if not node_config:
            raise ValueError(f"Unknown node configuration: {node_name}")

        primary = node_config.get("default_model")
        use_breaker = bool(node_config.get("fallback_model"))
        for model_id in (primary, node_config.get("fallback_model")):
            if not model_id:
                continue
            if use_breaker and _breaker_open(model_id):
                logging.warning("Skipping %s: circuit open (recent consecutive failures).", model_id)
                continue
            with span(f"llm:{model_id}", trace_id, kind="llm", model=model_id, route=node_name,
                      prompt_chars=len(prompt), input=prompt) as s:
                try:
                    result = self._invoke_with_retry(model_id, prompt)
                    s.set(prompt_tokens=result.prompt_tokens, completion_tokens=result.completion_tokens,
                          cached_input_tokens=result.cached_input_tokens,
                          provider_total_tokens=result.provider_total_tokens, usage_reported=result.usage_reported,
                          cost_usd=result.cost_usd, cost_status=result.cost_status, mock=result.mock)
                    s.set_output(result.text)
                    if result.text:
                        if not result.mock:
                            _record(model_id, ok=True, fallback=model_id != primary)
                            if model_id != primary:
                                logging.warning("Primary model %s failed; this call was served by fallback %s "
                                                "(route %s).", primary, model_id, node_name)
                        return result
                except Exception as e:
                    reason = _reason(e)
                    logging.warning(f"Model {model_id} failed: {reason}")
                    s.set(failed=True, error=reason)  # the reason is on the span, not just a failed flag
                    _record(model_id, ok=False, error=reason)
        raise RuntimeError(f"All models failed for route {node_name}")

    def _invoke_with_retry(self, model_id: str, prompt: str, max_retries: int = 3) -> LLMResult:
        base_delay = RETRY_DELAY_S if RETRY_DELAY_S is not None else 0.4
        self.last_retry_delays = []
        for attempt in range(max_retries + 1):
            try:
                return self._invoke(model_id, prompt)
            except Exception as e:  # noqa: BLE001
                if not _is_transient(e) or attempt == max_retries:
                    raise
                # Exponential backoff with proportional jitter so delays scale monotonically
                delay = (base_delay * (2 ** attempt)) * (1.0 + random.uniform(0.01, 0.15)) if base_delay > 0 else 0.0
                self.last_retry_delays.append(delay)
                logging.warning("Model %s transient failure (%s); retrying in %.2fs (attempt %d/%d).", 
                                model_id, _reason(e), delay, attempt + 1, max_retries)
                if delay > 0:
                    time.sleep(delay)

    def _invoke(self, model_id: str, prompt: str) -> LLMResult:
        gemini_key = os.getenv("GEMINI_API_KEY")
        openai_key = os.getenv("OPENAI_API_KEY")
        t0 = time.perf_counter()

        is_ollama = "llama" in model_id.lower() or "ollama" in model_id.lower() or bool(os.getenv("OLLAMA_HOST"))
        is_vllm = bool(os.getenv("VLLM_HOST") or os.getenv("OPENAI_BASE_URL"))

        if not gemini_key and not openai_key and not is_ollama and not is_vllm:
            from app.config import get_settings
            if not get_settings().allow_mock_llm:
                # Production-safe default: never hand a member made-up text. The caller turns this into the honest
                # "I can't reach my AI model right now" reply (with a grounded excerpt) and the span records the failure.
                raise RuntimeError("No LLM provider is configured (set GEMINI_API_KEY or OPENAI_API_KEY).")
            # Explicitly flagged mock (ALLOW_MOCK_LLM=1: tests and offline demos) so evals/metrics can exclude it.
            return LLMResult(text=f"[MOCK:{model_id}] No API keys configured.", model=model_id, mock=True,
                             cost_status="mock")

        if "gemini" in model_id.lower():
            if not gemini_key:
                raise RuntimeError("GEMINI_API_KEY is missing.")
            # Native Google ADK Gemini invocation using Google GenAI SDK (no raw HTTP requests.post)
            from google.adk.models.google_llm import Gemini
            from google.adk.models import LlmRequest
            from google.genai.types import Content, Part
            from app.workflow.gateway import run_coro_sync

            gemini_llm = Gemini(model=model_id)
            req = LlmRequest(contents=[Content(role="user", parts=[Part(text=prompt)])], model=model_id,
                             config=gemini_safety_config())

            async def _call_gemini():
                text_parts = []
                usage = None
                async for resp in gemini_llm.generate_content_async(req):
                    if resp.content and resp.content.parts:
                        for part in resp.content.parts:
                            if part.text:
                                text_parts.append(part.text)
                    if resp.usage_metadata:
                        usage = resp.usage_metadata
                return "".join(text_parts), usage

            try:
                text, usage = run_coro_sync(_call_gemini())
            except Exception as e:
                from google.genai.errors import APIError
                if isinstance(e, APIError) and getattr(e, "code", None):
                    raise RuntimeError(f"Gemini API returned {e.code}") from e
                raise

            return _result(text, model_id, _gemini_usage(usage), t0)

        if "gpt" in model_id.lower() or is_vllm:
            base_url = os.getenv("VLLM_HOST") or os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
            api_key = openai_key or ("dummy-vllm-key" if is_vllm else None)
            if not api_key:
                raise RuntimeError("OPENAI_API_KEY is missing.")
            endpoint = f"{base_url.rstrip('/')}/chat/completions"
            r = requests.post(endpoint,
                              headers={"Authorization": f"Bearer {api_key}"},
                              json={"model": model_id, "messages": [{"role": "user", "content": prompt}]},
                              timeout=LLM_TIMEOUT_S)
            if r.status_code != 200:
                raise RuntimeError(f"OpenAI/vLLM API returned {r.status_code}")
            data = r.json()
            return _result(data["choices"][0]["message"]["content"], model_id, _openai_usage(data), t0)

        if is_ollama:
            ollama_url = os.getenv("OLLAMA_HOST", "http://localhost:11434")
            r = requests.post(f"{ollama_url}/api/generate",
                              json={"model": model_id, "prompt": prompt, "stream": False},
                              timeout=LLM_TIMEOUT_S)
            if r.status_code != 200:
                raise RuntimeError(f"Ollama API returned {r.status_code}")
            data = r.json()
            return _result(data.get("response", ""), model_id, _ollama_usage(data), t0)

        raise RuntimeError(f"Unsupported model provider for {model_id}")
