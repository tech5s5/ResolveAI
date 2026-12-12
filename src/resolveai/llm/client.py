from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from google import genai
from google.genai import types as genai_types
from groq import Groq
from tenacity import retry, stop_after_attempt, wait_exponential

from resolveai.config import EnvironmentSettings, ResolveAIConfig
from resolveai.llm.cache import LLMCache

logger = logging.getLogger(__name__)


class LLMProviderUnavailableError(RuntimeError):
    """Raised when no LLM provider is configured or all configured providers fail."""


_SECRET_PATTERNS = re.compile(r"(gsk_[A-Za-z0-9_-]{8,}|AIza[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]{8,})")


def _sanitize_error_text(text: str) -> str:
    return _SECRET_PATTERNS.sub("[REDACTED_SECRET]", str(text))


def _normalize_groq_base_url(base_url: str | None) -> str | None:
    if not base_url:
        return None
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        return None
    if cleaned.endswith("/openai/v1"):
        cleaned = cleaned[: -len("/openai/v1")]
    return cleaned or None

# Approximate per-1M token pricing (USD) for cost estimation
_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "openai/gpt-oss-120b": (0.15, 0.75),
    "openai/gpt-oss-20b": (0.075, 0.30),
    "qwen/qwen3.8-27b": (0.10, 0.30),
    "openai/gpt-oss-120b": (0.59, 0.79),
    "openai/gpt-oss-20b": (0.05, 0.08),
    "gemini-3.5-flash-lite": (0.075, 0.30),
}


def estimate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    in_price, out_price = _MODEL_PRICING_PER_1M.get(model, (0.20, 0.40))
    return round((prompt_tokens * in_price + completion_tokens * out_price) / 1_000_000, 8)


@dataclass
class FailoverEvent:
    timestamp: datetime
    from_model: str
    to_model: str
    reason: str


@dataclass
class LLMCallResult:
    content: str
    model: str
    provider: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    latency_ms: float = 0.0
    cached: bool = False


