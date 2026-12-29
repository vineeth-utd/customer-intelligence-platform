from typing import Optional

from app.ai.llm.base import (
    LLMClientError,
    LLMConfigurationError,
    LLMError,
    LLMMessage,
    LLMProvider,
    LLMQuotaExhaustedError,
    LLMResponse,
    LLMTokenBudgetExceededError,
    LLMTransientError,
    RateLimiterUnavailableError,
)
from app.ai.llm.fake import FakeLLMProvider
from app.ai.llm.groq import GroqLLMProvider
from app.ai.llm.rate_limiter import (
    InMemorySlidingWindowRateLimiter,
    LLMRateLimiter,
    RateLimitReservation,
    RedisSlidingWindowRateLimiter,
)
from app.config.settings import Settings, settings as global_settings


def get_llm_provider(
    settings: Optional[Settings] = None,
    *,
    rate_limiter: Optional[LLMRateLimiter] = None,
) -> LLMProvider:
    """
    Factory for instantiating the configured LLM provider.
    Fails clearly with LLMConfigurationError if required credentials for the configured
    provider are missing. Never silently falls back to a fake provider or bypasses
    distributed rate limiting.
    """
    active_settings = settings or global_settings
    provider_name = active_settings.llm_provider.lower().strip()

    if provider_name == "groq":
        active_limiter = rate_limiter or RedisSlidingWindowRateLimiter(
            redis_url=active_settings.redis_url,
            key_prefix=active_settings.redis_rate_limit_key_prefix,
            requests_per_minute=active_settings.groq_requests_per_minute,
            tokens_per_minute=active_settings.groq_tokens_per_minute,
            wait_timeout_seconds=active_settings.groq_rate_limit_wait_timeout_seconds,
        )
        return GroqLLMProvider(
            api_key=active_settings.groq_api_key,
            model=active_settings.groq_model,
            base_url=active_settings.groq_base_url,
            timeout_seconds=active_settings.llm_request_timeout_seconds,
            max_retries=active_settings.llm_max_retries,
            initial_delay_seconds=active_settings.llm_retry_initial_delay_seconds,
            backoff_factor=active_settings.llm_retry_backoff_factor,
            max_retry_delay_seconds=active_settings.groq_max_retry_delay_seconds,
            estimated_output_tokens=active_settings.groq_estimated_output_tokens,
            rate_limiter=active_limiter,
        )
    elif provider_name == "fake":
        return FakeLLMProvider()
    else:
        raise LLMConfigurationError(
            f"Unsupported llm_provider: '{active_settings.llm_provider}'. Supported: 'groq', 'fake'."
        )


__all__ = [
    "FakeLLMProvider",
    "GroqLLMProvider",
    "InMemorySlidingWindowRateLimiter",
    "LLMClientError",
    "LLMConfigurationError",
    "LLMError",
    "LLMMessage",
    "LLMProvider",
    "LLMQuotaExhaustedError",
    "LLMRateLimiter",
    "LLMResponse",
    "LLMTokenBudgetExceededError",
    "LLMTransientError",
    "RateLimitReservation",
    "RateLimiterUnavailableError",
    "RedisSlidingWindowRateLimiter",
    "get_llm_provider",
]
