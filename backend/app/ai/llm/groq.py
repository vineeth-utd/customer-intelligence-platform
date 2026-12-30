import asyncio
import logging
from typing import Optional

import httpx

from app.ai.llm.base import (
    LLMClientError,
    LLMConfigurationError,
    LLMError,
    LLMMessage,
    LLMProvider,
    LLMQuotaExhaustedError,
    LLMResponse,
    LLMTransientError,
)
from app.ai.llm.rate_limiter import LLMRateLimiter, RedisSlidingWindowRateLimiter
from app.config.settings import settings as global_settings

logger = logging.getLogger(__name__)

_UNSET = object()

_QUOTA_EXHAUSTION_MARKERS = (
    "insufficient_quota",
    "exceeded your current quota",
    "tokens per day",
    "requests per day",
    "daily limit",
    "quota exceeded",
)


def _parse_retry_after_seconds(header_value: Optional[str]) -> Optional[float]:
    if not header_value:
        return None
    try:
        parsed = float(header_value.strip())
        return parsed if parsed >= 0 else None
    except ValueError:
        return None


def _looks_like_quota_exhaustion(response_text: str) -> bool:
    lowered = response_text.lower()
    return any(marker in lowered for marker in _QUOTA_EXHAUSTION_MARKERS)


def estimate_chat_request_tokens(
    messages: list[LLMMessage],
    *,
    max_tokens: int,
    estimated_output_tokens: int,
) -> int:
    """Conservative input+output token estimate for proactive TPM reservation."""
    prompt_est = sum(max(1, (len(m.content) + 2) // 3) + 8 for m in messages) + 24
    output_reserve = min(max(1, max_tokens), max(1, estimated_output_tokens))
    return prompt_est + output_reserve


class GroqLLMProvider(LLMProvider):
    """
    Groq LLM provider implementation communicating via OpenAI-compatible HTTP chat completions API.
    Applies distributed RPM+TPM rate limiting with reservation and usage reconciliation across
    every outbound attempt (including retries), handles bounded transient retries (429, 5xx,
    timeouts), and fails fast on quota exhaustion or Redis unavailability.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: str = "qwen/qwen3.8-27b",
        base_url: str = "https://api.groq.com/openai/v1",
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        initial_delay_seconds: float = 0.5,
        backoff_factor: float = 2.0,
        max_retry_delay_seconds: float = 60.0,
        estimated_output_tokens: int = 300,
        client: Optional[httpx.AsyncClient] = None,
        rate_limiter: Optional[LLMRateLimiter] | object = _UNSET,
    ):
        if not api_key or not api_key.strip():
            raise LLMConfigurationError(
                "Groq API key is required. Set GROQ_API_KEY environment variable or settings.groq_api_key."
            )
        self.api_key = api_key.strip()
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.initial_delay_seconds = initial_delay_seconds
        self.backoff_factor = backoff_factor
        self.max_retry_delay_seconds = max_retry_delay_seconds
        self.estimated_output_tokens = estimated_output_tokens
        self._client = client
        self._owns_client = False
        if rate_limiter is _UNSET:
            self._rate_limiter: Optional[LLMRateLimiter] = RedisSlidingWindowRateLimiter(
                redis_url=global_settings.redis_url,
                key_prefix=global_settings.redis_rate_limit_key_prefix,
                requests_per_minute=global_settings.groq_requests_per_minute,
                tokens_per_minute=global_settings.groq_tokens_per_minute,
                wait_timeout_seconds=global_settings.groq_rate_limit_wait_timeout_seconds,
            )
        else:
            self._rate_limiter = rate_limiter  # type: ignore[assignment]

    @property
    def provider_name(self) -> str:
        return "groq"

    def _get_or_create_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_seconds)
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
            self._owns_client = False
        if self._rate_limiter is not None:
            await self._rate_limiter.close()

    async def _safe_refund_reservation(self, reservation) -> None:
        if self._rate_limiter is None or reservation is None:
            return
        try:
            await self._rate_limiter.reconcile(reservation, 0)
        except Exception as rec_exc:
            logger.warning("Failed to refund unused rate-limit reservation: %s", rec_exc)

    async def complete(
        self,
        messages: list[LLMMessage],
        temperature: float = 0.0,
        max_tokens: int = 512,
    ) -> LLMResponse:
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "messages": [{"role": m.role, "content": m.content} for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        estimated_tokens = estimate_chat_request_tokens(
            messages,
            max_tokens=max_tokens,
            estimated_output_tokens=self.estimated_output_tokens,
        )

        attempts = 0
        current_delay = self.initial_delay_seconds
        http_client = self._get_or_create_client()

        while True:
            attempts += 1
            reservation = None
            if self._rate_limiter is not None:
                reservation = await self._rate_limiter.acquire(estimated_tokens=estimated_tokens)

            try:
                response = await http_client.post(
                    url, json=payload, headers=headers, timeout=self.timeout_seconds
                )

                if response.status_code >= 400:
                    response.raise_for_status()

                data = response.json()
                choice = data["choices"][0]
                content = choice["message"]["content"]
                usage = data.get("usage", {})
                prompt_tokens = int(usage.get("prompt_tokens", 0) or 0)
                completion_tokens = int(usage.get("completion_tokens", 0) or 0)
                total_tokens = int(usage.get("total_tokens", prompt_tokens + completion_tokens) or 0)

                if self._rate_limiter is not None and reservation is not None:
                    actual_to_record = total_tokens if total_tokens > 0 else reservation.reserved_tokens
                    await self._rate_limiter.reconcile(reservation, actual_to_record)

                return LLMResponse(
                    content=content,
                    model=data.get("model", self.model),
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                )

            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                body_text = exc.response.text
                if 400 <= status_code < 500:
                    # 4xx client/auth/rate-limit/quota rejections are known unbilled attempts.
                    await self._safe_refund_reservation(reservation)
                if status_code == 402 or (
                    status_code == 429 and _looks_like_quota_exhaustion(body_text)
                ):
                    raise LLMQuotaExhaustedError(
                        f"Groq quota exhausted (status {status_code}): {body_text}"
                    ) from exc

                if status_code in (429, 500, 502, 503, 504):
                    retry_after_s = _parse_retry_after_seconds(
                        exc.response.headers.get("Retry-After")
                    )
                    if (
                        retry_after_s is not None
                        and retry_after_s > self.max_retry_delay_seconds
                    ):
                        raise LLMQuotaExhaustedError(
                            f"Groq Retry-After ({retry_after_s:.1f}s) exceeds "
                            f"max_retry_delay_seconds ({self.max_retry_delay_seconds:.1f}s)."
                        ) from exc

                    if attempts > self.max_retries:
                        raise LLMTransientError(
                            f"Groq request failed with status {status_code} after {attempts} attempts: {body_text}"
                        ) from exc

                    sleep_time = (
                        retry_after_s if retry_after_s is not None else current_delay
                    )
                    logger.warning(
                        "Transient Groq error %s on attempt %s/%s. Retrying in %.2fs...",
                        status_code,
                        attempts,
                        self.max_retries,
                        sleep_time,
                    )
                    await asyncio.sleep(sleep_time)
                    current_delay *= self.backoff_factor

                elif status_code in (400, 401, 403, 404):
                    raise LLMClientError(
                        f"Groq request failed with non-retryable status {status_code}: {body_text}"
                    ) from exc
                else:
                    raise LLMError(
                        f"Groq request failed with unexpected status {status_code}: {body_text}"
                    ) from exc

            except (httpx.TimeoutException, httpx.NetworkError) as exc:
                if isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError)):
                    # Request never transmitted over an established socket; non-consumption is known.
                    await self._safe_refund_reservation(reservation)
                # For ambiguous transport/timeout failures (e.g., ReadTimeout, ReadError,
                # WriteTimeout, WriteError, CloseError), retain reserved_tokens conservatively.
                if attempts > self.max_retries:
                    raise LLMTransientError(
                        f"Groq request failed after {attempts} attempts due to network/timeout error: {exc}"
                    ) from exc

                logger.warning(
                    "Network/timeout error on attempt %s/%s (%s). Retrying in %.2fs...",
                    attempts,
                    self.max_retries,
                    exc,
                    current_delay,
                )
                await asyncio.sleep(current_delay)
                current_delay *= self.backoff_factor