@dataclass
class LLMClient:
    """Unified entry point for LLM calls across agents, RAG generation, and evals.

    Primary: Groq (config.agent.brain_model or requested model).
    Fallback: Gemini (config.agent.fallback_model), used if Groq fails or is unconfigured.
    """

    config: ResolveAIConfig
    settings: EnvironmentSettings
    cache: LLMCache = field(init=False)
    failover_events: list[FailoverEvent] = field(default_factory=list, init=False)
    call_history: list[LLMCallResult] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        groq_url = _normalize_groq_base_url(self.settings.groq_base_url)
        self._groq = (
            Groq(api_key=self.settings.groq_api_key, base_url=groq_url)
            if self.settings.groq_api_key
            else None
        )
        timeout_ms = max(10_000, int(self.config.generation.request_timeout_seconds * 1000))
        self._gemini = (
            genai.Client(
                api_key=self.settings.gemini_api_key,
                http_options=genai_types.HttpOptions(timeout=timeout_ms),
            )
            if self.settings.gemini_api_key
            else None
        )
        self.cache = LLMCache(self.config.paths.llm_cache)

    @property
    def is_configured(self) -> bool:
        return self._groq is not None or self._gemini is not None

    @retry(wait=wait_exponential(multiplier=1, min=1, max=8), stop=stop_after_attempt(2), reraise=True)
    def _call_groq(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> tuple[str, int, int]:
        if self._groq is None:
            raise RuntimeError("GROQ_API_KEY is not configured")
        chosen_model = model or self.config.agent.brain_model
        response = self._groq.chat.completions.create(
            model=chosen_model,
            temperature=temperature,
            max_completion_tokens=max_tokens,
            response_format={"type": "json_object"} if json_mode else None,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            timeout=self.config.generation.request_timeout_seconds,
        )
        usage = getattr(response, "usage", None)
        p_tok = int(getattr(usage, "prompt_tokens", 0) or 0)
        c_tok = int(getattr(usage, "completion_tokens", 0) or 0)
        return response.choices[0].message.content or "", p_tok, c_tok

    def _call_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        json_mode: bool,
        temperature: float = 0.1,
    ) -> tuple[str, int, int]:
        if self._gemini is None:
            raise RuntimeError("Gemini fallback unavailable: GEMINI_API_KEY is not configured")
        response = self._gemini.models.generate_content(
            model=self.config.agent.fallback_model,
            contents=user_prompt,
            config=genai_types.GenerateContentConfig(
                temperature=temperature,
                system_instruction=system_prompt,
                response_mime_type="application/json" if json_mode else None,
            ),
        )
        usage = getattr(response, "usage_metadata", None)
        p_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
        c_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
        return response.text or "", p_tok, c_tok

    def complete_with_usage(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool = False,
        use_cache: bool = True,
        model: str | None = None,
        temperature: float = 0.1,
        max_tokens: int = 1024,
    ) -> LLMCallResult:
        primary_model = model or self.config.agent.brain_model
        cache_key = LLMCache.make_key(primary_model, system_prompt, user_prompt, json_mode)
        start = time.perf_counter()

        if use_cache:
            cached = self.cache.get(cache_key)
            if cached is not None:
                res = LLMCallResult(
                    content=cached,
                    model=primary_model,
                    provider="cache",
                    latency_ms=(time.perf_counter() - start) * 1000,
                    cached=True,
                )
                self.call_history.append(res)
                return res

        if self._groq is not None:
            try:
                content, p_tok, c_tok = self._call_groq(
                    system_prompt,
                    user_prompt,
                    json_mode,
                    model=primary_model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                )
                elapsed = (time.perf_counter() - start) * 1000
                if use_cache:
                    self.cache.set(cache_key, content)
                res = LLMCallResult(
                    content=content,
                    model=primary_model,
                    provider="groq",
                    prompt_tokens=p_tok or max(1, len(system_prompt + user_prompt) // 4),
                    completion_tokens=c_tok or max(1, len(content) // 4),
                    total_tokens=(p_tok + c_tok) or max(2, len(system_prompt + user_prompt + content) // 4),
                    estimated_cost_usd=estimate_cost_usd(primary_model, p_tok, c_tok),
                    latency_ms=elapsed,
                )
                self.call_history.append(res)
                return res
            except Exception as exc:
                safe_reason = _sanitize_error_text(str(exc))
                logger.warning("Groq call failed (%s); falling back to Gemini", safe_reason)
                self.failover_events.append(
                    FailoverEvent(
                        timestamp=datetime.now(timezone.utc),
                        from_model=primary_model,
                        to_model=self.config.agent.fallback_model,
                        reason=safe_reason,
                    )
                )

        if self._gemini is not None:
            try:
                content, p_tok, c_tok = self._call_gemini(
                    system_prompt, user_prompt, json_mode, temperature=temperature
                )
            except Exception as exc:
                safe_reason = _sanitize_error_text(str(exc))
                logger.warning("Gemini provider call failed (%s)", safe_reason)
                raise LLMProviderUnavailableError(
                    "LLM providers are currently unavailable. Please retry shortly."
                ) from exc
            elapsed = (time.perf_counter() - start) * 1000
            if use_cache:
                self.cache.set(cache_key, content)
            fb_model = self.config.agent.fallback_model
            res = LLMCallResult(
                content=content,
                model=fb_model,
                provider="gemini",
                prompt_tokens=p_tok or max(1, len(system_prompt + user_prompt) // 4),
                completion_tokens=c_tok or max(1, len(content) // 4),
                total_tokens=(p_tok + c_tok) or max(2, len(system_prompt + user_prompt + content) // 4),
                estimated_cost_usd=estimate_cost_usd(fb_model, p_tok, c_tok),
                latency_ms=elapsed,
            )
            self.call_history.append(res)
            return res

        if self._groq is not None:
            raise LLMProviderUnavailableError(
                "Primary LLM provider failed and fallback provider is unavailable."
            )

        raise LLMProviderUnavailableError(
            "No LLM provider configured. Set GROQ_API_KEY and/or GEMINI_API_KEY in your environment."
        )

    def complete(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        json_mode: bool = False,
        use_cache: bool = True,
        model: str | None = None,
    ) -> str:
        return self.complete_with_usage(
            system_prompt,
            user_prompt,
            json_mode=json_mode,
            use_cache=use_cache,
            model=model,
        ).content
